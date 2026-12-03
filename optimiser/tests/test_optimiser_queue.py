"""Queue-only tests: no SWF, native build or optimiser physics needed."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time

import pytest

from optimiser_queue import Progress, Queue, progress_from_log, resume_command


SCRIPT = Path(__file__).resolve().parents[1] / "optimiser_queue.py"


def _progress(*lines):
    p = Progress()
    for line in lines:
        p.observe(line)
    return p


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
    original = "python3 tas.py multi 32-1 --auto-runs=4 --splice-start 100 -u --cycles 20"
    progress = _progress(f"[21:24:08] 32-1 [auto:user-splice] round {round_no}/{total or '∞'} "
                         f"stage 4/15 '{splice}' seed 1/4 [current input run]")
    argv = shlex.split(resume_command(original, progress))
    assert argv[:4] == ["python3", "tas.py", "multi", "32-1"]
    assert argv[-len(wanted):] == wanted
    assert "--splice-start" not in argv
    assert "-u" not in argv
    assert argv[-1] != "-u"
    assert argv[argv.index("--cycles") + 1] == "20"


def test_aliases_and_last_config_wins():
    command = "python3 optimize_replay.py auto level.ltm --auto-runs 2 --start-at-splice=first --splice-start last -u"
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
        "python3 tas.py multi 55-1 --auto-runs 2", p)


def test_fresh_round_after_round_completion_does_not_guess_start():
    p = _progress(
        "[22:00:00] [auto:user-splice] round 1/2 stage 2/4 'two' seed 2/4 [saved]",
        "[22:30:00] [auto:user-splice] round 1 complete in 1800.0s",
    )
    assert p.round_no == 2 and p.splice is None
    original = "python3 tas.py multi 55-1 --auto-runs 2 -u --start-at-splice two"
    assert resume_command(original, p) == original


def test_no_unreliable_guess_for_unrelated_logs_or_completed_campaign():
    raw = "python3 tas.py multi 32-1 --auto-runs 2"
    assert resume_command(raw, Progress()) == raw
    done = _progress(
        "[22:00:00] [auto:user-splice] round 2/2 stage 4/4 'end' seed 1/4 [input]",
        "[22:00:01] [auto:user-splice] round 2 complete in 1.0s",
    )
    assert resume_command(raw, done) == raw
    assert resume_command("python3 tas.py local 32-1", _progress(
        "[22:00:01] [auto:user-splice] round 1/2 stage 1/4 '200' seed 1/4 [input]")) == "python3 tas.py local 32-1"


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
    command = "python3 tas.py multi 34-1 --single-splice n --auto-runs 2"
    assert resume_command(command, p) == command
    command = "python3 tas.py multi 34-1 --splice-from-best n --auto-runs 2"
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
    script = tmp_path / "job.py"
    script.write_text(code, encoding="utf-8")
    return script


def test_three_workers_run_shared_queue_once_each(tmp_path):
    job = _tool_script(tmp_path, '''\
import sys, time
from pathlib import Path
name = sys.argv[1]
Path(f"{name}.started").write_text(str(time.time()))
time.sleep(0.35)
Path(f"{name}.finished").write_text(str(time.time()))
''')
    lines = [shlex.join([sys.executable, str(job), str(i)]) for i in range(6)]
    (tmp_path / "todo.txt").write_text("\n".join([*lines, lines[0]]) + "\n")
    commands = [sys.executable, str(SCRIPT), "--queue-dir", str(tmp_path),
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
    start = [float((tmp_path / f"{i}.started").read_text()) for i in range(6)]
    end = [float((tmp_path / f"{i}.finished").read_text()) for i in range(6)]
    assert min(end) < max(start)  # real overlap, not just interleaved claiming


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGINT signalling")
def test_ctrl_c_stops_child_and_requeues_current_splice(tmp_path):
    job = _tool_script(tmp_path, '''\
import sys, time
from pathlib import Path
print("[22:01:00] 12-1 [auto:user-splice] round 2/2 stage 3/4 '456' seed 1/4 [input]", flush=True)
Path("ready").write_text("ready")
time.sleep(100)
Path("unexpected-finish").write_text("finished")
''')
    original = shlex.join([sys.executable, str(job), "auto", "--auto-runs", "2"])
    # The helper isn't an actual optimizer, but produces the authentic line.
    (tmp_path / "todo.txt").write_text(original + "\n")
    command = [sys.executable, str(SCRIPT), "--queue-dir", str(tmp_path),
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
    original = "python3 tas.py multi 34-1 --auto-runs 2"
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
