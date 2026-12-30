"""Queue-only tests: no SWF, native build or optimiser physics needed."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time

import pytest

from optimiser_queue import Progress, Queue, _tas_arguments, progress_from_log, resume_command


SCRIPT = Path(__file__).resolve().parents[1] / "optimiser_queue.py"


def _progress(*lines):
    p = Progress()
    for line in lines:
        p.observe(line)
    return p


@pytest.mark.parametrize("line", [
    "m 78-4 --auto-runs 2 --cycles 20",
    "78-4 multi --auto-runs 2",
    "78-4 765 --cycles 20",  # implicit Hybrid
    "784 m --auto-runs 2", "m 784", "784 765 --cycles 20",
    "78-4 l", "l 78-4", "a 78-4", "h 78-4 end", "c 78-4",
    "loop 78-4 79-1", "multi 78-4 --start-at-splice 765 -u",
])
def test_queue_entries_are_only_tas_arguments(line):
    assert _tas_arguments(line) == shlex.split(line)


@pytest.mark.parametrize("line", [
    "python3 tas.py multi 78-4",
    "python tas.py 78-4 m",
    "./tas.py 78-4 m",
    "bash -c 'echo unsafe'",
    "sh -c 'echo unsafe'",
    "/bin/true",
    "echo 78-4 m",
    "78-4 m 'unterminated",
    "STOP",
    "",
])
def test_reject_other_programs_and_malformed_quoting(line):
    with pytest.raises(ValueError):
        _tas_arguments(line)


@pytest.mark.parametrize("line", [
    '55-4 m --label "hello; world"',
    '55-4 m --label "cost $4 | price > 2"',
    '55-4 m --label "$(not executed)"',
    '55-4 m --label "backtick ` literal"',
    '55-4 m --label "a && b"',
])
def test_quoted_shell_metacharacters_remain_literal_tas_arguments(line):
    assert _tas_arguments(line) == shlex.split(line)


@pytest.mark.parametrize("round_no,total,splice,wanted", [
    (1, 2, "456", ["--auto-runs", "2", "--start-at-splice", "456",
                   "--start-at-splice-first-round-only"]),
    (2, 2, "789", ["--auto-runs", "1", "--start-at-splice", "789"]),
    (2, 4, "end", ["--auto-runs", "3", "--start-at-splice", "end",
                     "--start-at-splice-first-round-only"]),
    (3, 0, "end", ["--auto-runs", "0", "--start-at-splice", "end",
                     "--start-at-splice-first-round-only"]),
])
def test_requeue_remaining_rounds(round_no, total, splice, wanted):
    original = "32-1 m --auto-runs=4 --splice-start 100 -u --cycles 20"
    progress = _progress(f"[21:24:08] 32-1 [auto:user-splice] round {round_no}/{total or '∞'} "
                         f"stage 4/15 '{splice}' seed 1/4 [current input run]")
    argv = shlex.split(resume_command(original, progress))
    assert argv[:2] == ["32-1", "m"]
    assert argv[-len(wanted):] == wanted
    assert "--splice-start" not in argv
    assert "-u" not in argv
    assert argv[-1] != "-u"
    assert argv[argv.index("--cycles") + 1] == "20"


def test_aliases_and_last_config_wins():
    command = "multi 12-1 --auto-runs 2 --start-at-splice=first --splice-start last -u"
    p = _progress("[10:20:30] 12-1 [auto:user-splice:seed] round 2/2 stage 2/4 'm' seed 2/4 [saved]")
    result = shlex.split(resume_command(command, p))
    assert result.count("--start-at-splice") == 1
    assert result[result.index("--start-at-splice") + 1] == "m"
    assert result[result.index("--auto-runs") + 1] == "1"
    assert "-u" not in result
    assert "--start-at-splice-first-round-only" not in result


def test_alt_route_uses_absolute_outer_round():
    p = _progress(
        "[22:00:00] 55-1 [auto:user-splice:route] full route round 2/2: primary route",
        "[22:01:00] 55-1 [auto:user-splice] round 1/1 stage 3/7 'rejoin' seed 1/4 [current input]",
    )
    assert (p.round_no, p.total, p.splice) == (2, 2, "rejoin")
    assert "--auto-runs 1 --start-at-splice rejoin" in resume_command(
        "m 55-1 --auto-runs 2", p)


def test_fresh_round_after_round_completion_does_not_guess_start():
    p = _progress(
        "[22:00:00] [auto:user-splice] round 1/2 stage 2/4 'two' seed 2/4 [saved]",
        "[22:30:00] [auto:user-splice] round 1 complete in 1800.0s",
    )
    assert p.round_no == 2 and p.splice is None
    original = "m 55-1 --auto-runs 2 -u --start-at-splice two"
    assert resume_command(original, p) == original


def test_no_unreliable_guess_for_unrelated_logs_or_completed_campaign():
    raw = "multi 32-1 --auto-runs 2"
    assert resume_command(raw, Progress()) == raw
    done = _progress(
        "[22:00:00] [auto:user-splice] round 2/2 stage 4/4 'end' seed 1/4 [input]",
        "[22:00:01] [auto:user-splice] round 2 complete in 1.0s",
    )
    assert resume_command(raw, done) == raw
    assert resume_command("local 32-1", _progress(
        "[22:00:01] [auto:user-splice] round 1/2 stage 1/4 '200' seed 1/4 [input]")) == "local 32-1"


def test_atomic_claims_skip_doing_and_completed_entries(tmp_path):
    queue = Queue(tmp_path)
    queue.todo.write_text("# commands\nfirst\nsecond\nfirst\n", encoding="utf-8")
    first, active = queue.claim()
    assert (first, active) == ("first", True)
    second, active = queue.claim()
    assert (second, active) == ("second", True)
    assert queue.claim() == (None, True)
    queue.finish("first")
    queue.finish("second")
    assert queue.claim() == (None, False)
    assert queue.doing.read_text() == ""
    assert queue.done.read_text().splitlines() == ["first", "second"]


def test_stop_priority_and_consumes_one_instruction(tmp_path):
    queue = Queue(tmp_path)
    queue.todo.write_text("# commands\nfirst\n  stop  \nSTOP\nsecond\n")
    queue.doing.write_text("active\n")
    queue.done.write_text("previous\n")
    assert queue.claim() == ("STOP", True)
    assert queue.todo.read_text().splitlines() == ["# commands", "first", "STOP", "second"]
    assert queue.doing.read_text() == "active\n"
    assert queue.done.read_text() == "previous\n"
    assert queue.claim() == ("STOP", True)
    assert queue.claim() == ("first", True)
    assert queue.claim() == ("second", True)
    assert queue.claim() == (None, True)


def test_stop_command_enqueues_under_lock_and_status(tmp_path, capsys):
    from optimiser_queue import main

    queue = Queue(tmp_path)
    queue.todo.write_text("m 12-1\n")
    base = ["--queue-dir", str(tmp_path)]
    assert main([*base, "stop"]) == 0
    assert main([*base, "stop"]) == 0
    assert queue.todo.read_text().splitlines() == ["STOP", "STOP", "m 12-1"]
    capsys.readouterr()
    assert main([*base, "status"]) == 0
    status = capsys.readouterr().out
    assert "todo.txt: 1 command(s), 2 pending STOP instruction(s)" in status
    assert "  1. m 12-1" in status
    assert ". STOP" not in status


def test_requeue_clears_stale_original_after_partial_claim(tmp_path):
    queue = Queue(tmp_path)
    queue.todo.write_text("original\nnext\n")
    queue.doing.write_text("original\n")
    queue.requeue("original", "resumed")
    assert queue.todo.read_text().splitlines() == ["resumed", "next"]
    assert queue.doing.read_text() == ""


def test_claim_reconciles_interrupted_successful_commit(tmp_path):
    queue = Queue(tmp_path)
    queue.todo.write_text("old\nnext\n")
    queue.doing.write_text("old\n")
    queue.done.write_text("old\n")
    assert queue.claim()[0] == "next"
    assert queue.doing.read_text().splitlines() == ["next"]
    assert queue.todo.read_text() == ""


def test_skip_rewrite_of_incompatible_modes_and_untrusted_progress():
    p = _progress("[10:20:30] [auto:user-splice] round 1/2 stage 2/4 'n' seed 2/4 [saved]")
    command = "multi 34-1 --single-splice n --auto-runs 2"
    assert resume_command(command, p) == command
    command = "multi 34-1 --splice-from-best n --auto-runs 2"
    assert resume_command(command, p) == command


def test_front_requeue_avoids_duplicate_and_does_not_finish(tmp_path):
    queue = Queue(tmp_path)
    queue.todo.write_text("first\nsecond\n", encoding="utf-8")
    assert queue.claim()[0] == "first"
    queue.requeue("first", "resumed")
    assert queue.todo.read_text().splitlines() == ["resumed", "second"]
    assert queue.doing.read_text() == ""
    assert queue.done.read_text() == ""
    assert queue.claim()[0] == "resumed"


def _tool_script(tmp_path: Path, code: str) -> Path:
    """Install the real runner alongside a harmless fake TAS entrypoint."""
    shutil.copyfile(SCRIPT, tmp_path / "optimiser_queue.py")
    script = tmp_path / "tas.py"
    script.write_text(code, encoding="utf-8")
    return tmp_path / "optimiser_queue.py"


def test_three_workers_run_shared_queue_once_each(tmp_path):
    runner_script = _tool_script(tmp_path, '''\
import sys, time
from pathlib import Path
name = sys.argv[-1]
Path(f"{name}.started").write_text(str(time.time()))
time.sleep(0.35)
Path(f"{name}.finished").write_text(str(time.time()))
''')
    lines = [shlex.join(["m", f"{i}-1"]) for i in range(6)]
    (tmp_path / "todo.txt").write_text("\n".join([*lines, lines[0]]) + "\n")
    commands = [sys.executable, str(runner_script), "--queue-dir", str(tmp_path),
                "--cwd", str(tmp_path), "run", "--poll", "0.05"]
    procs = [subprocess.Popen(commands, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True) for _ in range(3)]
    try:
        outputs = [p.communicate(timeout=15)[0] for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
    assert all(p.returncode == 0 for p in procs), outputs
    assert (tmp_path / "todo.txt").read_text() == ""
    assert (tmp_path / "doing.txt").read_text() == ""
    assert set((tmp_path / "done.txt").read_text().splitlines()) == set(lines)
    assert len((tmp_path / "done.txt").read_text().splitlines()) == 6
    start = [float((tmp_path / f"{i}-1.started").read_text()) for i in range(6)]
    end = [float((tmp_path / f"{i}-1.finished").read_text()) for i in range(6)]
    assert min(end) < max(start)  # real overlap, not just interleaved claiming


def test_stop_next_requesting_worker_without_interrupting_levels(tmp_path):
    runner_script = _tool_script(tmp_path, '''\
import sys, time
from pathlib import Path
name = sys.argv[-1]
Path(f"{name}.started").touch()
release = Path(f"{name}.release")
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(.025)
if not release.exists():
    sys.exit(2)
Path(f"{name}.finished").touch()
''')
    names = [f"{i}-1" for i in range(4)]
    lines = [f"m {name}" for name in names]
    queue = Queue(tmp_path)
    queue.todo.write_text("\n".join(lines) + "\n")
    base = [sys.executable, str(runner_script), "--queue-dir", str(tmp_path),
            "--cwd", str(tmp_path)]
    procs = [subprocess.Popen([*base, "run", "--poll", ".05"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True) for _ in range(3)]

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.025)
        assert predicate()

    try:
        wait_for(lambda: all((tmp_path / f"{n}.started").exists() for n in names[:3]))
        subprocess.run([*base, "stop"], check=True, capture_output=True, timeout=5)
        assert queue.todo.read_text().splitlines() == ["STOP", lines[3]]
        assert all(p.poll() is None for p in procs)
        assert set(queue.doing.read_text().splitlines()) == set(lines[:3])
        (tmp_path / f"{names[0]}.release").touch()
        wait_for(lambda: sum(p.poll() is not None for p in procs) == 1)
        assert (tmp_path / f"{names[0]}.finished").exists()
        assert not (tmp_path / f"{names[3]}.started").exists()
        assert queue.todo.read_text().splitlines() == [lines[3]]
        assert queue.done.read_text().splitlines() == [lines[0]]
        assert set(queue.doing.read_text().splitlines()) == set(lines[1:3])
        for name in names[1:]:
            (tmp_path / f"{name}.release").touch()
        outputs = [p.communicate(timeout=10)[0] for p in procs]
    finally:
        for name in names:
            (tmp_path / f"{name}.release").touch()
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
    assert all(p.returncode == 0 for p in procs), outputs
    assert sum("STOP instruction consumed" in output for output in outputs) == 1
    assert all((tmp_path / f"{name}.finished").exists() for name in names)
    assert queue.todo.read_text() == ""
    assert queue.doing.read_text() == ""
    assert sorted(queue.done.read_text().splitlines()) == sorted(lines)


def test_legacy_full_command_is_not_launched(tmp_path):
    runner_script = _tool_script(tmp_path, '''\
from pathlib import Path
Path("unexpected-launch").write_text("failed")
''')
    original = "python3 tas.py multi 12-1"
    (tmp_path / "todo.txt").write_text(original + "\n")
    result = subprocess.run(
        [sys.executable, str(runner_script), "--queue-dir", str(tmp_path),
         "run", "--once"], text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 1
    assert "must contain only tas.py arguments" in result.stderr
    assert not (tmp_path / "unexpected-launch").exists()
    assert (tmp_path / "doing.txt").read_text().splitlines() == [original]
    assert (tmp_path / "done.txt").read_text() == ""



@pytest.mark.parametrize("bad_command,diagnostic", [
    ("m 88-3 --start-at-splice 605", "command exited 1"),
    ("m 88-3 'unterminated", "launch failed"),
])
@pytest.mark.parametrize("once", [False, True])
def test_failed_task_remains_in_doing_without_blocking_queue(
        tmp_path, bad_command, diagnostic, once):
    runner = _tool_script(tmp_path, """\
