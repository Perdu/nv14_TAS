#!/usr/bin/env python3
"""Plot cumulative TAS optimization levels from committed Git snapshots."""

import argparse
import math
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import yaml

MODES = ("Highscore", "Speedrun")
LEVEL_ID = re.compile(r"[0-9]{2}-[0-4]")
TOTAL_LEVELS = 500


def git(*args, cwd=None):
    return subprocess.check_output(
        ["git", *args], cwd=cwd, encoding="utf-8"
    )


def optimization_counts(content, modes=MODES):
    """Return exact optimization-level counts for each mode in one snapshot."""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    data = yaml.load(content, Loader=loader)
    counts = {mode: Counter() for mode in modes}
    if data is None:
        return counts
    if not isinstance(data, dict):
        raise ValueError("Expected a top-level YAML mapping")

    for level_id, entry in data.items():
        if not LEVEL_ID.fullmatch(str(level_id)) or entry is None:
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid entry for {level_id}")
        for mode in modes:
            run = entry.get(mode)
            if run is None:
                continue  # No run for this mode, so it is not optimized yet.
            if not isinstance(run, dict):
                raise ValueError(f"Invalid entry for {level_id}/{mode}")
            opt = run.get("optimization_level")
            if opt is None:
                opt = 1  # Older runs without an optimization level.
            if isinstance(opt, str) and re.fullmatch(r"[+-]?\d+", opt.strip()):
                opt = int(opt)
            elif isinstance(opt, str):
                # Some historical snapshots may quote decimal values.
                try:
                    opt = float(opt)
                except ValueError:
                    pass
            if type(opt) is float and math.isfinite(opt):
                opt = int(opt)  # Truncate towards zero, e.g. 5.5 -> 5.
            if type(opt) is int and opt == -1:
                opt = 1
            if type(opt) is not int or opt < 0:
                raise ValueError(f"Invalid optimization_level for {level_id}/{mode}: {opt!r}")
            counts[mode][opt] += 1
    return counts


def read_history(repo, path, ref, modes=MODES):
    # First-parent history follows the evolution of the selected branch,
    # rather than jumping between snapshots from parallel branches.
    print(f"Finding commits for {path} on {ref}...", file=sys.stderr, flush=True)
    log = git("log", "--first-parent", "--reverse", "--format=%H%x09%ct",
              ref, "--", path, cwd=repo)
    history = []
    skipped = 0
    skipped_at_end = False
    commits = log.splitlines()
    total = len(commits)
    interactive = sys.stderr.isatty()
    last_percent = -1
    progress_width = 0

    def progress(done):
        nonlocal last_percent, progress_width
        percent = 100 * done // total if total else 100
        # Keep redirected logs compact while showing each percent in a terminal.
        if (percent == last_percent or
                (not interactive and done != total and last_percent >= 0
                 and percent - last_percent < 5)):
            return
        filled = percent * 30 // 100
        message = (f"Processing commits: [{'#' * filled}{'-' * (30 - filled)}] "
                   f"{percent:3d}% ({done}/{total}) | skipped: {skipped}")
        if interactive:
            print("\r" + message.ljust(progress_width), end="", file=sys.stderr, flush=True)
            progress_width = max(progress_width, len(message))
        else:
            print(message, file=sys.stderr, flush=True)
        last_percent = percent

    progress(0)
    for index, line in enumerate(commits, start=1):
        commit, timestamp = line.split("\t")
        date = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
        # ls-tree also lets us handle a commit that deletes the YAML file.
        blob = git("ls-tree", commit, "--", path, cwd=repo)
        content = git("show", f"{commit}:{path}", cwd=repo) if blob else ""
        try:
            counts = optimization_counts(content, modes)
        except (ValueError, yaml.YAMLError) as exc:
            skipped += 1
            skipped_at_end = True
            if interactive and progress_width:
                print("\r" + " " * progress_width + "\r", end="", file=sys.stderr)
                last_percent = -1  # Redraw the progress bar after the warning.
            print(f"Warning: skipping {commit[:12]}: cannot parse {path}: {exc}",
                  file=sys.stderr, flush=True)
        else:
            skipped_at_end = False
            history.append((date, counts))
        progress(index)

    if interactive:
        print(file=sys.stderr)
    if skipped:
        print(f"Skipped {skipped} invalid commit(s).", file=sys.stderr)
    if not history:
        raise SystemExit(f"No valid committed snapshots found for {path!r} on {ref}.")

    # Extend the last known state through the selected branch tip.
    tip_date = datetime.fromtimestamp(
        int(git("show", "-s", "--format=%ct", ref, cwd=repo).strip()),
        tz=timezone.utc,
    )
    # Do not extend through a malformed final snapshot as though it were valid.
    if not skipped_at_end and tip_date > history[-1][0]:
        history.append((tip_date, history[-1][1]))
    if any(b[0] < a[0] for a, b in zip(history, history[1:])):
        print("Warning: commit dates are not monotonic; plotting in Git history order.")
    return history


