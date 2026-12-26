"""Integration: optimiser colour output survives the real queue's tee."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from optimiser_queue import progress_from_log
from tests.test_optimiser_queue import _tool_script


def _run(command, *, terminal):
    if not terminal:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout
    if os.name == "nt":
        pytest.skip("POSIX pseudo-terminal")
    import pty

    master, slave = pty.openpty()
    try:
        try:
            result = subprocess.run(command, stdout=slave, stderr=subprocess.STDOUT,
                                    timeout=15)
        finally:
            os.close(slave)
        data = bytearray()
        while True:
            try:
                chunk = os.read(master, 8192)
            except OSError as exc:
                if exc.errno != errno.EIO:  # Linux PTY EOF after slave closes
                    raise
                break
            if not chunk:
                break
            data.extend(chunk)
        output = data.decode("utf-8").replace("\r\n", "\n")
        assert result.returncode == 0, output
        return output
    finally:
        os.close(master)


@pytest.mark.parametrize("terminal,options,want_color", [
    (True, "", True),
    (False, "", False),
    (True, " --no-color", False),
    (True, " --config settings.toml", False),
])
def test_queue_preserves_terminal_colors_but_not_log_escapes(
        tmp_path, monkeypatch, terminal, options, want_color):
    # The fake TAS entry point uses the actual CLI's colour/formatting code,
    # including its argument and TOML parsing, while avoiding a physics run.
    # Its output is always piped, just as when tas.py launches optimise.py.
    runner = _tool_script(tmp_path, '''\
import sys
import nv14_cli as cli

assert not sys.stdout.isatty() and not sys.stderr.isatty()
color = cli.parse_arguments(["auto", "input.txt", *sys.argv[3:]]).color
cli._print_baseline_line("baseline", color=color)
cli._print_best_line("new best", color=color)
cli._print_temporary_line("checkpoint", color=color)
cli._print_check_line("infeasible", feasible=False, color=color, error=True)
cli._print_colored_line("[auto:user-splice] round 2/3 stage 3/4 '456' seed 1/4 [input]",
                        color=color, ansi_color=33)
summary = ("[auto:user-splice:summary:pending] 'end': pending (saved); "
           "splice: frame 100; full run: frame 100; "
           "vs best run: +0 frames saved, +0.2 px saved (min-exit-distance)")
cli._print_user_splice_progress(summary, color=color, level_identifier="12-1")
cli._print_user_splice_progress(summary, color=color)
''')
    # Child runs in the queue directory; make imports of the actual CLI and
    # its dependencies work independently of the caller's working directory.
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        str(Path(path).resolve()) for path in sys.path))
    # A redirected queue must not inherit a stale terminal flag.
    monkeypatch.setenv("NV14_QUEUE_TTY", "1")
    (tmp_path / "todo.txt").write_text("m 12-1" + options + "\n")
    (tmp_path / "settings.toml").write_text("[common]\ncolor=false\n")
    output = _run([sys.executable, str(runner), "--queue-dir", str(tmp_path),
                   "--cwd", str(tmp_path), "run", "--once"], terminal=terminal)

    assert ("\x1b[" in output) == want_color
    if want_color:
        assert "\x1b[34mbaseline\x1b[0m" in output
        assert "\x1b[32mnew best\x1b[0m" in output
        assert "\x1b[33mcheckpoint\x1b[0m" in output
        assert "\x1b[31minfeasible\x1b[0m" in output
        assert output.count("vs best run: \x1b[32m") == 2

    log = next((tmp_path / "logs").glob("*.log"))
    logged = log.read_text(encoding="utf-8")
    assert "\x1b" not in logged
    plain_display = re.sub(r"\x1b\[[0-9;]*m", "", output)
    # All actual child output is retained, with only ANSI styling removed.
    assert "\n".join(logged.splitlines()[2:]) in plain_display
    assert "baseline\nnew best\ncheckpoint\ninfeasible" in logged
    assert "  vs best run: +0 frames, +0.2 px (min-exit-distance)" in logged
    assert "vs best run: +0 frames saved, +0.2 px saved (min-exit-distance)" in logged
    progress = progress_from_log(log)
    assert (progress.round_no, progress.total, progress.splice) == (2, 3, "456")
