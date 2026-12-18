#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import yaml
import re
import subprocess

# Display statistics about the TASing progress
# Most of this file is from Chatgpt

RESET = "\033[0m"
TAS_FILE = "tas/level_data.yml"
RTA_FILE = "tas/level_data_rta.yml"
SPLICES_DIR = "volume/splices"


def read_committed_yaml(filename):
    """Read YAML from the latest commit, ignoring staged and unstaged changes."""
    content = subprocess.check_output(
        ["git", "show", f"HEAD:{filename}"],
        encoding="utf-8"
    )
    return yaml.safe_load(content) or {}


def count_multi_splicers():
    """Count distinct levels with a committed multi-splicer.toml file."""
    files = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", SPLICES_DIR + "/"],
        encoding="utf-8"
    ).split("\0")
    pattern = re.compile(rf"{re.escape(SPLICES_DIR)}/([0-9]{{2}}-[0-4])/multi-splicer\.toml")
    levels = {match.group(1) for path in files if (match := pattern.fullmatch(path))}
    count = len(levels)
    print(f"Levels with multi-splicer.toml: {count} ({count / 500 * 100:.2f}%)")
    return count


def count_highscores_and_speedruns(filename, min_opt_level=0):
    data = read_committed_yaml(filename)

    highscores = 0
    speedruns = 0

    # Loop through all top-level entries (like '00-0', '00-1', etc.)
    for key, value in data.items():
        if 'Highscore' in value and float(value["Highscore"]["optimization_level"]) >= float(min_opt_level):
            highscores += 1
        if 'Speedrun' in value and float(value["Speedrun"]["optimization_level"]) >= float(min_opt_level):
            speedruns += 1

#    print("Speedruns done:")
#    for key, value in sorted(data.items()):
#        if 'Speedrun' in value:
#            print(key)

#    for key, value in data.items():
#        if 'Highscore' in value:
#            print(key)

    print(f"Levels already TASed (optimization level >= {min_opt_level}):")
    print(f"Highscores: {highscores}")
    print(f"Speedruns: {speedruns} ({speedruns / 500 * 100:.2f}%)")
    print()

def parse_score(value, score_type="Speedrun"):
    """
    Parse a score value depending on type.
    - Speedrun: frames (e.g., "341 f") → return int frames
    - Highscore: seconds (e.g., "450.825") → return float seconds
    Returns None if parsing fails.
    """
    if value is None:
        return None

    s = str(value).strip().lower()

    # Use regex to find first number
    match = re.search(r"\d+(\.\d+)?", s)
    if not match:
        return None

    num_str = match.group(0)

    try:
        if score_type.lower() == "speedrun":
            return int(float(num_str))
        else:  # Highscore
            return float(num_str)
    except (ValueError, OverflowError):
        return None

def get_total_rta_time_no_loadtimes(rta_data, score_type="Speedrun"):
    total_score = 0
    for value in rta_data.values():
        if not isinstance(value, dict):
            continue
        score_data = value.get(score_type)
        if not isinstance(score_data, dict) or "time" not in score_data:
            continue
        rta_score = parse_score(score_data["time"], score_type)
        if rta_score is not None:
            total_score += rta_score
    return total_score


