#!/usr/bin/env python3
"""Plot TAS optimization history and optional score/time gains against RTA."""

import argparse
import math
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import yaml

MODES = ("Highscore", "Speedrun")
LEVEL_ID = re.compile(r"[0-9]{2}-[0-4]")
TOTAL_LEVELS = 500
FPS = 40
TIME_VALUE = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(f(?:rames?)?|s(?:ec(?:onds?)?)?)?", re.IGNORECASE)


def git(*args, cwd=None):
    return subprocess.check_output(
        ["git", *args], cwd=cwd, encoding="utf-8"
    )


def load_snapshot(content):
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    data = yaml.load(content, Loader=loader)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Expected a top-level YAML mapping")
    return data


def optimization_counts(content, modes=MODES):
    """Return exact optimization-level counts for each mode in one snapshot."""
    return count_optimizations(load_snapshot(content), modes)


def count_optimizations(data, modes=MODES):
    counts = {mode: Counter() for mode in modes}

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


def parse_time(value, mode):
    """Normalize Highscore to score-seconds and Speedrun to frames."""
    match = TIME_VALUE.fullmatch(str(value).strip())
    if not match:
        raise ValueError(f"Invalid time: {value!r}")
    number = Decimal(match.group(1))
    unit = (match.group(2) or ("s" if mode == "Highscore" else "f")).lower()
    if number < 0:
        raise ValueError(f"Negative time: {value!r}")
    if mode == "Highscore":
        return number / FPS if unit.startswith("f") else number
    return number * FPS if unit.startswith("s") else number


def extract_times(data, modes):
    """Return usable times per level/mode; missing or bad values are not zero."""
    times = {mode: {} for mode in modes}
    invalid = []
    for level_id, entry in data.items():
        level_id = str(level_id)
        if not LEVEL_ID.fullmatch(level_id) or not isinstance(entry, dict):
            continue
        for mode in modes:
            run = entry.get(mode)
            if run is None:
                continue
            if not isinstance(run, dict) or run.get("time") is None:
                invalid.append(f"{level_id}/{mode}: missing time")
                continue
            try:
                times[mode][level_id] = parse_time(run["time"], mode)
            except (ValueError, InvalidOperation) as exc:
                invalid.append(f"{level_id}/{mode}: {exc}")
    return times, invalid


def performance_gains(times, baseline, modes):
    """Net gain over a fixed RTA baseline, on matched levels only."""
    gains = {}
    for mode in modes:
        shared = times[mode].keys() & baseline[mode].keys()
        total = sum((times[mode][key] - baseline[mode][key]
                     for key in shared), Decimal(0))
        if mode == "Speedrun":
            total = -total
        gains[mode] = (float(total), len(shared))
    return gains


def read_history(repo, path, ref, modes=MODES, baseline=None, gains_only=False):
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
            data = load_snapshot(content)
            counts = {} if gains_only else count_optimizations(data, modes)
            gains = None
            invalid = []
            if baseline is not None:
                times, invalid = extract_times(data, modes)
                gains = performance_gains(times, baseline, modes)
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
            if invalid:
                if interactive and progress_width:
                    print("\r" + " " * progress_width + "\r", end="", file=sys.stderr)
                    last_percent = -1
                print(f"Warning: {commit[:12]}: ignoring {len(invalid)} unusable "
                      f"time(s) for gains only (first: {invalid[0]})", file=sys.stderr)
            history.append((date, counts, gains))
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
        history.append((tip_date, *history[-1][1:]))
    if any(b[0] < a[0] for a, b in zip(history, history[1:])):
        print("Warning: commit dates are not monotonic; plotting in Git history order.")
    return history