import sys
from pathlib import Path
if sys.argv[2] == "88-3":
    print("start splice '605' is not a unique name in splice-files", flush=True)
    sys.exit(1)
Path(sys.argv[2] + ".finished").touch()
""")
    good_command = "m 88-4"
    queue = Queue(tmp_path)
    queue.todo.write_text(bad_command + "\n" + good_command + "\n")
    result = subprocess.run(
        [sys.executable, str(runner), "--queue-dir", str(tmp_path),
         "--cwd", str(tmp_path), "run", *(["--once"] if once else [])],
        text=True, capture_output=True, timeout=10,
    )
    assert diagnostic in result.stderr
    assert "left in doing.txt" in result.stderr
    assert queue.doing.read_text().splitlines() == [bad_command]
    assert result.returncode == (1 if once else 0), result.stdout + result.stderr
    if once:
        assert queue.todo.read_text().splitlines() == [good_command]
        assert queue.done.read_text() == ""
        assert not (tmp_path / "88-4.finished").exists()
    else:
        assert "continuing with next task" in result.stderr
        assert queue.todo.read_text() == ""
        assert queue.done.read_text().splitlines() == [good_command]
        assert (tmp_path / "88-4.finished").exists()
        assert "todo.txt is empty" in result.stdout
    if diagnostic == "command exited 1":
        assert any("start splice '605'" in path.read_text()
                   for path in (tmp_path / "logs").glob("*.log"))


def test_stop_added_during_failed_child_is_consumed_before_next_task(tmp_path):
    runner = _tool_script(tmp_path, """\