# AI-generated
def display_time_difference(score_type="Speedrun", sort=True, use_color=True, display_totals=True, number=None):
    """
    Compare TAS vs RTA scores and display total difference with bar charts.
    - Speedrun: display frames
    - Highscore: display seconds
    """
    levels_data = read_committed_yaml(TAS_FILE)
    rta_data = read_committed_yaml(RTA_FILE)
    
    total_tas = 0
    total_rta = 0
    results = []
    missing = []
    
    for key, value in levels_data.items():
        if score_type not in value:
            continue
        tas_score = parse_score(value[score_type]["time"], score_type)
        if tas_score is None:
            continue
        
        # Find RTA score
        rta_score = None
        if key in rta_data:
            rta_entry = rta_data[key]
            if isinstance(rta_entry, dict):
                # Try top-level 'time'
                if "time" in rta_entry and score_type.lower() != "speedrun":
                    rta_score = parse_score(rta_entry["time"], score_type)
                # Try nested score_type
                elif score_type in rta_entry and "time" in rta_entry[score_type]:
                    rta_score = parse_score(rta_entry[score_type]["time"], score_type)
        
        if rta_score is None:
            missing.append(key)
            continue
        
        if score_type.lower() == "speedrun":
            # Lower is better: positive means time saved by the TAS.
            diff = rta_score - tas_score
        else:
            # Higher is better: positive means score gained by the TAS.
            diff = tas_score - rta_score
        perc_diff = (diff / rta_score) * 100 if rta_score else 0
        total_tas += tas_score
        total_rta += rta_score
        results.append((key, tas_score, rta_score, diff, perc_diff))
    
    if not results:
        print("No valid entries found.")
        if missing:
            print(f"\n⚠ Missing RTA entries for: {', '.join(missing)}")
        return
    
    # Helper function to create colored bar chart
    def create_bar(value, max_value, width=40, use_color_gradient=False, use_color=True):
        """Create a colored horizontal bar based on value magnitude"""
        # Color codes (ANSI)
        GREEN = '\033[92m'
        YELLOW = '\033[93m'
        ORANGE = '\033[38;5;208m'
        RED = '\033[91m'
        RESET = '\033[0m'
        
        # Determine color based on value thresholds
        abs_val = abs(value)
        if use_color_gradient:
            if abs_val < max_value * 0.25:
                color = GREEN
            elif abs_val < max_value * 0.5:
                color = YELLOW
            elif abs_val < max_value * 0.75:
                color = ORANGE
            else:
                color = RED
        else:
            if value > 0:
                color = GREEN
            else:
                color = RED

        # Calculate bar length
        bar_length = int((abs_val / max_value) * width) if max_value > 0 else 0
        bar_length = min(bar_length, width)
        
        bar = '█' * bar_length
        if use_color:
            return f"{color}{bar}{RESET}"
        else:
            return f"{bar}"
    
    # Display with bar charts
    unit = "f" if score_type.lower() == "speedrun" else "s"
    if sort:
        if score_type.lower() == "speedrun":
            sort_type_text = "time saved over 0th"
        else:
            sort_type_text = "score gained over 0th"
    else:
        sort_type_text = "level"

    # Find max difference for scaling bars
    max_diff = max(abs(diff) for _, _, _, diff, _ in results)
    
    # Find max widths for alignment
    max_key_len = max(len(key) for key, _, _, _, _ in results)
    if score_type.lower() == "speedrun":
        max_tas_len = max(len(str(int(tas))) for _, tas, _, _, _ in results)
        max_rta_len = max(len(str(int(rta))) for _, _, rta, _, _ in results)
        max_diff_len = max(len(str(int(abs(diff)))) for _, _, _, diff, _ in results)
        perc_diff_len = max(len(f"{abs(perc_diff):.2f}") for _, _, _, _, perc_diff in results)
    else:
        max_tas_len = max(len(f"{tas:.3f}") for _, tas, _, _, _ in results)
        max_rta_len = max(len(f"{rta:.3f}") for _, _, rta, _, _ in results)
        max_diff_len = max(len(f"{abs(diff):.3f}") for _, _, _, diff, _ in results)
    
    if sort:
        levels = sorted(results, key=lambda x: x[3], reverse=True)
        if number is not None:
            levels = levels[:number]
    else:
        levels = results

    # Display totals
    if results and display_totals:
        if score_type == "Speedrun":
            total_diff = total_rta - total_tas
            total_rta_all_levels = get_total_rta_time_no_loadtimes(rta_data, score_type)
            total_diff_s = total_diff * 0.025
            formatted_diff = format_seconds(total_diff_s)
            formatted_tas = format_seconds(total_tas * 0.025)
            formatted_rta = format_seconds(total_rta * 0.025)
            formatted_rta_all_levels = format_seconds(total_rta_all_levels * 0.025)
            percentage_rta = total_rta / total_rta_all_levels * 100
            avg_diff_per_level = total_diff / 500
            print(f"Total TAS: {total_tas} {unit} ({formatted_tas})")
            print(f"Total RTA: {total_rta} {unit} ({formatted_rta}) / {total_rta_all_levels} f ({formatted_rta_all_levels}) ({percentage_rta:.2f} %)")
            print(f"Total Δ   = -{total_diff} {unit} ({formatted_diff}) ({avg_diff_per_level:.2f}f per level)")
        else:
            total_diff = total_tas - total_rta
            formatted = format_seconds(total_diff)
            print(f"Total TAS: {total_tas:.3f} {unit}")
            print(f"Total RTA: {total_rta:.3f} {unit}")
            print(f"Total Δ   = {total_diff:+.3f} {unit} ({formatted})")
    
    if missing:
        print(f"\n⚠ Missing RTA entries for: {', '.join(missing)}")
    
    print("\n" + "─" * 60)
    number_print = ""
    if number is not None:
        number_print = f" (top {number} levels)"
    print(f"\nTime differences ({score_type}) — RTA vs TAS (sorted by {sort_type_text}){number_print}:\n")
    for key, tas, rta, diff, perc_diff in levels:
        bar = create_bar(diff, max_diff, use_color=use_color)
        
        # Format with fixed widths
        if score_type.lower() == "speedrun":
            diff_s = 0.025 * diff
            original_line = f"{key:<{max_key_len}}: TAS={tas:>{max_tas_len}} {unit}  RTA={rta:>{max_rta_len}} {unit}  {-diff:>{max_diff_len+1}} {unit} ({diff_s:.3f}) (-{perc_diff:>{perc_diff_len}.2f}%)"
        else:
            original_line = f"{key:<{max_key_len}}: TAS={tas:>{max_tas_len}.3f} {unit}  RTA={rta:>{max_rta_len}.3f} {unit}  {diff:>+{max_diff_len+1}.3f} {unit}"
        
        print(f"{original_line} {bar}")