def plot(history, modes=MODES):
    dates = [row[0] for row in history]
    max_opt = max(7, max((opt for _, counts, _ in history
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
                      for _, counts, _ in history]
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


def plot_gains(history, baseline, modes=MODES):
    """Independent figure for net score gained / frames saved against RTA."""
    dates = [row[0] for row in history]
    fig, axes = plt.subplots(len(modes), 1, figsize=(12, 4 * len(modes)),
                             sharex=True, squeeze=False, constrained_layout=True)
    for ax, mode in zip(axes[:, 0], modes):
        values = [row[2][mode][0] for row in history]
        coverage = [row[2][mode][1] for row in history]
        ax.step(dates, values, where="post", linewidth=2,
                marker="." if len(dates) == 1 else None)
        ax.axhline(0, color="gray", linewidth=1, linestyle="--")
        ax.grid(alpha=0.25)
        ax.set_title(f"{mode} — {values[-1]:+,.3f}" if mode == "Highscore"
                     else f"{mode} — {values[-1]:+,.2f} frames saved "
                          f"({values[-1] / FPS:+,.3f} s)")
        if mode == "Highscore":
            ax.set_ylabel("Net score gained (s)")
        else:
            ax.set_ylabel("Net frames saved")
            secondary = ax.secondary_yaxis("right", functions=(
                lambda frames: frames / FPS, lambda seconds: seconds * FPS))
            secondary.set_ylabel("Equivalent seconds saved")
        ax.text(0.01, 0.98,
                f"Matched levels: {coverage[-1]}/{len(baseline[mode])} at last snapshot",
                transform=ax.transAxes, ha="left", va="top", fontsize=9,
                bbox=dict(facecolor="white", alpha=0.85, edgecolor="none"))
        print(f"{mode}: final net gain {values[-1]:+.3f}; matched levels "
              f"{coverage[-1]}/{len(baseline[mode])} (history range: "
              f"{min(coverage)}–{max(coverage)}).")
    locator = mdates.AutoDateLocator()
    axes[-1, 0].xaxis.set_major_locator(locator)
    axes[-1, 0].xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    axes[-1, 0].set_xlabel("Commit date (UTC)")
    fig.suptitle("TAS performance gains vs fixed RTA baseline", fontsize=15)
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", default="tas/level_data.yml",
                        help="YAML path relative to the repository root")
    parser.add_argument("--ref", default="HEAD", help="Git branch, tag or commit")
    parser.add_argument("--output", "-o", help="Save the plot (e.g. progress.png)")
    chart_group = parser.add_mutually_exclusive_group()
    chart_group.add_argument("--gains", "--performance", action="store_true",
                             help="Also plot a separate score/frames gained figure")
    chart_group.add_argument("--gains-only", action="store_true",
                             help="Plot gains only, without optimization levels")
    parser.add_argument("--rta-file", default="tas/level_data_rta.yml",
                        help="Fixed RTA baseline file, relative to repository root")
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
    baseline = None
    if args.gains or args.gains_only:
        baseline_path = repo / args.rta_file
        try:
            baseline, invalid = extract_times(
                load_snapshot(baseline_path.read_text(encoding="utf-8")), modes)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            parser.error(f"Cannot load RTA baseline {baseline_path}: {exc}")
        if invalid:
            print(f"Warning: RTA baseline has {len(invalid)} unusable time(s) "
                  f"(first: {invalid[0]}).", file=sys.stderr)
        for mode in modes:
            if not baseline[mode]:
                parser.error(f"No usable {mode} times in RTA baseline {baseline_path}")
            if len(baseline[mode]) < TOTAL_LEVELS:
                print(f"Warning: RTA baseline covers only {len(baseline[mode])}/"
                      f"{TOTAL_LEVELS} {mode} levels.", file=sys.stderr)
        print(f"Using fixed RTA baseline: {baseline_path}", file=sys.stderr)
    history = read_history(repo, Path(args.file).as_posix(), args.ref, modes,
                           baseline=baseline, gains_only=args.gains_only)
    figures = []
    if not args.gains_only:
        figures.append(("optimization", plot(history, modes)))
    if baseline is not None:
        figures.append(("gains", plot_gains(history, baseline, modes)))
    if args.output:
        output = Path(args.output)
        if not output.suffix:
            output = output.with_suffix(".png")
        for kind, fig in figures:
            destination = (output.with_name(f"{output.stem}_gains{output.suffix}")
                           if len(figures) > 1 and kind == "gains" else output)
            fig.savefig(destination, dpi=180, bbox_inches="tight")
            print(f"Saved {destination}")
    else:
        plt.show()


if __name__ == "__main__":
    main()
