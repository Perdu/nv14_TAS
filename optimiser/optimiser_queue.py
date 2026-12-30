#!/usr/bin/env python3
"""Concurrent, plain-text TAS argument queue for optimiser processes.

Put one set of *tas.py arguments* (no ``python3 tas.py`` prefix) per line
in todo.txt, then launch
``python3 optimiser_queue.py run`` in as many terminals as desired. Commands
always invoke the tas.py beside this runner with the current Python interpreter;
--cwd selects its working directory and --queue-dir selects queue storage.

To stop exactly one runner after its current level, use
``python3 optimiser_queue.py stop`` or add a line containing only STOP to
todo.txt. The next runner requesting work consumes one STOP and exits; any
queued level tasks and other running optimisers remain unaffected. Each
additional STOP stops another runner.

Ctrl+C stops only this runner's process group, then requeues the remaining
named-splice rounds starting at the last observed splice. On a hard crash,
``status`` and ``recover --line N --force`` provide explicit recovery. A .lock
file and a logs/ directory are created beside the three editable text files.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

if os.name == "nt":
    import msvcrt
else:
    import fcntl


# The stage-start message is emitted before any costly seed evaluations.
_STAGE = re.compile(
    r"\[auto:user-splice(?:\:seed)?\]\s+round\s+(\d+)/(\d+|∞)\s+"
    r"stage\s+\d+/\d+\s+(['\"])(.*?)\3\s+seed\s+\d+/\d+"
)
_ROUTE = re.compile(r"\[auto:user-splice:route\]\s+full route round\s+(\d+)/(\d+|∞):")
_ROUND_COMPLETE = re.compile(r"\[auto:user-splice\]\s+round\s+(\d+)\s+complete\s+in\s+")
_START_FLAGS = {"--splice-start", "--start-at-splice", "--auto-splice-start"}
_RUN_FLAGS = {"--auto-runs"}
_FIRST_ONLY_FLAGS = {"-u", "--start-at-splice-first-round-only", "--splice-start-first-round-only",
                     "--no-start-at-splice-first-round-only", "--no-splice-start-first-round-only"}
_TAS_MODES = {
    "auto", "a", "local", "goal", "both", "hybrid", "h", "random",
    "multi", "m", "merge", "repair", "check", "c", "loop", "l", "-l",
    "auto-local", "random-splicer", "multi-splicer", "merge-repair",
}
_LEVEL = re.compile(r"(?:\d+-\d+|[0-9]{3})\Z")
_STOP = "STOP"
_SGR_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def _tas_arguments(command: str) -> list[str]:
    """Only permit TAS argument lines, never an executable or a shell command.

    The process executable and script are fixed separately in _run_command;
    nothing in a queue file is ever interpreted as an executable path.
    """
    try:
        args = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"invalid TAS arguments: {exc}") from exc
    if not args:
        raise ValueError("empty TAS argument line")
    if args[0] not in _TAS_MODES and not _LEVEL.fullmatch(args[0]):
        raise ValueError(
            "todo.txt must contain only tas.py arguments (e.g. "
            "'55-4 m --auto-runs 2'), without 'python3 tas.py' or another command"
        )
    return args


def _commands(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []


def _is_stop_instruction(line: str) -> bool:
    return line.strip().upper() == _STOP


def _is_command(line: str) -> bool:
    return (bool(line.strip()) and not line.lstrip().startswith("#")
            and not _is_stop_instruction(line))


def _write_lines(path: Path, lines: list[str]) -> None:
    """Atomic single-file replacement; same-directory temporary file, fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".queue-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("".join(line + "\n" for line in lines))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def _locked(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".optimiser_queue.lock").open("a+b") as stream:
        if os.name == "nt":
            # Lock the same first byte across all runners (Windows has no flock).
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            # Keep all three user-facing files present, including on an empty
            # fresh queue. File creation is serialised just like claiming.
            for filename in ("todo.txt", "doing.txt", "done.txt"):
                target = directory / filename
                if not target.exists():
                    _write_lines(target, [])
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class Queue:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.todo = self.directory / "todo.txt"
        self.doing = self.directory / "doing.txt"
        self.done = self.directory / "done.txt"

    def snapshot(self) -> tuple[list[str], list[str], list[str]]:
        with _locked(self.directory):
            return (_commands(self.todo), _commands(self.doing), _commands(self.done))

    def request_stop(self) -> None:
        """Queue one graceful worker exit, even if another STOP is pending."""
        with _locked(self.directory):
            _write_lines(self.todo, [_STOP, *_commands(self.todo)])

    def claim(self) -> tuple[str | None, bool]:
        """Return (command, STOP, or None; outstanding work). Never double-claim.

        A STOP is a control instruction, not a TAS job. It takes precedence
        over level tasks regardless of where it was inserted in todo.txt.
        """
        with _locked(self.directory):
            todo, doing, done = (_commands(self.todo), _commands(self.doing), _commands(self.done))
            # A hard kill after writing done.txt but before clearing doing.txt
            # cannot leave the queue permanently waiting for a finished job.
            completed = set(done)
            active = [line for line in doing if line not in completed]
            if active != doing:
                _write_lines(self.doing, active)
                doing = active
            # A completed command is archival: remove stale duplicates in todo.
            todo_clean = [line for line in todo if not (_is_command(line) and line in completed)]
            if todo_clean != todo:
                _write_lines(self.todo, todo_clean)
            # Claim one stop token under the same lock as level tasks. Remove
            # by index (not by value): several identical STOPs must stop several
            # workers, not be collapsed into one as duplicate tasks would be.
            for index, line in enumerate(todo_clean):
                if _is_stop_instruction(line):
                    _write_lines(self.todo, todo_clean[:index] + todo_clean[index + 1:])
                    return _STOP, True
            for command in todo_clean:
                if not _is_command(command) or command in doing:
                    continue
                # Write doing first. If killed between writes, other runners
                # see it in doing and will not take the lingering todo line.
                _write_lines(self.doing, [*doing, command])
                _write_lines(self.todo, [line for line in todo_clean if line != command])
                return command, True
            return None, any(_is_command(line) for line in doing)

    def finish(self, command: str) -> None:
        with _locked(self.directory):
            doing = _commands(self.doing)
            if command not in doing:
                raise RuntimeError(f"command not present in doing.txt: {command}")
            done = _commands(self.done)
            if command not in done:
                _write_lines(self.done, [*done, command])
            _write_lines(self.doing, [line for line in doing if line != command])
            # Clear duplicated todo entries left before claim or after crashes.
            todo = _commands(self.todo)
            if command in todo:
                _write_lines(self.todo, [line for line in todo if line != command])

    def requeue(self, command: str, replacement: str) -> None:
        with _locked(self.directory):
            doing = _commands(self.doing)
            if command not in doing:
                raise RuntimeError("command no longer in doing.txt")
            todo = _commands(self.todo)
            # Remove a duplicate original left by a crash mid-claim. Otherwise
            # the old full campaign could run alongside the resumed version.
            todo = [line for line in todo if line != command]
            # Requeue at the front: it was already the oldest claimed work.
            _write_lines(self.todo, ([replacement] if replacement not in todo else []) + todo)
            _write_lines(self.doing, [line for line in doing if line != command])