def format_seconds(seconds: float) -> str:
    """Format a duration in seconds as HhMmS.sss format."""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    if hours > 0:
        return f"{hours}h{minutes:02d}m{secs:06.3f}s"
    elif minutes > 0:
        return f"{minutes}m{secs:06.3f}s"
    else:
        return f"{secs:.3f}s"


def color_for_progress(done, total=5, use_gradient=True):
    """
    Return a color code representing progress.
    If use_gradient=True, uses smooth red→yellow→green RGB gradient.
    If use_gradient=False, uses simple discrete colors.
    """
    if not use_gradient:
        if done == 0:
            return "\033[91m"  # Red
        elif done < total:
            return "\033[93m"  # Yellow
        else:
            return "\033[92m"  # Green

    # --- Gradient mode ---
    ratio = done / total
    # Red (255,0,0) → Yellow (255,255,0) → Green (0,255,0)
    if ratio < 0.5:
        # Red → Yellow
        r = 255
        g = int(510 * ratio)  # 0 → 255
    else:
        # Yellow → Green
        g = 255
        r = int(510 * (1 - ratio))  # 255 → 0
    return f"\033[38;2;{r};{g};0m"


def emoji_for_progress(done, total=5, use_gradient=True):
    """
    Return an emoji representing progress.

    If use_gradient=True, maps progress smoothly from red → yellow → green emojis.
    If use_gradient=False, uses simple discrete emojis.
    """

    # Clamp values to avoid edge cases
    done = max(0, min(done, total))

    if not use_gradient:
        if done == 0:
            return "🔴"   # Red
        elif done < total:
            return "🟡"   # Yellow
        else:
            return "🟢"   # Green

    # --- Gradient mode ---
    ratio = done / total if total else 1

    # Ordered from "bad" → "good"
    gradient = [
        "🔴",  # 0%
        "🟠",
        "🟠",
        "🟠",
        "🟡",
        "🟢",  # 100%
    ]

    gradient_bars = [
        " ",  # 0%
        "▁",
        "▂",
        "▃",
        "▄",
        "▇",  # 100%
    ]

    gradient_emojinumbers = [
        "0️⃣",
        "1️⃣",
        "2️⃣",
        "3️⃣",
        "4️⃣",
        "5️⃣",  # 100%
    ]

    index = int(ratio * (len(gradient) - 1))
    return gradient[index]