import sys
from pathlib import Path
if sys.argv[2] == "88-3":
    # Simulate another terminal issuing a stop while the task is running.
    from optimiser_queue import Queue
    Queue(Path.cwd()).request_stop()
    sys.exit(1)
raise AssertionError("STOP must prevent another task starting")
""")
    failed, pending = "m 88-3", "m 88-4"
    queue = Queue(tmp_path)
    queue.todo.write_text(f"{failed}\n{pending}\n")
    result = subprocess.run(
        [sys.executable, str(runner), "--queue-dir", str(tmp_path),
         "--cwd", str(tmp_path), "run"], text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "STOP instruction consumed" in result.stdout
    assert queue.todo.read_text().splitlines() == [pending]
    assert queue.doing.read_text().splitlines() == [failed]
    assert queue.done.read_text() == ""


def test_cwd_override_cannot_replace_the_adjacent_tas_script(tmp_path):
    runner = tmp_path / "runner"
    work = tmp_path / "work"
    runner.mkdir()
    work.mkdir()
    runner_script = _tool_script(runner, '''\
import sys
from pathlib import Path
Path("trusted.txt").write_text(" ".join(sys.argv[1:]))
''')
    (work / "tas.py").write_text('''\
from pathlib import Path
Path("untrusted.txt").write_text("wrong script")
''')
    (runner / "todo.txt").write_text("78-4 m --cycles 20\n")
    result = subprocess.run(
        [sys.executable, str(runner_script), "--queue-dir", str(runner),
         "--cwd", str(work), "run", "--once"], capture_output=True,
        text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (work / "trusted.txt").read_text() == "78-4 m --cycles 20"
    assert not (work / "untrusted.txt").exists()
    assert (runner / "done.txt").read_text().splitlines() == ["78-4 m --cycles 20"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGINT signalling")
def test_ctrl_c_stops_child_and_requeues_current_splice(tmp_path):
    runner_script = _tool_script(tmp_path, '''\
import sys, time
from pathlib import Path
print("[22:01:00] 12-1 [auto:user-splice] round 2/2 stage 3/4 '456' seed 1/4 [input]", flush=True)
Path("ready").write_text("ready")
time.sleep(100)
Path("unexpected-finish").write_text("finished")
''')
    original = "multi 12-1 --auto-runs 2"
    # The helper isn't an actual optimizer, but produces the authentic line.
    (tmp_path / "todo.txt").write_text(original + "\n")
    command = [sys.executable, str(runner_script), "--queue-dir", str(tmp_path),
               "--cwd", str(tmp_path), "run", "--poll", ".05", "--interrupt-grace", "1"]
    runner = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True)
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
            time.sleep(.025)
        assert (tmp_path / "ready").exists()
        os.kill(runner.pid, signal.SIGINT)
        output = runner.communicate(timeout=10)[0]
        assert runner.returncode == 130, output
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait()
    assert not (tmp_path / "unexpected-finish").exists()
    assert (tmp_path / "doing.txt").read_text() == ""
    assert (tmp_path / "done.txt").read_text() == ""
    queued = shlex.split((tmp_path / "todo.txt").read_text())
    assert queued[-4:] == ["--auto-runs", "1", "--start-at-splice", "456"]
    log = next((tmp_path / "logs").glob("*.log"))
    assert progress_from_log(log).splice == "456"


def test_recover_requires_force_and_uses_logged_round(tmp_path):
    queue = Queue(tmp_path)
    original = "multi 34-1 --auto-runs 2"
    queue.todo.write_text(original + "\n", encoding="utf-8")
    assert queue.claim()[0] == original
    log = tmp_path / "progress.log"
    log.write_text("[22:01:00] 34-1 [auto:user-splice] round 1/2 stage 5/7 '320' seed 1/4 [input]\n")
    base = [sys.executable, str(SCRIPT), "--queue-dir", str(tmp_path), "recover",
            "--line", "1", "--log", str(log)]
    assert subprocess.run(base, capture_output=True).returncode == 2
    assert subprocess.run([*base, "--force"], capture_output=True).returncode == 0
    assert queue.doing.read_text() == ""
    assert queue.todo.read_text().strip().endswith(
        "--auto-runs 2 --start-at-splice 320 --start-at-splice-first-round-only")
