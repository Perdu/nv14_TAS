import math
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import LiteralScalarString

SCRIPT_DIR = Path(__file__).resolve().parent
DEMO_DATA_FILE = SCRIPT_DIR / 'tas' / 'level_data.yml'
RTA_DEMO_DATA_FILE = SCRIPT_DIR / 'tas' / 'level_data_rta.yml'
DEFAULT_OPTIMIZATION_LEVEL = 2
TICKS_PER_SECOND = 40


class NHighError(Exception):
    pass


class FixedThreeFloat(float):
    """A YAML float which is always emitted with three decimal places."""


def _represent_fixed_three(representer, value):
    return representer.represent_scalar(
        'tag:yaml.org,2002:float', f"{value:.3f}"
    )


def parse_decimal_score(value, description):
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise NHighError(f'{description} is not a numeric score: {value!r}') from exc
    if not result.is_finite():
        raise NHighError(f'{description} is not a finite score: {value!r}')
    return result


def parse_saved_highscore(value, description):
    """Parse a numeric score while preserving an archive route qualifier."""
    try:
        return parse_decimal_score(value, description), None
    except NHighError as numeric_error:
        text = str(value).strip()
        match = re.fullmatch(
            r'(?P<prefix>.+?,\s*)(?P<score>[+-]?(?:\d+(?:\.\d*)?|\.\d+))',
            text,
        )
        if match is None:
            raise numeric_error
        return (
            parse_decimal_score(match.group('score'), description),
            match.group('prefix'),
        )


def get_demo_frame_count(demo):
    replay = get_replay_string(demo)
    try:
        frame_text, packed_words = replay.split(':', 1)
        number_of_frames = int(frame_text)
        words = [int(word) for word in packed_words.split('|') if word != '']
    except (TypeError, ValueError) as exc:
        raise NHighError('Replay has invalid frame or packed-input data') from exc
    required_words = (number_of_frames + 6) // 7
    if number_of_frames < 0 or len(words) < required_words:
        raise NHighError('Replay has invalid packed input data')
    return number_of_frames


def get_replay_string(demo):
    """Return the final complex-replay field from a raw or combined demo."""
    replay = demo.strip().rstrip('#').rsplit('#', 1)[-1]
    if not re.match(r'^\d+:', replay):
        raise NHighError('Could not find a complex replay in the demo data')
    return replay


class DistanceToDoorError(RuntimeError):
    pass


def emulate_distance_to_door(demo):
    """Signed circle-edge gap after the last input, without a neutral tick."""
    optimizer_dir = SCRIPT_DIR / 'optimiser'
    if not optimizer_dir.is_dir():
        raise DistanceToDoorError(f'Optimiser directory not found: {optimizer_dir}')
    optimizer_path = str(optimizer_dir)
    if optimizer_path in sys.path:
        sys.path.remove(optimizer_path)
    sys.path.insert(0, optimizer_path)
    for module_name in ('nv14_engine', 'nv14_replay'):
        loaded_path = getattr(sys.modules.get(module_name), '__file__', None)
        if loaded_path is not None and Path(loaded_path).resolve().parent != optimizer_dir.resolve():
            raise DistanceToDoorError(f'Conflicting {module_name} module: {loaded_path}')
    try:
        from nv14_engine import StaticColliderKind, parse_level_string
        from nv14_replay import decode_complex_replay, parse_combined_level_replay

        combined = parse_combined_level_replay(demo)
        parsed_level = parse_level_string(combined.level_string, simulate_enemies=True)
        frames = decode_complex_replay(combined.replay_string).frames
        if not frames:
            raise ValueError('Replay has no final input frame')
        doors = [entry for entry in parsed_level.static_world.by_ref.values()
                 if entry.kind == StaticColliderKind.EXIT_DOOR]
        if not doors:
            raise ValueError('Level has no exit circle')
        state = parsed_level.initial_state()
        for frame in frames:
            # Preserve the recorded jump-trigger bits and apply every input.
            state.step(frame, parsed_level.tiles)
        player = state.player
        gaps = [math.hypot(player.pos.x - door.x, player.pos.y - door.y)
                - player.r - door.r for door in doors]
        if not all(math.isfinite(gap) for gap in gaps):
            raise ValueError('Non-finite final position/distance')
        return min(gaps)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise DistanceToDoorError(f'Could not calculate distance_to_door: {exc}') from exc


def _load_demo_data():
    yaml = YAML()
    yaml.preserve_quotes = True  # keep existing quoting
    yaml.width = 8192  # prevent line wrapping
    yaml.representer.add_representer(FixedThreeFloat, _represent_fixed_three)
    with open(DEMO_DATA_FILE, 'r', encoding='utf-8') as f:
        data = yaml.load(f)
    return yaml, data