def display_episode_grid(filename, score_type="Speedrun", min_opt_level=0, use_gradient=True, github=False, display_legend=False):
    """
    Display a grid of episodes (00–99), colored according to how many levels (0–4)
    have the given score_type ("Speedrun" or "Highscore").

    Args:
        filename (str): Path to the YAML file.
        score_type (str): "Speedrun" or "Highscore".
        use_gradient (bool): Whether to use RGB gradient colors.
    """
    data = read_committed_yaml(filename)

    # Each episode has 5 levels: 0–4
    episodes = {f"{i:02d}": [False]*5 for i in range(100)}

    for key, value in data.items():
        if '-' not in key:
            continue
        episode, level = key.split('-')
        if episode in episodes and level.isdigit():
            lvl = int(level)
            if 0 <= lvl < 5 and score_type in value and float(value[score_type]['optimization_level']) >= float(min_opt_level):
                episodes[episode][lvl] = True

    print(f"Episode {score_type} Grid (optimization level >= {min_opt_level}):\n")
    for row in range(10):
        line = []
        for col in range(10):
            ep = f"{col}{row}"
            if ep not in episodes:
                display = ep
            else:
                done = sum(episodes[ep])
                if github:
                    emoji = emoji_for_progress(done, total=5, use_gradient=use_gradient)
                    display = f"{emoji}{ep}"
                else:
                    color = color_for_progress(done, total=5, use_gradient=use_gradient)
                    display = f"{color}{ep}{RESET}"
            line.append(display)
        print(" ".join(line))

    if display_legend:
        print("\nLegend:")
        for i in range(6):
            if github:
                emoji = emoji_for_progress(i, total=5, use_gradient=use_gradient)
                print(f"{emoji}{i}/5", end=" ")
            else:
                color = color_for_progress(i, total=5, use_gradient=use_gradient)
                print(f"{color}{i}/5{RESET}", end=" ")
        print(f"→ levels with {score_type}")


if __name__ == "__main__":
    filename = TAS_FILE
    count_multi_splicers()
    print()
    count_highscores_and_speedruns(filename, min_opt_level=0)
    count_highscores_and_speedruns(filename, min_opt_level=4)
    count_highscores_and_speedruns(filename, min_opt_level=5)
    count_highscores_and_speedruns(filename, min_opt_level=6)
    count_highscores_and_speedruns(filename, min_opt_level=7)
    github = False
    if len(sys.argv) > 1 and sys.argv[1] == "github":
        github = True
    if github:
        use_color = False
    else:
        use_color = True
    print()
    # display_episode_grid(filename, "Speedrun", min_opt_level=0, use_gradient=True, github=github, display_legend=True)
    # print()
    display_episode_grid(filename, "Speedrun", min_opt_level=4, use_gradient=True, github=github, display_legend=False)
    print()
    display_episode_grid(filename, "Speedrun", min_opt_level=5, use_gradient=True, github=github, display_legend=False)
    print()
    display_episode_grid(filename, "Speedrun", min_opt_level=6, use_gradient=True, github=github, display_legend=False)
    print()
    display_episode_grid(filename, "Speedrun", min_opt_level=7, use_gradient=True, github=github, display_legend=False)
    print()
    display_time_difference("Speedrun", sort=True, use_color=use_color, display_totals=True, number=20)
    display_time_difference("Speedrun", sort=False, use_color=use_color, display_totals=False)
    print()
    display_episode_grid(filename, "Highscore", min_opt_level=0, use_gradient=True, github=github, display_legend=True)
    print()
    display_episode_grid(filename, "Highscore", min_opt_level=4, use_gradient=True, github=github, display_legend=False)
    print()
    display_episode_grid(filename, "Highscore", min_opt_level=5, use_gradient=True, github=github, display_legend=False)
    print()
    display_episode_grid(filename, "Highscore", min_opt_level=6, use_gradient=True, github=github, display_legend=False)
    print()
    display_time_difference("Highscore", sort=True, use_color=use_color, display_totals=True, number=20)
    display_time_difference("Highscore", sort=False, use_color=use_color, display_totals=False)