def _flag_value(argv: list[str], names: set[str]) -> str | None:
    found = None
    for i, token in enumerate(argv):
        if token in names and i + 1 < len(argv):
            found = argv[i + 1]
        else:
            for flag in names:
                if token.startswith(flag + "="):
                    found = token[len(flag) + 1:]
    return found


def _remove_flags(argv: list[str], with_value: set[str], switches: set[str]) -> list[str]:
    result = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in with_value:
            i += 2
        elif any(token.startswith(flag + "=") for flag in with_value):
            i += 1
        elif token in switches or any(token.startswith(flag + "=") for flag in switches):
            i += 1
        else:
            result.append(token)
            i += 1
    return result


@dataclass
class Progress:
    round_no: int | None = None  # one-based *outer* round
    total: int | None = None     # 0 denotes infinite
    splice: str | None = None
    route_round: int | None = None
    route_total: int | None = None

    @staticmethod
    def _total(text: str) -> int:
        return 0 if text == "∞" else int(text)

    def observe(self, line: str) -> None:
        route = _ROUTE.search(line)
        if route:
            self.route_round = int(route.group(1))
            self.route_total = self._total(route.group(2))
            self.round_no = self.route_round
            self.total = self.route_total
            self.splice = None
        stage = _STAGE.search(line)
        if stage:
            self.round_no = self.route_round if self.route_round is not None else int(stage.group(1))
            self.total = self.route_total if self.route_round is not None else self._total(stage.group(2))
            self.splice = stage.group(4)
        # In a non-alternate campaign this is emitted after completing every
        # stage. If interrupted between rounds, start the next round afresh.
        complete = _ROUND_COMPLETE.search(line)
        if complete and self.route_round is None and self.total is not None:
            self.round_no = int(complete.group(1)) + 1
            self.splice = None