def update_optimization_level(episode, level, optimization_level, score_type="Speedrun"):
    """Update metadata for an existing run without processing its replay."""
    level_id = f"{episode}-{level}"
    try:
        yaml, data = _load_demo_data()
        if data is None or level_id not in data or score_type not in data[level_id]:
            raise NHighError(f'{DEMO_DATA_FILE} has no {score_type} record for {level_id}')
        record = data[level_id][score_type]
        if record.get("optimization_level") != optimization_level:
            if "optimization_level" not in record and "distance_to_door" in record:
                record.insert(list(record).index("distance_to_door"),
                              "optimization_level", optimization_level)
            elif "optimization_level" not in record and "demo" in record:
                record.insert(list(record).index("demo"),
                              "optimization_level", optimization_level)
            else:
                record["optimization_level"] = optimization_level
            _write_demo_data(yaml, data)
    except (OSError, UnicodeError, YAMLError) as exc:
        raise NHighError(f'Could not update {DEMO_DATA_FILE}: {exc}') from exc
    print(f'{level_id} ({score_type}): optimization level = {optimization_level}')


def save_demo(
    demo,
    episode,
    level,
    score_type="Speedrun",
    authors='zapkt',
    optimization_level=None,
    highscore_ticks=None,
    preserve_default_authors=True,
):
    yaml, data = _load_demo_data()
    level_id = f"{episode}-{level}"
    number_of_frames = get_demo_frame_count(demo)

    # Calculate difference with rta
    with open(RTA_DEMO_DATA_FILE, 'r', encoding='utf-8') as f:
        data_rta = yaml.load(f)
    if level_id not in data_rta or score_type not in data_rta[level_id]:
        raise NHighError(
            f'{RTA_DEMO_DATA_FILE} has no {score_type} record for {level_id}'
        )
    if score_type == "Speedrun":
        score = f"{number_of_frames} f"
        score_diff = int(str(data_rta[level_id][score_type]["time"]).split(" ", 1)[0])
        difference = score_diff - number_of_frames
        diff_s = 0.025 * difference
        diff_str_total = f"{difference} f ({diff_s:.3f})"
        score_decimal = None
    elif score_type == "Highscore":
        if highscore_ticks is None:
            highscore_ticks = emulate_highscore_ticks(demo)
        score_decimal = Decimal(highscore_ticks) / TICKS_PER_SECOND
        rta_score = parse_decimal_score(
            data_rta[level_id][score_type]["time"],
            f'RTA highscore for {level_id}',
        )
        lead = score_decimal - rta_score
        score = FixedThreeFloat(score_decimal)
        diff_str_total = FixedThreeFloat(lead)
    else:
        raise NHighError(f'Unknown score type: {score_type}')

    corrected_highscore_key = False
    if (
        score_type == "Highscore"
        and level_id in data
        and "Highscore" not in data[level_id]
        and "Highsore" in data[level_id]
    ):
        print(f'Correcting misspelled Highsore key for {level_id}.')
        data[level_id]["Highscore"] = data[level_id].pop("Highsore")
        corrected_highscore_key = True
    distance_to_door = emulate_distance_to_door(demo)
    previous_stats = None
    same_run = False
    unchanged = False
    if level_id in data and score_type in data[level_id]:
        existing_record = data[level_id][score_type]
        # Recreating a dict to ensure we insert optimization_level at the right place
        # (because order depends on insert in dict)
        if authors is None or preserve_default_authors:
            # Don't override authors list if default
            new_authors = existing_record.get("authors", authors)
        else:
            new_authors = authors
        if optimization_level is not None:
            new_optimization_level = optimization_level
        else:
            new_optimization_level = existing_record.get(
                "optimization_level", DEFAULT_OPTIMIZATION_LEVEL
            )
        saved_demo = existing_record.get("demo")
        same_run = isinstance(saved_demo, str) and saved_demo.strip() == demo.strip()
        saved_distance = existing_record.get("distance_to_door")
        saved_score_distance_to_door = (
            float(saved_distance) if saved_distance is not None else None
        )
        previous_distance = (
            saved_distance if saved_distance is not None else "unavailable"
        )
        if score_type == "Speedrun":
            saved_score = int(str(existing_record["time"]).split()[0])
            previous_difference = score_diff - saved_score
            previous_stats = (
                f"Previous: Difference with 0th: -{previous_difference} f "
                f"({previous_difference * 0.025:.3f}), distance to door: {previous_distance}"
            )
            if saved_score < number_of_frames or (
                saved_score == number_of_frames
                and saved_score_distance_to_door is not None
                and saved_score_distance_to_door < distance_to_door
            ):
                print(f"Error: saved level already has a better score ({saved_score}, distance to door: {previous_distance}) than score you're trying to save ({number_of_frames}, {distance_to_door}). Not saving.")
                return False
            if (
                saved_score == number_of_frames
                and saved_score_distance_to_door == distance_to_door
                and not same_run
            ):
                print("Same score and distance to door, but different replay. Not saving.")
                return False
        else:
            saved_score, score_prefix = parse_saved_highscore(
                existing_record["time"],
                f'Saved highscore for {level_id}',
            )
            previous_stats = (
                f"Previous: Highscore: {saved_score:.3f}, "
                f"lead over 0th: {saved_score - rta_score:.3f}"
            )
            if saved_score > score_decimal:
                print(
                    f"Error: saved level already has a better highscore "
                    f"({saved_score:.3f}, distance to door: {previous_distance}) than score you're trying to save ({score_decimal}, {distance_to_door}). Not saving."
                )
                return False
            if score_prefix is not None:
                score = f'{score_prefix}{score_decimal:.3f}'
        new_dict = {
            "time": score,
            'diff_with_0th': diff_str_total,
            "authors": new_authors,
            "optimization_level": new_optimization_level,
            "distance_to_door": distance_to_door,
            "demo": saved_demo if same_run else LiteralScalarString(demo)
        }
        if authors is None and 'authors' not in existing_record:
            del new_dict['authors']
        # Retain secondary demos, any existing type, and other archive metadata
        # not managed by this script.  Do not add or overwrite a type value.
        for key, value in existing_record.items():
            if key not in new_dict:
                new_dict[key] = value
        # Compare the complete record, including derived statistics and metadata.
        # Preserve the existing demo scalar for identical replays (YAML may add
        # a trailing newline when loading literal blocks).
        unchanged = same_run and new_dict == existing_record and not corrected_highscore_key
        if not unchanged:
            data[level_id][score_type] = new_dict
    else:
        if level_id in data:
            level_data = data[level_id]
        else:
            level_data = {}
        if optimization_level is not None:
            new_optimization_level = optimization_level
        else:
            new_optimization_level = DEFAULT_OPTIMIZATION_LEVEL
        new_record = {
            'time': score,
            'diff_with_0th': diff_str_total,
            'authors': authors,
            'optimization_level': new_optimization_level,
            'distance_to_door': distance_to_door,
            'demo': LiteralScalarString(demo),
        }
        if authors is None:
            del new_record['authors']
        if score_type == 'Highscore' and hasattr(level_data, 'insert'):
            level_data.insert(0, score_type, new_record)
        else:
            level_data[score_type] = new_record
        data[level_id] = level_data

    if not unchanged:
        data = {k: data[k] for k in sorted(data.keys())}
        _write_demo_data(yaml, data)

    print()
    if previous_stats is not None:
        print(previous_stats)
    if score_type == "Speedrun":
        print(f"Difference with 0th: -{difference} f ({diff_s:.3f}), distance to door: {distance_to_door}")
    else:
        print(f"Highscore: {score_decimal:.3f}")
        print(f"Lead over 0th: {lead:.3f}")
    if unchanged:
        print("Same run; nothing changed. Not saving.")
    elif same_run:
        print("Same run; updated metadata or statistics.")
    return True