def plot(history, modes=MODES):
    dates = [date for date, _ in history]
    max_opt = max(7, max((opt for _, counts in history
                         for mode in modes for opt in counts[mode]), default=0))
    thresholds = range(1, max_opt + 1)
    colors = plt.get_cmap("turbo")
    fig, axes = plt.subplots(len(modes), 1, figsize=(12, 4 * len(modes)),
                             sharex=True, sharey=True, squeeze=False,
                             constrained_layout=True)
    axes = axes[:, 0]
    for ax, mode in zip(axes, modes):
        for threshold in thresholds:
            # A run at level 7 counts for every threshold from 1 through 7.
            values = [sum(n for opt, n in counts[mode].items() if opt >= threshold)
                      for _, counts in history]
            ax.step(dates, values, where="post", linewidth=1.8,
                    color=colors((threshold - 1) / max(1, max_opt - 1)),
                    label=f"≥ {threshold}", marker="." if len(dates) == 1 else None)
        ax.set_title(mode)
        ax.set_ylabel("Number of levels")
        ax.set_ylim(0, TOTAL_LEVELS + 5)
        ax.set_yticks(range(0, TOTAL_LEVELS + 1, 100))
        ax.grid(alpha=0.25)
        ax.legend(title="Optimization level", ncol=min(max_opt, 7), loc="upper left")
    locator = mdates.AutoDateLocator()
    axes[-1].xaxis.set_major_locator(locator)
    axes[-1].xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    axes[-1].set_xlabel("Commit date (UTC)")
    fig.suptitle("TAS optimization progress — cumulative thresholds", fontsize=15)
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", default="tas/level_data.yml",
                        help="YAML path relative to the repository root")
    parser.add_argument("--ref", default="HEAD", help="Git branch, tag or commit")
    parser.add_argument("--output", "-o", help="Save the plot (e.g. progress.png)")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--mode", type=str.lower,
                            choices=("highscore", "speedrun", "both"), default="both",
                            help="Which mode to plot (default: both)")
    mode_group.add_argument("--highscore", dest="mode", action="store_const",
                            const="highscore", help="Plot Highscore only")
    mode_group.add_argument("--speedrun", dest="mode", action="store_const",
                            const="speedrun", help="Plot Speedrun only")
    args = parser.parse_args()
    modes = tuple(mode for mode in MODES
                  if args.mode == "both" or mode.lower() == args.mode)

    repo = Path(git("rev-parse", "--show-toplevel").strip())
    history = read_history(repo, Path(args.file).as_posix(), args.ref, modes)
    fig = plot(history, modes)
    if args.output:
        fig.savefig(args.output, dpi=180, bbox_inches="tight")
        print(f"Saved {args.output}")
    else:
        plt.show()


if __name__ == "__main__":
    main()