def resume_command(command: str, progress: Progress) -> str:
    """Return a conservative suffix-campaign command using observed progress.

    No log / uncertain progress means rerun the original command. The new
    --auto-runs is the number of rounds *remaining including the active one*.
    """
    if progress.round_no is None or progress.total is None or progress.splice is None:
        # There may be a configured start stage in TOML; do not silently
        # drop it at a round boundary when the first stage is unknown.
        return command
    if progress.total > 0 and progress.round_no > progress.total:
        # End-of-campaign merge / output work: do not skip it based on guesses.
        return command
    try:
        argv = _tas_arguments(command)
    except ValueError:
        return command
    # Only named-splice work is safe to resume using these options.
    if not any(item in argv[:2] for item in ("multi", "m", "auto", "a", "multi-splicer")):
        return command
    if any(item == "--single-splice" or item.startswith("--single-splice=") or
           item == "--splice-from-best" or item.startswith("--splice-from-best=")
           for item in argv):
        # Existing CLI rejects --start-at-splice with these modes.
        return command
    remaining = (0 if progress.total == 0 else progress.total - progress.round_no + 1)
    if remaining < 0:
        return command
    revised = _remove_flags(argv, _START_FLAGS | _RUN_FLAGS, _FIRST_ONLY_FLAGS)
    revised += ["--auto-runs", str(remaining)]
    revised += ["--start-at-splice", progress.splice]
    if remaining == 0 or remaining > 1:
        revised.append("--start-at-splice-first-round-only")
    return shlex.join(revised)


def _log_path(queue: Queue, command: str) -> Path:
    directory = queue.directory / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(command.encode("utf-8")).hexdigest()[:16]
    return directory / (f"{digest}-{time.time_ns()}-{os.getpid()}.log")


def _latest_log(queue: Queue, command: str) -> Path | None:
    digest = hashlib.sha256(command.encode("utf-8")).hexdigest()[:16]
    found = sorted((queue.directory / "logs").glob(f"{digest}-*.log"))
    return found[-1] if found else None


def progress_from_log(path: Path | None) -> Progress:
    progress = Progress()
    if path is not None and path.is_file():
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                progress.observe(line)
    return progress