def _write_demo_data(yaml, data):
    # --- Dump to string first ---
    import io
    buf = io.StringIO()
    yaml.dump(data, buf)
    lines = buf.getvalue().splitlines()

    # --- Insert blank line after demo blocks ---
    block_start_re = re.compile(r'^\s*[^:]+:\s*\|[+-]?\s*(?:#.*)?$')
    result_lines = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        result_lines.append(line)

        # If this line starts a literal block (demo: |  or demo: |+ / |-)
        if block_start_re.match(line):
            key_indent = len(line) - len(line.lstrip(' '))
            # next line must exist and be more indented than the key (block content)
            if i + 1 < n:
                next_line = lines[i + 1]
                next_leading = len(next_line) - len(next_line.lstrip(' '))
                if next_leading > key_indent:
                    # find the end of the block: all following lines that are indented > key_indent
                    j = i + 1
                    while j + 1 < n:
                        nl = lines[j + 1]
                        nl_leading = len(nl) - len(nl.lstrip(' '))
                        # an "indented" blank line (i.e. with spaces) counts as inside the block;
                        # an empty line with no indent is considered outside the block.
                        if nl.strip() == "":
                            if nl_leading <= key_indent:
                                break
                            else:
                                j += 1
                                continue
                        if nl_leading > key_indent:
                            j += 1
                        else:
                            break
                    # append the block content lines (we already appended the block-start)
                    for k in range(i + 1, j + 1):
                        result_lines.append(lines[k])
                    # if the block was a single-line block (only one content line),
                    # ensure exactly one blank line AFTER the block (but don't duplicate).
                    if j == i + 1:
                        if not (j + 1 < n and lines[j + 1].strip() == ""):
                            result_lines.append("")
                    # advance i to the last line of the block (we already appended them)
                    i = j + 1
                    continue  # go to next iteration without the final i += 1
        i += 1

    # --- Write back to file ---
    with open(DEMO_DATA_FILE, 'w', encoding='utf-8') as f:
        f.write("\n".join(result_lines) + "\n")
    # print(f"Updated {DEMO_DATA_FILE}")