def _signal_group(process: subprocess.Popen[str], sig: int) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            if sig == signal.SIGINT:
                process.send_signal(signal.CTRL_BREAK_EVENT)
            elif sig == signal.SIGTERM:
                process.terminate()
            else:
                process.kill()
        else:
            os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def _stop_child(process: subprocess.Popen[str], grace: float) -> None:
    _signal_group(process, signal.SIGINT)
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        _signal_group(process, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _signal_group(process, signal.SIGKILL if os.name != "nt" else signal.SIGTERM)
            process.wait()


def _run_command(command: str, cwd: Path, log: Path, grace: float) -> tuple[int, bool]:
    argv = _tas_arguments(command)
    # Never execute the first queue token as a program. Even --cwd cannot
    # redirect the entrypoint away from the trusted adjacent TAS script.
    script = Path(__file__).resolve().with_name("tas.py")
    if not script.is_file() or script.is_symlink():
        raise ValueError(f"trusted tas.py is missing or is a symlink: {script}")
    launch = [sys.executable, str(script), *argv]
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
    # stdout/stderr are pipes in tas.py and every optimiser it launches.
    # Forward the actual terminal status without changing subprocess I/O or
    # overriding the optimiser's --no-color option / TOML settings.
    terminal = sys.stdout.isatty()
    env = os.environ.copy()
    env["NV14_QUEUE_TTY"] = "1" if terminal else "0"
    with log.open("w", encoding="utf-8") as output:
        output.write(f"# tas.py arguments: {command}\n")
        output.write(f"# executable: {shlex.join(launch)}\n")
        output.flush()
        process = subprocess.Popen(
            launch, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            start_new_session=(os.name != "nt"), creationflags=flags,
        )

        def tee():
            assert process.stdout is not None
            for line in process.stdout:
                # Keep recovery logs searchable and free of display styling.
                # Preserve the original colours (including nested styles and
                # multi-line reports) only on the interactive display.
                plain = _SGR_ESCAPE.sub("", line)
                output.write(plain)
                output.flush()
                try:
                    sys.stdout.write(line if terminal else plain)
                    sys.stdout.flush()
                except OSError:
                    pass

        reader = threading.Thread(target=tee, daemon=True)
        reader.start()
        interrupted = False
        try:
            while process.poll() is None:
                time.sleep(0.15)
        except KeyboardInterrupt:
            interrupted = True
            print("\n[queue] stopping optimiser and saving its state...", flush=True)
            _stop_child(process, grace)
        finally:
            reader.join(timeout=10)
        return process.wait(), interrupted


def run_worker(queue: Queue, cwd: Path, poll: float, grace: float, once: bool) -> int:
    while True:
        command, outstanding = queue.claim()
        if command == _STOP:
            print("[queue] STOP instruction consumed; exiting this runner", flush=True)
            return 0
        if command is None:
            if not outstanding:
                print("[queue] all tasks complete", flush=True)
                return 0
            try:
                time.sleep(poll)
            except KeyboardInterrupt:
                return 130
            continue
        log = _log_path(queue, command)
        print(f"[queue] claimed: {command}\n[queue] logging to {log}", flush=True)
        try:
            rc, interrupted = _run_command(command, cwd, log, grace)
        except (OSError, ValueError) as exc:
            # Leave failed jobs in doing, rather than endlessly relaunching a
            # malformed command. Operator can fix the entry before recovery.
            print(f"[queue] launch failed ({exc}); left in doing.txt. "
                  "Use 'recover --line N --force' after fixing it."
                  + ("" if once else "\n[queue] continuing with next task"),
                  file=sys.stderr, flush=True)
            if once:
                return 1
            continue
        if interrupted or rc in (130, -signal.SIGINT):
            progress = progress_from_log(log)
            replacement = resume_command(command, progress)
            queue.requeue(command, replacement)
            print(f"[queue] interrupted; requeued first: {replacement}", flush=True)
            return 130
        if rc != 0:
            print(f"[queue] command exited {rc}; left in doing.txt for inspection: {log}"
                  + ("" if once else "\n[queue] continuing with next task"),
                  file=sys.stderr, flush=True)
            if once:
                return 1
            continue
        queue.finish(command)
        print("[queue] completed; moved to done.txt", flush=True)
        if once:
            return 0


def _recover(queue: Queue, line: int, log_path: Path | None, force: bool) -> int:
    if not force:
        print("Refusing to requeue a potentially running optimiser. Stop its process "
              "first, then pass --force.", file=sys.stderr)
        return 2
    _, doing, _ = queue.snapshot()
    active = [cmd for cmd in doing if _is_command(cmd)]
    if line < 1 or line > len(active):
        print(f"No doing.txt entry #{line} (found {len(active)}).", file=sys.stderr)
        return 2
    command = active[line - 1]
    log = log_path or _latest_log(queue, command)
    replacement = resume_command(command, progress_from_log(log))
    queue.requeue(command, replacement)
    print(f"[queue] requeued: {replacement}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--queue-dir", type=Path, default=Path.cwd(),
                        help="directory containing todo.txt, doing.txt, done.txt (default: current directory)")
    parser.add_argument("--cwd", type=Path, default=Path(__file__).resolve().parent,
                        help="working directory for optimiser commands (default: optimiser/)")
    commands = parser.add_subparsers(dest="action")
    runner = commands.add_parser("run", help="claim and execute tasks; start in three terminals")
    runner.add_argument("--once", action="store_true", help="process one task and exit")
    runner.add_argument("--poll", type=float, default=2.0, help="idle check period in seconds")
    runner.add_argument("--interrupt-grace", type=float, default=30.0,
                        help="seconds for child to save/exit after Ctrl+C")
    commands.add_parser("stop", help="stop one runner at its next queue claim, without interrupting its level")
    commands.add_parser("status", help="show queued, running, and completed commands")
    recovery = commands.add_parser("recover", help="manually requeue a stopped/crashed entry")
    recovery.add_argument("--line", type=int, required=True, help="one-based doing.txt command number")
    recovery.add_argument("--log", type=Path, help="log to use for round/splice progress (default: latest)")
    recovery.add_argument("--force", action="store_true", help="confirm the command is no longer running")
    args = parser.parse_args(argv)
    if not args.action:
        parser.print_help()
        return 2
    queue = Queue(args.queue_dir)
    if args.action == "stop":
        queue.request_stop()
        print("[queue] queued one STOP; the next runner to request work will exit", flush=True)
        return 0
    if args.action == "status":
        for name, lines in zip(("todo", "doing", "done"), queue.snapshot()):
            active = [line for line in lines if _is_command(line)]
            stops = sum(_is_stop_instruction(line) for line in lines) if name == "todo" else 0
            suffix = f", {stops} pending STOP instruction(s)" if stops else ""
            print(f"{name}.txt: {len(active)} command(s){suffix}")
            for i, command in enumerate(active, 1):
                print(f"  {i}. {command}")
        return 0
    if args.action == "recover":
        return _recover(queue, args.line, args.log, args.force)
    if args.poll <= 0 or args.interrupt_grace <= 0:
        parser.error("--poll and --interrupt-grace must be positive")
    try:
        return run_worker(queue, args.cwd.resolve(), args.poll, args.interrupt_grace, args.once)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
