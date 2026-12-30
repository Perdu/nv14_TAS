"""Command-line parsing, TOML configuration, dispatch, and output handling."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import multiprocessing
import os
import re
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from nv14_auto import (
    AUTO_OBJECTIVE_HIGHSCORE,
    AUTO_OBJECTIVE_SPEEDRUN,
    AUTO_OBJECTIVES,
    AUTO_REPAIR_SEARCH_ORDER_RANDOM,
    AUTO_REPAIR_SEARCH_ORDERS,
    GOLD_BONUS_TICKS,
    AutoCandidate,
    AutoEvaluation,
    auto_candidate_outcome_key,
    AutoConfig,
    AutoProgress,
    evaluate_replay_with_sentinel,
    optimise_autonomous,
    pre_finish_exit_edge_distance,
    pre_finish_exit_edge_distance_text,
    verify_trimmed_replay,
)
from nv14_score import record_improves
from nv14_auto_parallel import optimise_autonomous_campaign
from nv14_auto_endpoint import (
    AutoEndpointConfig, endpoint_exit_edge_distance, optimise_auto_endpoint_campaign,
)
from nv14_random_splice import (RandomSpliceConfig, optimise_random_splices,
                                _control_preserved)
from nv14_endpoint import EndpointGoal, RequiredJump, verify_endpoint
from nv14_checkpoint import AutoCheckpointError, read_auto_checkpoint
from nv14_endpoint import EARLIEST_OBJECTIVES, SECONDARY_OBJECTIVES, VELOCITY_OBJECTIVES
from nv14_engine import InputFrame, Level, SimulationState, parse_level_string
from nv14_jump import (
    _automatic_jump_worker_count,
    ImmutableJumpSpec,
    JumpSearchResult,
    apply_jump_pattern,
    optimise_jump_patterns,
)
from nv14_local import (
    LocalSearchRunResult,
    jump_press_frames,
    optimise_local_windows,
    successful_jump_frames,
)
from nv14_ltm import (
    LtmError,
    LtmMovie,
    discover_levels_file,
    find_level_record,
    infer_level_id_from_ltm_filename,
    validate_level_id,
)
from nv14_objectives import (
    AxisWindow,
    Evaluation,
    InteractionAvoidance,
    InteractionRequirement,
    TargetSelection,
    evaluate,
    format_interaction_avoidances,
    format_interaction_requirements,
    format_level_objects,
    merge_interaction_avoidances,
    merge_interaction_requirements,
    objective_function,
    parse_target_point,
    reference_interaction_requirements,
    resolve_interaction_avoidance,
    resolve_interaction_requirement,
    resolve_interaction_target,
    resolve_detection_target,
    resolve_target_object,
    target_from_point,
)
from nv14_replay import (
    CombinedLevelReplay,
    ComplexReplay,
    RetimeMutation,
    apply_suffix_retime,
    changed_frame_indices,
    clean_ineffective_air_jumps,
    decode_complex_replay,
    editable_frames,
    encode_complex_replay,
    input_transition_frames,
    parse_combined_level_replay,
)
from nv14_search import evaluate_fixed_replay_native, player_snapshot_key


def _print_best_line(message: str, *, color: bool) -> None:
    """Highlight a new best on TTYs, keeping redirected logs ANSI-free."""
    _print_colored_line(message, color=color, ansi_color=32)


def _print_temporary_line(message: str, *, color: bool) -> None:
    """Highlight an improving splice checkpoint, not a verified final best."""
    _print_colored_line(message, color=color, ansi_color=33)


def _print_baseline_line(message: str, *, color: bool) -> None:
    """Show the starting result in blue, without ANSI escapes in captured logs."""
    _print_colored_line(message, color=color, ansi_color=34)


def _timestamped_line(message: str, *, level_identifier: str | None = None) -> str:
    """Place the level after the timestamp and before the searchable event tag.

    Callers may supply an already timestamped message (e.g. a backend status).
    Neither its timestamp nor an already present level prefix is duplicated.
    """
    stamped = (len(message) >= 11 and message[0] == "[" and message[3] == ":" and
               message[6] == ":" and message[9:11] == "] " and
               all(message[k].isdigit() for k in (1, 2, 4, 5, 7, 8)))
    if stamped:
        prefix, body = message[:11], message[11:]
    else:
        prefix, body = f"[{time.strftime('%H:%M:%S')}] ", message
    if level_identifier and not body.startswith(f"{level_identifier} "):
        body = f"{level_identifier} {body}"
    return prefix + body


def _use_color(color: bool, stream) -> bool:
    # The queue tees both child streams through a pipe. Its environment flag
    # reflects the real display terminal, while its log writer strips ANSI.
    # An explicit --no-color (or color=false in TOML) still takes precedence.
    return color and (stream.isatty() or os.environ.get("NV14_QUEUE_TTY") == "1")


def _print_colored_line(message: str, *, color: bool, ansi_color: int) -> None:
    if _use_color(color, sys.stdout):
        print(f"\x1b[{ansi_color}m{message}\x1b[0m", flush=True)
    else:
        print(message, flush=True)


def _print_check_line(message: str, *, feasible: bool, color: bool,
                      error: bool = False) -> None:
    """Color check results on TTYs; keep redirected output and --no-color clean.

    Check errors go to stderr, while individual results and the final summary
    remain on stdout. The same color convention applies to both streams.
    """
    stream = sys.stderr if error else sys.stdout
    if _use_color(color, stream):
        code = 32 if feasible else 31
        print(f"\x1b[{code}m{message}\x1b[0m", file=stream, flush=True)
    else:
        print(message, file=stream, flush=True)


class _AutoSavedBestColor:
    """Track the best *saved* comparable result, not just this search's input.

    A missing prior file or one that demonstrably never completed cannot
    define a completed-run record. A corrupt file, or a completion that cannot
    be reproduced after canonicalisation, leaves the absolute comparison
    unknown. Only display changes; checkpoint writing stays untouched.
    """

    def __init__(self, best_key: tuple | None, *, comparable: bool = True):
        self.best_key = best_key
        self.comparable = comparable

    def new_absolute_best(self, key: tuple) -> bool:
        if not self.comparable or not record_improves(key, self.best_key):
            return False
        self.best_key = key
        return True


def _auto_saved_best_color_reference(
    source, level, output_path: Path, replay_output_path: Path | None,
    *, objective: str, endpoint_goal=None, goal_paths: Sequence[Path] = (),
    fixed_frame_rank: Callable[[tuple[InputFrame, ...]], tuple | None] | None = None,
    display_context: str = "auto",
) -> _AutoSavedBestColor:
    """Snapshot comparable saved records before live checkpoints overwrite output.

    Named endpoint searches (Auto or Local population) also check their
    permanent splice checkpoint, legacy alias and TXT companion. A supplied
    fixed-frame ranker covers Local's window strategy, where higher scores
    are better; otherwise Auto uses its canonical completed-run ordering.
    """
    paths = [output_path]
    if replay_output_path is not None:
        paths.append(replay_output_path)
    if (endpoint_goal is not None or fixed_frame_rank is not None) and len(goal_paths) == 1:
        name = Path(goal_paths[0]).stem
        stages = _user_splice_output_paths((name,), output_path, replay_output_path)
        named_main, named_replay = stages[name]
        paths.extend((named_main, _user_splice_alias_ltm_path(
            output_path, replay_output_path, name), named_replay))
    best_key = None
    comparable = True
    seen: set[Path] = set()
    evaluator = None
    if endpoint_goal is not None:
        from nv14_endpoint import EndpointEvaluator
        evaluator = EndpointEvaluator(level, endpoint_goal)
    for path in paths:
        if path is None or not path.is_file() or path.resolve() in seen:
            continue
        seen.add(path.resolve())
        try:
            if path.suffix.lower() == ".ltm":
                saved = _load_source(
                    path, levels_file_path=source.levels_file_path,
                    explicit_level_id=source.level_id, ltm_postroll=None,
                    probe_ltm_neutral_tail=False,
                )
                if saved.combined.level_string != source.combined.level_string:
                    raise ValueError("saved replay is for a different level")
                frames = saved.ltm_movie.replay_frames
            else:
                raw = path.read_text(encoding="utf-8").strip()
                try:
                    frames = decode_complex_replay(raw).frames
                except (TypeError, ValueError):
                    frames = decode_complex_replay(
                        parse_combined_level_replay(raw).replay_string).frames
            frames = tuple(editable_frames(frames))
            if fixed_frame_rank is not None:
                key = fixed_frame_rank(frames)
                if key is None:
                    continue
            elif endpoint_goal is not None:
                from nv14_user_splice import _materialise_splice_tail
                result = evaluator.evaluate(_materialise_splice_tail(
                    frames, endpoint_goal.target_frame))
                if not result.feasible:
                    continue
                key = result.objective_key
            else:
                canonical = frames
                # A raw LTM cannot encode N's exact completion boundary. Its
                # importer removes every final neutral N-input row, including
                # legitimate coasting frames *before* the exit. A saved best
                # may therefore be completed even when the inferred replay
                # body fails strict trimmed-replay verification. Recover the
                # recorded neutral tail before judging that record.
                try:
                    result = verify_trimmed_replay(level, frames)
                except ValueError:
                    probe = (tuple(editable_frames(
                        saved.ltm_movie.auto_completion_probe_frames()))
                        if path.suffix.lower() == ".ltm" else frames)
                    observed = evaluate_replay_with_sentinel(level, probe)
                    if not observed.valid or observed.finish_tick is None:
                        # An incomplete/dead checkpoint is not a completed
                        # saved best and cannot veto future green successes.
                        print(f"[{display_context}:checkpoint] saved replay {path} "
                              "does not complete; ignoring as a completed-best "
                              "reference", flush=True)
                        continue
                    canonical = probe[:observed.finish_tick]
                    result = verify_trimmed_replay(
                        level, canonical,
                        expected_finish_tick=observed.finish_tick,
                        expected_gold_mask=observed.final_gold_mask,
                        expected_gold_bonus_ticks=observed.gold_bonus_ticks,
                    )
                if not result.valid:
                    continue
                key = auto_candidate_outcome_key(
                    AutoCandidate((*canonical, InputFrame()), result, "saved"), objective)
            if best_key is None or key < best_key:
                best_key = key
        except (OSError, ValueError, RuntimeError, LtmError) as exc:
            comparable = False
            print(f"[{display_context}:checkpoint] cannot compare saved best {path}: {exc}; "
                  "new checkpoints will be yellow, not falsely marked absolute", flush=True)
    return _AutoSavedBestColor(best_key, comparable=comparable)


def _local_saved_goal_paths(args, config_path: Path | None,
                            input_path: Path) -> tuple[Path, ...]:
    """Recognise a named Local goal passed by ``tas.py local LEVEL SPLICE``.

    Unlike standalone Auto, the Local launcher passes its goal as --config,
    not --goal-config. Only infer the stage name for a config located in the
    level-named splice directory; ordinary shared Local config files must not
    accidentally introduce an unrelated named best into the comparison.
    """
    paths = tuple(getattr(args, "_goal_config_paths", ()))
    if paths:
        return paths
    if (config_path is not None and config_path.parent.name == input_path.stem
            and config_path.suffix.lower() in (".txt", ".toml")):
        return (config_path,)
    return ()


# Keep the semantic summary text in nv14_user_splice independent of terminal
# capabilities.  Only the CLI presentation layer inserts line breaks/ANSI.
_SUMMARY_FIELDS = re.compile(
    r"; (?=(?:propagation: |splice: |full run: |best run has no feasible checkpoint"
    r"|individual splice gain:|cumulative gain through this splice:"
    r"|vs input run:|vs best run:|vs registered run:|distance to door \((?:last input|pre-finish|pre-finish or last input)\):))"
)
_SUMMARY_ROW = re.compile(
    r"^(\[auto:user-splice:summary:(?:pending|propagated|dead-end|empty)\]) "
    r"('[^']+'|\"[^\"]+\"): (.*)$"
)
_SAVED_GAIN = re.compile(
    r"(vs (?:input run|best run|registered run|previous best run|previous absolute best): )"
    r"([+-]\d+)(?= frames\b)"
)
_ARCHIVED_SECTION = re.compile(r"fastest archived section (\d+) frames")
_SECTION_DURATION = re.compile(r"from [^:;]+: (\d+) section frames")
# A gain is meaningful only relative to the reference named on its own line.
# Position dx/dy is deliberately NOT a scored pixel gain. The optional bold
# escapes are inserted by _highlight_user_splice_report before we colour it.
_GAIN_COMPARISON = re.compile(
    r"(?P<label>vs (?:input run|best run|registered run|previous best run|previous absolute best): )"
    r"(?P<value>(?:\x1b\[1m)?(?P<frames>[+-]?\d+)(?:\x1b\[22m)? frames(?: saved)?"
    r"(?:, (?P<pixels>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
    r" px(?: saved)?(?: \([^;\n]*?\))?)?)"
)
def _is_end_splice_gain_report(message: str) -> bool:
    """Inspect the *reported* splice, not a later reference to the end goal."""
    if message.startswith("[auto:user-splice] improved verified final replay (end);"):
        return True
    header = message.partition(";")[0]
    return bool(re.search(r"(?:^|\s)['\"]end['\"]:", header))


def _colorize_splice_gain_comparisons(message: str, *, base_color: int | None,
                                      end_splice: bool = False) -> str:
    """Colour each scored comparison, leaving ranking and event colours alone.

    Two or more saved frames win regardless of pixels. One saved frame with
    nonnegative (or unreported) pixels is also green; one with negative pixels
    is yellow. A positive pixel-only gain is yellow. The named ``end`` splice
    upgrades every positive gain to green. Frame losses, or pixel losses with
    no frame gain, are red; zero change is white. A positive frame gain takes
    priority over a negative pixel delta (the existing green/yellow rules).
    """
    restore = str(base_color) if base_color is not None else "39"

    def highlight(match: re.Match[str]) -> str:
        frames = int(match.group("frames"))
        pixel_text = match.group("pixels")
        pixels = float(pixel_text) if pixel_text is not None else None
        pixel_gain = pixels is not None and pixels > 0
        if end_splice and (frames > 0 or (frames == 0 and pixel_gain)):
            shade = "32"
        elif frames >= 2 or (frames == 1 and (pixels is None or pixels >= 0)):
            shade = "32"
        elif frames == 1 or (frames == 0 and pixel_gain):
            shade = "33"
        elif frames < 0 or (frames == 0 and pixels is not None and pixels < 0):
            shade = "31"
        else:
            # With an event-coloured base, force a no-gain metric to white.
            if base_color is None:
                return match.group(0)
            shade = "39"
        return (match.group("label") + f"\x1b[{shade}m" + match.group("value") +
                f"\x1b[{restore}m")

    return _GAIN_COMPARISON.sub(highlight, message)


def _format_user_splice_report(message: str, *, level_identifier: str | None) -> str:
    """Indent checkpoint summaries and live gains without changing their scores.

    Summary labels are kept stable for log filtering. The timestamp printer
    places the level ID before the tag, so this formatter must not repeat it.
    The status is already in the pending/propagated/dead-end tag.
    """
    if not level_identifier:
        return message
    match = _SUMMARY_ROW.match(message)
    if match:
        tag, stage, rest = match.groups()
        state, sep, details = rest.partition('; ')
        lines = [f"{tag} {stage}:"]
        if not sep:
            return '\n'.join((lines[0], f"  {rest}"))
        if ':summary:pending]' not in tag:
            lines.append(f"  status: {state};")
        for item in _SUMMARY_FIELDS.split(details):
            if item.startswith('individual splice gain:') and lines and lines[-1].startswith('  full run:'):
                lines[-1] += f" {item};"
            elif item.startswith(('vs input run:', 'vs best run:', 'vs registered run:')):
                # The frame and pixel numbers already express the units; the
                # word 'saved' obscures negative deltas and adds visual noise.
                item = re.sub(r"(\bframes|\bpx) saved\b", r"\1", item)
                lines.append(f"  {item};")
            else:
                lines.append(f"  {item};")
        # The last field is not followed by an extra semicolon.
        if lines[-1].endswith(';'):
            lines[-1] = lines[-1][:-1]
        return '\n'.join(lines)

    # The same hierarchy helps while a stage is actively improving, without
    # changing which results qualify as absolute bests or saved checkpoints.
    if message.startswith(("[auto:user-splice:temporary]",
                           "[auto:user-splice:temporary:dead-end]",
                           "[auto:hybrid:gain:absolute]",
                           "[auto:hybrid:gain:input]")):
        for label in ('individual splice gain:', 'cumulative gain through this splice:',
                      'vs input run:', 'vs best run:', 'vs registered run:', 'vs previous absolute best:'):
            message = message.replace('; ' + label, '\n  ' + label)
        message = re.sub(
            r"(new (?:absolute |stage )?best|first feasible|improves input only); (?=frame )",
            r"\1;\n  ", message)
        return message
    if message.startswith('[auto:user-splice] improved verified final replay'):
        tag, _, remaining = message.partition('] ')
        event, _, details = remaining.partition('; ')
        lines = [f"{tag}] {event};"]
        for item in re.split(
                r"; (?=(?:verified completed frames|first eligible verified completion"
                r"|checkpoint-ranked save|verified game completion frame:"
                r"|verified pre-finish exit distance|stage-goal comparison|final-goal comparison|vs input run:|vs registered run:"
                r"|vs previous best run:|new absolute stage best|absolute stage best unchanged))", details):
            lines.append(f"  {item};")
        if lines[-1].endswith(';'):
            lines[-1] = lines[-1][:-1]
        return '\n'.join(lines)
    return message


def _highlight_user_splice_report(message: str, *, base_color: int | None) -> str:
    """Highlight the splice, frame gains, and *strictly faster* archive spans."""
    # Only the named checkpoint in the first line is bold, not the next goal
    # or the earlier checkpoint mentioned in its explanatory fields.
    first, separator, following = message.partition('\n')
    first = re.sub(r"('[^']+'|\"[^\"]+\")(?=:)",
                   lambda m: f"\x1b[1m{m.group()}\x1b[22m", first, count=1)
    message = first + (separator + following if separator else '')
    message = _SAVED_GAIN.sub(
        lambda m: f"{m.group(1)}\x1b[1m{m.group(2)}\x1b[22m", message)
    section = _SECTION_DURATION.search(message)
    archived = _ARCHIVED_SECTION.search(message)
    if (section is not None and archived is not None and
            int(archived.group(1)) < int(section.group(1))):
        fallback = str(base_color) if base_color is not None else '39'
        message = (message[:archived.start()] + '\x1b[31m' +
                   archived.group() + f'\x1b[{fallback}m' +
                   message[archived.end():])
    return message


def _print_user_splice_progress(message: str, *, color: bool,
                                level_identifier: str | None = None) -> None:
    """Print searchable stage tags with readable, terminal-safe detail lines."""
    formatted = _format_user_splice_report(message, level_identifier=level_identifier)
    if formatted != message:
        base = None
        if (message.startswith(('[auto:user-splice:temporary]',
                                '[auto:hybrid:gain:input]')) or
                'new saved stage best' in message):
            base = 33
        elif message.startswith('[auto:user-splice] improved verified final replay'):
            base = 33 if '; absolute stage best unchanged;' in message else 32
        elif message.startswith('[auto:hybrid:gain:absolute]'):
            base = 32
        formatted = _timestamped_line(formatted, level_identifier=level_identifier)
        if _use_color(color, sys.stdout):
            styled = _highlight_user_splice_report(formatted, base_color=base)
            styled = _colorize_splice_gain_comparisons(
                styled, base_color=base,
                end_splice=_is_end_splice_gain_report(message))
            print(f"\x1b[{base}m{styled}\x1b[0m" if base is not None else styled,
                  flush=True)
        else:
            print(formatted, flush=True)
        return
    if message.endswith(" [dead-end]"):
        print(_timestamped_line(message, level_identifier=level_identifier), flush=True)
    elif message.startswith(("[auto:user-splice:baseline]", "[auto:baseline]",
                           "[local:population:baseline]")):
        _print_baseline_line(_timestamped_line(message, level_identifier=level_identifier), color=color)
    elif message.startswith("[auto:user-splice:range-adapted]"):
        _print_colored_line(_timestamped_line(message, level_identifier=level_identifier), color=color, ansi_color=33)
    elif message.startswith("[auto:user-splice:range-warning]"):
        _print_colored_line(_timestamped_line(message, level_identifier=level_identifier), color=color, ansi_color=31)
    elif message.startswith("[auto:hybrid:gain:absolute]"):
        _print_best_line(_timestamped_line(message, level_identifier=level_identifier), color=color)
    elif message.startswith("[auto:hybrid:gain:input]"):
        _print_temporary_line(_timestamped_line(message, level_identifier=level_identifier), color=color)
    elif (message.startswith("[auto:user-splice:temporary]")
          or "new saved stage best" in message
          or "verified stage join" in message):
        _print_temporary_line(_timestamped_line(message, level_identifier=level_identifier), color=color)
    elif (message.startswith("[auto:user-splice] improved ")
          or "improved verified completed replay" in message
          or "verified completed join" in message):
        printer = (_print_temporary_line
                   if (message.startswith('[auto:user-splice] improved verified final replay')
                       and '; absolute stage best unchanged;' in message)
                   else _print_best_line)
        printer(_timestamped_line(message, level_identifier=level_identifier), color=color)
    else:
        line = _timestamped_line(message, level_identifier=level_identifier)
        if _use_color(color, sys.stdout) and message.startswith('[auto:user-splice:summary:'):
            line = _colorize_splice_gain_comparisons(
                line, base_color=None,
                end_splice=_is_end_splice_gain_report(message))
        print(line, flush=True)


@dataclass(frozen=True, slots=True)
class CommonConfig:
    """Configuration shared by the three optimisation subcommands.

    This is the small, mode-independent part of the command configuration.
    The TOML loader still accepts the existing command-line spellings; this
    object is the typed representation used after parsing has finished.
    """

    input_path: Path
    output_path: Path | None
    replay_output_path: Path | None
    levels_file_path: Path | None = None
    level_id: str | None = None
    ltm_postroll: int | None = None
    retime: tuple[tuple[str | int, int], ...] = ()
    config_path: Path | None = None
    simulate_enemies: bool | None = None
    color: bool = True

    @classmethod
    def from_namespace(cls, args: argparse.Namespace) -> "CommonConfig":
        return cls(
            input_path=args.input,
            output_path=args.output,
            replay_output_path=args.replay_output,
            levels_file_path=args.levels_file,
            level_id=args.level_id,
            ltm_postroll=args.ltm_postroll,
            retime=tuple(args.retime),
            config_path=args.config,
            simulate_enemies=args.simulate_enemies,
            color=args.color,
        )


@dataclass(frozen=True, slots=True)
class _LoadedSource:
    """Format-neutral optimiser input plus optional LTM output template."""

    combined: CombinedLevelReplay
    ltm_movie: LtmMovie | None = None
    level_id: str | None = None
    level_record: str | None = None
    levels_file_path: Path | None = None
    promote_ltm_neutral_tail: bool = False


@dataclass(frozen=True, slots=True)
class LocalConfig:
    """Typed local-subcommand configuration.

    Fields deliberately use semantic names (``window_size`` and
    ``jump_start_mutation``) while ``from_namespace`` preserves the existing
    CLI destination names.  Level-dependent values such as the resolved
    interaction atoms and the concrete range are filled by the normal local
    setup after the source replay has been loaded.
    """

    search: str = "windows"
    vx_window: AxisWindow | None = None
    vy_window: AxisWindow | None = None
    target_region: tuple[float, float, float, float] | None = None
    arrival_start: int | None = None
    require_region: tuple[float, float, float, float] | None = None
    require_region_frames: tuple[int, int] | None = None
    require_jump_region: tuple[float, float, float, float] | None = None
    require_jump_frames: tuple[int, int] | None = None
    required_jumps: tuple[RequiredJump, ...] = ()
    require_drone_detection: tuple[str, ...] = ()
    require_drone_detection_frames: tuple[int, int] | None = None
    require_floorguard_detection: tuple[str, ...] = ()
    require_floorguard_detection_frames: tuple[int, int] | None = None
    no_drone_detection: tuple[str, ...] = ()
    no_drone_detection_frames: tuple[int, int] | None = None
    survive_after_goal: int = 0
    top_results: int = 1
    iterations: int = 10000
    beam: int = 32
    rounds: int = 1
    stagnation_rounds: int = 20
    repair_steps: int = 64
    repair_lookback: int = 32
    mutation_span: int = 32
    checkpoint_path: Path | None = None
    resume: bool = False
    target_frame: int | None = None
    frame_range: str | tuple[str, ...] | None = None
    objective: str = "max-x"
    target_object: str | None = None
    target_point: tuple[float, float] | None = None
    x_window: AxisWindow | None = None
    y_window: AxisWindow | None = None
    window_size: int = 4
    local_beam_width: int = 0
    local_search_cache_entries: int = 0
    local_adaptive_windows: bool = False
    local_search_ticks: int = 0
    window_shape: str = "contiguous"
    window_span: int | None = None
    windows_per_pass: int | None = None
    local_inputs: str = "all"
    jump_start_mutation: int = 0
    jump_length_mutation: int = 0
    immutable_jumps: tuple[ImmutableJumpSpec, ...] = ()
    physics_prune: bool = False
    passes: int = 2
    window_order: str = "forward"
    restarts: int = 10
    seed: int | str | None = None
    minimum_improvement: float = 0.0
    require_interaction: tuple[str, ...] = ()
    require_reference_interactions: bool = False
    avoid_interaction: tuple[str, ...] = ()
    workers: int = 0
    python_resimulate: bool = False
    secondary_objective: str | None = None
    target_circle: tuple[float, float, float] | None = None
    velocity_frames: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if self.search not in ("windows", "population"):
            raise ValueError("local search must be windows or population")
        if not 0 <= self.local_beam_width <= 4096:
            raise ValueError("local-beam-width must be between 0 and 4096")
        if not 0 <= self.local_search_cache_entries <= 64:
            raise ValueError("local-search-cache-entries must be between 0 and 64")
        if self.local_search_ticks < 0:
            raise ValueError("local-search-ticks must be non-negative")
        if self.search == "population" and (
            self.local_beam_width or self.local_search_cache_entries
            or self.local_adaptive_windows or self.local_search_ticks
        ):
            raise ValueError("local hybrid search options require --search windows; "
                             "population uses a separate proposal engine")
        if self.search == "windows" and (
            self.objective in EARLIEST_OBJECTIVES or self.objective in VELOCITY_OBJECTIVES
            or self.velocity_frames is not None or self.target_region is not None or self.target_circle is not None
            or self.arrival_start is not None or self.top_results != 1
            or self.require_region is not None or self.require_region_frames is not None
            or self.require_jump_region is not None or self.require_jump_frames is not None
            or self.required_jumps
            or self.checkpoint_path is not None or self.resume
            or self.secondary_objective is not None
            or self.survive_after_goal
        ):
            raise ValueError("endpoint extensions require --search population")
        if self.search == "population":
            if type(self.survive_after_goal) is not int or self.survive_after_goal < 0:
                raise ValueError("survive-after-goal must be a non-negative integer")
            if self.require_region_frames is not None and self.require_region is None:
                raise ValueError("require-region-frames requires require-region")
            if self.required_jumps and self.require_jump_region is not None:
                raise ValueError("require-jumps cannot be combined with require-jump-region")
            if self.require_jump_frames is not None:
                if self.require_jump_region is None:
                    raise ValueError("--require-jump-frames requires --require-jump-region")
                if (len(self.require_jump_frames) != 2
                        or any(type(v) is not int for v in self.require_jump_frames)
                        or not 0 <= self.require_jump_frames[0] <= self.require_jump_frames[1]):
                    raise ValueError("--require-jump-frames must be ordered non-negative integer bounds")
                if self.target_frame is not None and self.require_jump_frames[1] > self.target_frame:
                    raise ValueError("--require-jump-frames must not exceed --target-frame")
            if self.secondary_objective is not None:
                if self.secondary_objective not in SECONDARY_OBJECTIVES:
                    raise ValueError("secondary-objective must be one of: " + ", ".join(SECONDARY_OBJECTIVES))
                if self.objective not in EARLIEST_OBJECTIVES:
                    raise ValueError("--secondary-objective requires an earliest-arrival, earliest-interaction, or earliest-detection objective")
                if (self.secondary_objective == "min-exit-distance"
                        and self.objective != "earliest-interaction"):
                    raise ValueError("--secondary-objective min-exit-distance requires "
                                     "--objective earliest-interaction with an exit-door target")
            for name in ("iterations", "beam", "top_results", "mutation_span"):
                if getattr(self, name) < 1:
                    raise ValueError(f"{name.replace('_', '-')} must be at least 1")
            for name in ("rounds", "stagnation_rounds", "repair_steps", "repair_lookback"):
                if getattr(self, name) < 0:
                    raise ValueError(f"{name.replace('_', '-')} must be non-negative")
            if self.top_results > self.beam:
                raise ValueError("top-results must not exceed beam")
            if self.arrival_start is not None and self.arrival_start < 0:
                raise ValueError("arrival-start must be non-negative")
            if self.resume and self.checkpoint_path is None:
                raise ValueError("--resume requires --checkpoint FILE")
            if self.objective == "earliest-arrival":
                if self.target_region is None and self.target_circle is None:
                    raise ValueError("earliest-arrival requires --target-region or --target-circle")
                if self.target_region is not None and self.target_circle is not None:
                    raise ValueError("earliest-arrival accepts only one of --target-region or --target-circle")
            elif self.target_circle is not None:
                raise ValueError("--target-circle requires --objective earliest-arrival")
            if self.objective in EARLIEST_OBJECTIVES:
                if self.arrival_start is not None and self.target_frame is not None and self.arrival_start > self.target_frame:
                    raise ValueError("--arrival-start must not exceed --target-frame")
            elif self.arrival_start is not None:
                raise ValueError("--arrival-start requires --objective earliest-arrival or earliest-interaction (or earliest-detection)")
        if self.objective not in (
            "earliest-arrival",
            "earliest-interaction",
            "earliest-detection",
            "max-x",
            "min-x",
            "max-y",
            "min-y",
            "min-distance", "max-vx", "min-vx", "max-vy", "min-vy",
        ):
            raise ValueError(
                "local objective must be one of: max-x, min-x, max-y, "
                "min-y, min-distance, max/min-vx, max/min-vy, earliest-arrival, earliest-interaction, or earliest-detection (population only)"
            )
        if self.objective in ("earliest-interaction", "earliest-detection"):
            if self.target_object is None:
                raise ValueError(f"--objective {self.objective} requires --target-object")
            if self.target_point is not None:
                raise ValueError("--target-point requires objective=min-distance")
        elif self.target_object is not None or self.target_point is not None:
            if self.objective != "min-distance":
                raise ValueError(
                    "target-object/target-point require objective=min-distance"
                )
            if (self.target_object is None) == (self.target_point is None):
                raise ValueError(
                    "objective=min-distance requires exactly one of "
                    "target-object or target-point"
                )
        if self.target_frame is not None and self.target_frame < 0:
            raise ValueError("target frame must be non-negative")
        if self.window_size < 1:
            raise ValueError("window size must be at least 1")
        if self.passes < 1:
            raise ValueError("passes must be at least 1")
        if self.window_shape not in ("contiguous", "sparse", "mixed"):
            raise ValueError(
                "window-shape must be contiguous, sparse, or mixed"
            )
        if self.window_shape == "contiguous" and self.window_span is not None:
            raise ValueError(
                "window-span is only available with sparse or mixed windows"
            )
        if self.window_shape == "contiguous" and self.windows_per_pass is not None:
            raise ValueError(
                "windows-per-pass is only available with sparse or mixed windows"
            )
        if self.window_span is not None and self.window_span < 1:
            raise ValueError("window span must be at least 1")
        if self.windows_per_pass is not None and self.windows_per_pass < 1:
            raise ValueError("windows per pass must be at least 1")
        if self.local_inputs not in ("all", "direction"):
            raise ValueError("local-inputs must be all or direction")
        if self.physics_prune and self.local_inputs != "direction":
            raise ValueError(
                "physics-prune requires local-inputs=direction"
            )
        if self.jump_start_mutation < 0 or self.jump_length_mutation < 0:
            raise ValueError(
                "jump-start-mutation and jump-length-mutation must be non-negative"
            )
        jump_mutation_enabled = (
            self.jump_start_mutation > 0 or self.jump_length_mutation > 0
        )
        if jump_mutation_enabled and self.local_inputs != "direction":
            raise ValueError(
                "jump mutation requires local-inputs=direction"
            )
        if jump_mutation_enabled and self.window_order not in (
            "random",
            "mixed",
        ):
            raise ValueError(
                "jump mutation requires window-order random or mixed"
            )
        if self.immutable_jumps and not jump_mutation_enabled:
            raise ValueError(
                "immutable-jumps requires jump-start-mutation or "
                "jump-length-mutation"
            )
        if self.window_order not in ("forward", "reverse", "random", "mixed"):
            raise ValueError(
                "window-order must be forward, reverse, random, or mixed"
            )
        if self.restarts < 1:
            raise ValueError("restarts must be at least 1")
        if self.workers < 0:
            raise ValueError("workers must be zero (auto) or a positive integer")

    @classmethod
    def from_namespace(cls, args: argparse.Namespace) -> "LocalConfig":
        return cls(
            search=args.search,
            vx_window=args.vx_window,
            vy_window=args.vy_window,
            target_region=args.target_region,
            target_circle=args.target_circle,
            arrival_start=args.arrival_start,
            require_region=args.require_region,
            require_region_frames=args.require_region_frames,
            require_jump_region=args.require_jump_region,
            require_jump_frames=args.require_jump_frames,
            required_jumps=tuple(args.require_jumps),
            require_drone_detection=tuple(args.require_drone_detection),
            require_drone_detection_frames=args.require_drone_detection_frames,
            require_floorguard_detection=tuple(args.require_floorguard_detection),
            require_floorguard_detection_frames=args.require_floorguard_detection_frames,
            no_drone_detection=tuple(args.no_drone_detection),
            no_drone_detection_frames=args.no_drone_detection_frames,
            survive_after_goal=getattr(args, "survive_after_goal", 0),
            top_results=args.top_results,
            iterations=args.iterations,
            beam=args.beam,
            rounds=args.rounds,
            stagnation_rounds=args.stagnation_rounds,
            repair_steps=args.repair_steps,
            repair_lookback=args.repair_lookback,
            mutation_span=args.mutation_span,
            checkpoint_path=args.checkpoint,
            resume=args.resume,
            target_frame=args.target_frame,
            frame_range=args.frame_range,
            objective=args.objective,
            secondary_objective=args.secondary_objective,
            velocity_frames=args.velocity_frames,
            target_object=args.target_object,
            target_point=args.target_point,
            x_window=args.x_window,
            y_window=args.y_window,
            window_size=args.window,
            local_beam_width=args.local_beam_width,
            local_search_cache_entries=args.local_search_cache_entries,
            local_adaptive_windows=args.local_adaptive_windows,
            local_search_ticks=args.local_search_ticks,
            window_shape=args.window_shape,
            window_span=args.window_span,
            windows_per_pass=args.windows_per_pass,
            local_inputs=args.local_inputs,
            jump_start_mutation=args.jump_start_mutation,
            jump_length_mutation=args.jump_length_mutation,
            immutable_jumps=tuple(args.immutable_jumps),
            physics_prune=args.physics_prune,
            passes=args.passes,
            window_order=args.window_order,
            restarts=args.restarts,
            seed=args.seed,
            minimum_improvement=args.minimum_improvement,
            require_interaction=tuple(args.require_interaction),
            require_reference_interactions=args.require_reference_interactions,
            avoid_interaction=tuple(args.avoid_interaction),
            workers=args.workers,
            python_resimulate=getattr(args, "python_resimulate", False),
        )


@dataclass(frozen=True, slots=True)
class JumpPatternConfig:
    """Typed jump-pattern-subcommand configuration."""

    target_frame: int | None = None
    frame_range: str | None = None
    objective: str = "max-x"
    target_object: str | None = None
    target_point: tuple[float, float] | None = None
    x_window: AxisWindow | None = None
    y_window: AxisWindow | None = None
    jumps: tuple[int, int] = (2, 3)
    jump_length: tuple[int, int | None] = (1, None)
    minimum_gap: int = 1
    top_results: int = 10
    fixed_jump_frames: tuple[int, ...] = ()
    workers: int = 0
    python_resimulate: bool = False

    def __post_init__(self) -> None:
        if self.objective not in (
            "max-x",
            "min-x",
            "max-y",
            "min-y",
            "min-distance",
        ):
            raise ValueError(
                "jump-pattern objective must be one of: max-x, min-x, max-y, "
                "min-y, min-distance"
            )
        if self.target_object is not None or self.target_point is not None:
            if self.objective != "min-distance":
                raise ValueError(
                    "target-object/target-point require objective=min-distance"
                )
            if (self.target_object is None) == (self.target_point is None):
                raise ValueError(
                    "objective=min-distance requires exactly one of "
                    "target-object or target-point"
                )
        if self.target_frame is not None and self.target_frame < 0:
            raise ValueError("target frame must be non-negative")
        if (
            len(self.jumps) != 2
            or self.jumps[0] < 1
            or self.jumps[1] < self.jumps[0]
        ):
            raise ValueError("jumps must satisfy 1 <= minimum <= maximum")
        length_min, length_max = self.jump_length
        if length_min < 1:
            raise ValueError("minimum jump hold length must be at least 1")
        if length_max is not None and length_max < length_min:
            raise ValueError("maximum jump hold length cannot be below the minimum")
        if self.minimum_gap < 1:
            raise ValueError("minimum gap must be at least 1 released frame")
        if self.top_results < 1:
            raise ValueError("top-results must be at least 1")
        if self.workers < 0:
            raise ValueError("workers must be zero (auto) or a positive integer")

    @classmethod
    def from_namespace(cls, args: argparse.Namespace) -> "JumpPatternConfig":
        return cls(
            target_frame=args.target_frame,
            frame_range=args.frame_range,
            objective=args.objective,
            target_object=args.target_object,
            target_point=args.target_point,
            x_window=args.x_window,
            y_window=args.y_window,
            jumps=tuple(args.jumps),
            jump_length=tuple(args.jump_length),
            minimum_gap=args.minimum_gap,
            top_results=args.top_results,
            fixed_jump_frames=tuple(args.fixed_jump_frames),
            workers=args.workers,
            python_resimulate=getattr(args, "python_resimulate", False),
        )


@dataclass(frozen=True, slots=True)
class ModeConfigs:
    """Typed mode settings produced from one parsed CLI/TOML namespace."""

    common: CommonConfig
    local: LocalConfig | None = None
    jump_pattern: JumpPatternConfig | None = None


def build_mode_configs(args: argparse.Namespace) -> ModeConfigs:
    """Convert parsed CLI/TOML values into typed mode configuration objects."""
    if args.mode == "local":
        return ModeConfigs(
            common=CommonConfig.from_namespace(args),
            local=LocalConfig.from_namespace(args),
        )
    if args.mode == "jump-pattern":
        return ModeConfigs(
            common=CommonConfig.from_namespace(args),
            jump_pattern=JumpPatternConfig.from_namespace(args),
        )
    return ModeConfigs(common=CommonConfig.from_namespace(args))


def parse_auto_mutations(value: str) -> str | tuple[str, ...]:
    """Parse low/medium/high or comma-separated route-scale operator names."""
    from nv14_route_mutations import parse_operators
    try:
        return parse_operators(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def parse_seed(text: str) -> int | str:
    """Parse an explicit RNG seed or the auto-mode ``random`` sentinel."""
    if text == "random":
        return text
    try:
        return int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "seed must be an integer or 'random'"
        ) from exc


def parse_ltm_level_id(text: str) -> str:
    """Parse a built-in N level identifier used for LTM input."""
    try:
        validate_level_id(text)
    except LtmError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return text


def parse_nonnegative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "value must be a non-negative integer"
        ) from exc
    if value < 0:
        raise argparse.ArgumentTypeError("value must be a non-negative integer")
    return value


def parse_positive_finite_float(text: str) -> float:
    """A positive finite rate, suitable for iterations per editable frame."""
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("value must be a positive finite number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("value must be a positive finite number")
    return value


def resolve_auto_endpoint_iterations(
    *, full_run_iterations: int, endpoint_iterations: int | None,
    endpoint_iterations_per_frame: float | None,
    range_start: int, range_end: int,
) -> int:
    """Select the per-worker endpoint budget without changing full-run Auto.

    Explicit endpoint-iterations takes priority over the optional per-frame
    rate, and both fall back to the historical --iterations value.
    Ranges are inclusive, including any materialised neutral tail.
    """
    if not 0 <= range_start <= range_end:
        raise ValueError("invalid endpoint editable range for iteration budget")
    if endpoint_iterations is not None:
        if endpoint_iterations < 0:
            raise ValueError("endpoint-iterations must be non-negative")
        return endpoint_iterations
    if endpoint_iterations_per_frame is not None:
        if not math.isfinite(endpoint_iterations_per_frame) or endpoint_iterations_per_frame <= 0:
            raise ValueError("endpoint-iterations-per-frame must be a positive finite number")
        scaled = endpoint_iterations_per_frame * (range_end - range_start + 1)
        if not math.isfinite(scaled):
            raise ValueError("endpoint iteration budget is too large")
        return max(1, math.ceil(scaled))
    return full_run_iterations


def parse_positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "value must be a positive integer"
        ) from exc
    if value < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return value


def parse_retime_spec(text: str) -> tuple[str | int, int]:
    """Parse ``START:DELTA`` where START is a transition frame or ``whole``."""
    if ":" not in text:
        raise ValueError("retime must use START:DELTA, for example 120:-1 or whole:+2")
    start_text, delta_text = (part.strip() for part in text.split(":", 1))
    if not start_text or not delta_text:
        raise ValueError("retime must use START:DELTA, for example 120:-1 or whole:+2")
    if start_text.lower() == "whole":
        start: str | int = "whole"
    else:
        try:
            start = int(start_text)
        except ValueError as exc:
            raise ValueError("retime START must be a non-negative frame or 'whole'") from exc
        if start < 0:
            raise ValueError("retime START must be a non-negative frame or 'whole'")
    try:
        delta = int(delta_text)
    except ValueError as exc:
        raise ValueError("retime DELTA must be one of -3,-2,-1,+1,+2,+3") from exc
    if delta == 0 or abs(delta) > 3:
        raise ValueError("retime DELTA must be one of -3,-2,-1,+1,+2,+3")
    return start, delta

def _frame_range_texts(spec: str | Sequence[str]) -> tuple[str, ...]:
    """Return the non-empty comma/list-delimited intervals in one range spec."""
    values: Sequence[str] = (spec,) if isinstance(spec, str) else spec
    texts: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("range entries must be strings such as '90:105'")
        for text in value.split(","):
            text = text.strip()
            if not text:
                raise ValueError("range entries must not be empty")
            texts.append(text)
    if not texts:
        raise ValueError("at least one optimisation range is required")
    return tuple(texts)


def _parse_frame_range_text(text: str, *, target_frame: int) -> tuple[int, int]:
    """Parse one inclusive frame interval after list syntax is expanded."""
    if ":" not in text:
        value = int(text)
        if value < 0 or value > target_frame:
            raise ValueError(
                f"range frame must be between 0 and the target frame ({target_frame})"
            )
        return value, value
    start_text, end_text = text.split(":", 1)
    start = int(start_text) if start_text else 0
    end = int(end_text) if end_text else target_frame
    if start < 0 or end < start:
        raise ValueError("range must satisfy 0 <= start <= end")
    if end > target_frame:
        raise ValueError("the optimisation range cannot end after the target frame")
    return start, end


def parse_frame_ranges(
    spec: str | Sequence[str], *, target_frame: int
) -> tuple[tuple[int, int], ...]:
    """Parse, sort, and coalesce one or more inclusive frame intervals.

    TOML may supply a string array and the CLI may use a comma-delimited value.
    Overlapping or adjacent intervals are coalesced because they describe the
    same mutable frame set as their union.
    """
    parsed = sorted(
        _parse_frame_range_text(text, target_frame=target_frame)
        for text in _frame_range_texts(spec)
    )
    merged: list[tuple[int, int]] = []
    for start, end in parsed:
        if merged and start <= merged[-1][1] + 1:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def parse_frame_range(
    spec: str | Sequence[str], *, target_frame: int
) -> tuple[int, int]:
    """Parse the legacy single-interval form used by Auto and jump-pattern."""
    ranges = parse_frame_ranges(spec, target_frame=target_frame)
    if len(ranges) != 1:
        raise ValueError(
            "multiple optimisation ranges are only supported by local mode"
        )
    return ranges[0]


def parse_auto_frame_range(
    spec: str | None, *, target_frame: int
) -> tuple[int, int | None]:
    """Keep an omitted Auto endpoint relative to each verified search body."""
    if spec is None:
        return 0, None
    texts = _frame_range_texts(spec)
    if len(texts) != 1:
        raise ValueError(
            "multiple optimisation ranges are only supported by local mode"
        )
    start_text, separator, end_text = texts[0].partition(":")
    if separator and not end_text.strip():
        start = int(start_text) if start_text.strip() else 0
        if start < 0:
            raise ValueError("range must satisfy 0 <= start <= end")
        # Auto validates this start after trimming the replay and resolving its
        # highscore workspace. Freezing the end at the input length would make
        # a shorter parent or later round fail the verified-body bounds check.
        return start, None
    return parse_frame_range(texts[0], target_frame=target_frame)


def _paths_alias(first: Path, second: Path) -> bool:
    """Return whether two input/output paths resolve to the same file."""
    if first.resolve(strict=False) == second.resolve(strict=False):
        return True
    try:
        return first.exists() and second.exists() and os.path.samefile(first, second)
    except OSError:
        return False


def _validate_output_paths(
    input_path: Path,
    output_path: Path,
    replay_output_path: Path | None,
) -> None:
    labelled = [("input", input_path), ("output", output_path)]
    if replay_output_path is not None:
        labelled.append(("replay output", replay_output_path))
    for first_index, (first_label, first_path) in enumerate(labelled):
        for second_label, second_path in labelled[first_index + 1 :]:
            if _paths_alias(first_path, second_path):
                raise ValueError(
                    f"{first_label} and {second_label} must be different files: "
                    f"{first_path}"
                )


def _validate_levels_output_paths(
    levels_file_path: Path | None,
    output_path: Path,
    replay_output_path: Path | None,
) -> None:
    if levels_file_path is None:
        return
    for label, path in (
        ("output", output_path),
        ("replay output", replay_output_path),
    ):
        if path is not None and _paths_alias(levels_file_path, path):
            raise ValueError(
                f"levels file and {label} must be different files: {path}"
            )


def _validate_auto_checkpoint_path(
    checkpoint_path: Path,
    protected_paths: Sequence[tuple[str, Path | None]],
) -> None:
    """Keep campaign state separate from every input and ordinary output."""
    if checkpoint_path.exists() and checkpoint_path.is_dir():
        raise ValueError(
            f"Auto checkpoint must be a file, not a directory: {checkpoint_path}"
        )
    for label, path in protected_paths:
        if path is not None and _paths_alias(checkpoint_path, path):
            raise ValueError(
                f"Auto checkpoint and {label} must be different files: "
                f"{checkpoint_path}"
            )


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 beside the destination, then atomically replace it.

    Windows can briefly deny a replace while an antivirus scanner, indexer, or
    another reader has the existing destination open without delete sharing.
    Keep the completed temporary file and retry only those Windows sharing /
    access-denied failures; all other errors still fail immediately.
    """
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        retry_delays = (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.0)
        for retry_delay in (*retry_delays, None):
            try:
                os.replace(temporary_path, path)
                break
            except OSError as exc:
                retryable_windows_error = getattr(exc, "winerror", None) in {
                    5,   # ERROR_ACCESS_DENIED
                    32,  # ERROR_SHARING_VIOLATION
                    33,  # ERROR_LOCK_VIOLATION
                }
                if not retryable_windows_error or retry_delay is None:
                    raise
                time.sleep(retry_delay)
    except BaseException:
        try:
            temporary_path.unlink()
        except OSError:
            # Preserve the original write/replace exception. A scanner can
            # transiently hold the temporary file too; a stale dotfile is less
            # harmful than hiding the actual output failure.
            pass
        raise


def _load_source(
    input_path: Path,
    *,
    levels_file_path: Path | None,
    explicit_level_id: str | None,
    ltm_postroll: int | None,
    probe_ltm_neutral_tail: bool = False,
) -> _LoadedSource:
    """Load either the established combined text format or a libTAS movie."""
    if input_path.suffix.lower() != ".ltm":
        if (
            levels_file_path is not None
            or explicit_level_id is not None
            or ltm_postroll is not None
        ):
            raise LtmError(
                "--levels-file, --level-id and --ltm-postroll are only valid "
                "with an .ltm input"
            )
        try:
            text = input_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise LtmError(f"could not read input file {input_path}: {exc}") from exc
        try:
            combined = parse_combined_level_replay(text)
        except (TypeError, ValueError) as exc:
            raise LtmError(f"could not parse input file {input_path}: {exc}") from exc
        return _LoadedSource(combined=combined)

    movie = LtmMovie.load(input_path, postroll_frames=ltm_postroll)
    if explicit_level_id is not None:
        validate_level_id(explicit_level_id)
        level_id = explicit_level_id
    elif (
        inferred_level_id := infer_level_id_from_ltm_filename(input_path)
    ) is not None:
        level_id = inferred_level_id
    else:
        raise LtmError(
            f"cannot infer an N level id from LTM filename {input_path.name!r}; "
            "pass --level-id (for example --level-id 00-0)"
        )

    levels_path = discover_levels_file(
        input_path,
        levels_file_path,
        program_root=Path(__file__).resolve().parent,
    )
    level_record = find_level_record(levels_path, level_id)
    resolved_levels_path = levels_path

    replay_string = encode_complex_replay(movie.replay_frames)
    try:
        combined = parse_combined_level_replay(level_record + replay_string + "#")
    except (TypeError, ValueError) as exc:
        raise LtmError(
            f"could not combine LTM replay with level {level_id}: {exc}"
        ) from exc
    return _LoadedSource(
        combined=combined,
        ltm_movie=movie,
        level_id=level_id,
        level_record=level_record,
        levels_file_path=resolved_levels_path,
        promote_ltm_neutral_tail=(
            probe_ltm_neutral_tail
            and movie.inferred_neutral_tail_frames > 0
        ),
    )


def _probe_auto_ltm_completion_tail(
    level: Level,
    movie: LtmMovie,
) -> tuple[InputFrame, ...]:
    """Let Auto test the bounded N-neutral tail inferred from a raw LTM.

    When the tail reaches the exit, return the canonical body ending just
    before its neutral completion sentinel.  Cropping here keeps replay retime
    and range handling based on the real route rather than recorder padding.
    If the full probe still does not complete, retain it so Auto reports the
    usual source-route failure after simulating every available movie row.
    """
    probe_frames = movie.auto_completion_probe_frames()
    evaluation = evaluate_replay_with_sentinel(level, probe_frames)
    if not evaluation.valid or evaluation.finish_tick is None:
        return probe_frames
    canonical = probe_frames[: evaluation.finish_tick]
    try:
        verify_trimmed_replay(
            level,
            canonical,
            expected_finish_tick=evaluation.finish_tick,
            expected_gold_mask=evaluation.final_gold_mask,
            expected_gold_bonus_ticks=evaluation.gold_bonus_ticks,
        )
    except ValueError:
        return probe_frames
    return canonical


def _completed_route_references(
    level: Level, route_inputs: Sequence[Sequence[InputFrame]],
) -> tuple[AutoEvaluation, ...]:
    """Use the original completed input's controls, not a mutable best seed.

    An incomplete primary input has no completed-route contract, as before.
    An explicitly configured second input may establish another allowed route.
    """
    references = []
    for i, frames in enumerate(route_inputs):
        body = tuple(editable_frames(frames))
        checked = evaluate_replay_with_sentinel(level, body)
        if checked.valid and checked.finish_tick == len(body):
            references.append(checked)
        elif i == 0:
            return ()
    return tuple(references)


def _route_compatible(references: Sequence[AutoEvaluation], checked: AutoEvaluation) -> bool:
    return not references or any(_control_preserved(ref, checked) for ref in references)


def _route_completion_key(level: Level, frames, references=()):
    """Rank only canonical, route-compatible full-run records."""
    if frames is None:
        return None
    body = tuple(editable_frames(frames))
    try:
        checked = verify_trimmed_replay(level, body)
    except ValueError:
        return None
    if not checked.valid or not _route_compatible(references, checked):
        return None
    return auto_candidate_outcome_key(
        AutoCandidate((*body, InputFrame()), checked, "route-compatible completion"),
        AUTO_OBJECTIVE_SPEEDRUN)


def _backup_incompatible_route_files(*paths: Path | None) -> None:
    """Keep incompatible historical records outside the active checkpoint names."""
    for path in paths:
        if path is None or not path.is_file():
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        backup = path.with_name(f"{path.name}.incompatible-route.{digest}.bak")
        if not backup.exists():
            _atomic_write_binary(backup, data)
            print(f"[auto:user-splice:resume] preserved route-incompatible record at {backup}",
                  flush=True)


def _recover_saved_completion(level: Level, frames, movie: LtmMovie | None,
                              companion: Path | None, *,
                              route_references: Sequence[AutoEvaluation] = (),
                              on_incompatible: Callable[[], None] | None = None) -> tuple[InputFrame, ...] | None:
    """Recover a durable completion, not the LTM's inferred last held key.

    The companion is an independent output of the same campaign. Check its
    level (if embedded) and re-simulate it instead of trusting a stored score.
    Prefer the best verified body if an interrupted write left the pair unequal.
    """
    options = []
    if frames is not None:
        options.append(frames)
    if movie is not None:
        options.append(_probe_auto_ltm_completion_tail(level, movie))
    if companion is not None and companion.is_file():
        try:
            text = companion.read_text(encoding="utf-8").strip()
            try:
                packed = decode_complex_replay(text)
            except (TypeError, ValueError):
                combined = parse_combined_level_replay(text)
                if combined.level_string != level.source_level_string:
                    raise ValueError("companion belongs to a different level")
                packed = decode_complex_replay(combined.replay_string)
            options.append(packed.frames)
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"[auto:user-splice:resume] ignoring unusable saved companion {companion}: {exc}",
                  flush=True)
    best = None
    best_key = None
    for frames in options:
        body = tuple(editable_frames(frames))
        evaluated = evaluate_replay_with_sentinel(level, body)
        if not evaluated.valid or evaluated.finish_tick is None:
            continue
        body = body[:evaluated.finish_tick]
        try:
            checked = verify_trimmed_replay(level, body)
        except ValueError:
            continue
        if not _route_compatible(route_references, checked):
            if on_incompatible is not None:
                on_incompatible()
            continue
        key = auto_candidate_outcome_key(
            AutoCandidate((*body, InputFrame()), checked, "saved completion"),
            AUTO_OBJECTIVE_SPEEDRUN)
        if best_key is None or key < best_key:
            best, best_key = body, key
    return best


def _write_result(
    source: _LoadedSource,
    output_path: Path,
    replay_output_path: Path | None,
    replay_string: str,
) -> None:
    """Write one verified final/checkpoint result in the source format."""
    try:
        if source.ltm_movie is None:
            output_record = source.combined.replace_replay(replay_string)
            _atomic_write_text(output_path, output_record.dump() + "\n")
        else:
            assert source.level_id is not None
            assert source.level_record is not None
            frames = decode_complex_replay(replay_string).frames
            source.ltm_movie.write(
                output_path,
                frames,
                level_id=source.level_id,
                level_record=source.level_record,
                promote_inferred_neutral_tail=(
                    source.promote_ltm_neutral_tail
                ),
            )
    except (LtmError, OSError) as exc:
        raise SystemExit(f"could not write output {output_path}: {exc}") from exc
    if replay_output_path is not None:
        try:
            _atomic_write_text(replay_output_path, replay_string + "\n")
        except OSError as exc:
            raise SystemExit(
                f"could not write replay output {replay_output_path}: {exc}"
            ) from exc


class _PostGoalPreservationError(ValueError):
    """A replay became ineligible when its original suffix was restored."""


def _preserve_endpoint_post_goal_inputs(
    original: Sequence[InputFrame],
    candidate: Sequence[InputFrame],
    goal: EndpointGoal,
    arrival_frame: int,
) -> tuple[InputFrame, ...]:
    """Keep the invocation's inputs after the ticks needed to score a goal.

    An earliest arrival can precede the configured endpoint deadline. Search
    mutations after that arrival have no reason to replace the continuation
    in a standalone checkpoint. Survival must retain the candidate's witness
    ticks; a velocity-window maximum needs its entire observation interval.
    The caller must *reverify* the reconstructed replay: late interaction
    constraints can still depend on the restored suffix.
    """
    if len(candidate) != len(original):
        raise ValueError("endpoint candidate changed the input replay length")
    through = arrival_frame + goal.survive_after_goal
    if goal.velocity_frames is not None:
        through = max(through, goal.velocity_frames[1])
    first_original = through + 1
    return tuple(candidate[:first_original]) + tuple(original[first_original:])


def _clean_verified_endpoint_output(
    level: Level, frames: Sequence[InputFrame], goal: EndpointGoal, evaluation,
    *, editable_ranges: Sequence[tuple[int, int]], python_resimulate: bool = False,
):
    """Clean an exported endpoint without changing its score or continuation."""
    original = tuple(editable_frames(frames))
    # Endpoint checkpoints are not terminal movies. In particular, keep the
    # user's input after an early arrival and all immutable range boundaries.
    ranges = tuple((start, min(end, evaluation.frame))
                   for start, end in editable_ranges if start <= evaluation.frame)
    cleaned = clean_ineffective_air_jumps(
        level, original, editable_ranges=ranges, terminal_goal_frame=evaluation.frame)
    if cleaned != original:
        try:
            checked = verify_endpoint(
                level, cleaned, goal, expected=evaluation,
                python_resimulate=python_resimulate,
                allow_terminal_shift_history_change=True,
            )
        except ValueError:
            pass  # The exact goal state may itself require the held-key bit.
        else:
            return cleaned, checked
    return original, evaluation


def _verify_packed_replay_for_output(
    level: Level,
    frames: Sequence[InputFrame],
    *,
    target_frame: int,
    objective: Callable[[SimulationState], float],
    expected_evaluation: Evaluation,
    x_window: AxisWindow | None,
    y_window: AxisWindow | None,
    vx_window: AxisWindow | None = None,
    vy_window: AxisWindow | None = None,
    required_interactions: Sequence[InteractionRequirement] = (),
    avoided_interactions: Sequence[InteractionAvoidance] = (),
    expected_missing_jump_frames: frozenset[int] = frozenset(),
    require_successful_jump_presses: bool = False,
    python_resimulate: bool = False,
) -> tuple[str, list[InputFrame], Evaluation]:
    """Canonicalise and verify a fixed-frame result before writing it.

    Local workers can evaluate from cached prefix states, while the file on disk
    contains a canonical packed replay. The normal path verifies it from frame
    zero in the independent native engine and matches the native winner's full
    exported player snapshot. ``python_resimulate`` selects the slower Python
    reference-emulator parity path for debugging.
    """
    if not expected_evaluation.feasible:
        raise ValueError("the in-memory result is infeasible")
    if expected_evaluation.missing_interactions:
        missing_text = format_interaction_requirements(
            tuple(expected_evaluation.missing_interactions)
        )
        raise ValueError(
            f"the in-memory result is missing required interaction(s): {missing_text}"
        )
    if expected_evaluation.violated_interactions:
        violated_text = format_interaction_avoidances(
            tuple(expected_evaluation.violated_interactions)
        )
        raise ValueError(
            "the in-memory result triggered forbidden interaction(s): "
            f"{violated_text}"
        )
    if expected_missing_jump_frames:
        missing_text = ", ".join(map(str, sorted(expected_missing_jump_frames)))
        raise ValueError(
            "the in-memory direction-only result missed required jump "
            f"press(es) at frame(s) {missing_text}"
        )

    replay_string = encode_complex_replay(frames)
    packed_frames = editable_frames(
        decode_complex_replay(replay_string).frames
    )
    source_bits = tuple(
        (frame.left, frame.right, frame.jump) for frame in frames
    )
    packed_bits = tuple(
        (frame.left, frame.right, frame.jump) for frame in packed_frames
    )
    if source_bits != packed_bits:
        raise ValueError("the packed replay changed its held-input stream")

    if python_resimulate:
        packed_evaluation = evaluate(
            level,
            packed_frames,
            target_frame,
            objective,
            x_window=x_window,
            y_window=y_window,
            vx_window=vx_window,
            vy_window=vy_window,
            required_interactions=required_interactions,
            avoided_interactions=avoided_interactions,
        )
    else:
        packed_evaluation = evaluate_fixed_replay_native(
            level,
            packed_frames,
            target_frame,
            objective,
            x_window=x_window,
            y_window=y_window,
            vx_window=vx_window,
            vy_window=vy_window,
        )
    if not packed_evaluation.feasible:
        raise ValueError("the packed replay failed clean frame-zero verification")
    if python_resimulate and packed_evaluation.missing_interactions:
        missing_text = format_interaction_requirements(
            tuple(packed_evaluation.missing_interactions)
        )
        raise ValueError(
            f"the packed replay lost required interaction(s): {missing_text}"
        )
    if python_resimulate and packed_evaluation.violated_interactions:
        violated_text = format_interaction_avoidances(
            tuple(packed_evaluation.violated_interactions)
        )
        raise ValueError(
            "the packed replay triggered forbidden interaction(s): "
            f"{violated_text}"
        )
    if python_resimulate and require_successful_jump_presses:
        packed_required_jumps = jump_press_frames(packed_frames, target_frame)
        packed_missing_jumps = packed_required_jumps - successful_jump_frames(
            level, packed_frames, target_frame
        )
        if packed_missing_jumps:
            missing_text = ", ".join(map(str, sorted(packed_missing_jumps)))
            raise ValueError(
                "the packed direction-only replay missed required jump "
                f"press(es) at frame(s) {missing_text}"
            )
    if python_resimulate:
        if (
            packed_evaluation.state.state_key()
            != expected_evaluation.state.state_key()
        ):
            raise ValueError(
                "the packed replay state did not match the Python-resimulated "
                "in-memory result"
            )
    elif player_snapshot_key(
        packed_evaluation.state.player
    ) != player_snapshot_key(expected_evaluation.state.player):
        raise ValueError(
            "the packed replay player did not match the in-memory native result"
        )
    if packed_evaluation.score != expected_evaluation.score:
        raise ValueError(
            "the packed replay score did not match the in-memory native result"
        )
    return replay_string, packed_frames, packed_evaluation


def _interrupt_message(arguments: Sequence[str] | None = None) -> str:
    """Return a mode-accurate top-level Ctrl+C shutdown message."""
    argv = sys.argv[1:] if arguments is None else arguments
    mode = next(
        (argument for argument in argv if argument in {"auto", "local", "jump-pattern", "dump-player", "encode-video"}),
        None,
    )
    prefix = f"[{mode}:interrupt]" if mode is not None else "[interrupt]"
    return f"\n{prefix} Ctrl+C received; shutting down cleanly"


def parse_axis_window(text: str) -> AxisWindow:
    """Parse an inclusive ``MIN:MAX`` coordinate interval.

    Either endpoint may be omitted, allowing forms such as ``:350`` or
    ``500:``. A single value is treated as an exact window for convenience.
    """
    if ":" not in text:
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("an exact coordinate window must be finite")
        return AxisWindow(value, value)

    minimum_text, maximum_text = text.split(":", 1)
    if not minimum_text and not maximum_text:
        raise ValueError("a coordinate window must include at least one endpoint")
    minimum = float(minimum_text) if minimum_text else float("-inf")
    maximum = float(maximum_text) if maximum_text else float("inf")
    if math.isnan(minimum) or math.isnan(maximum):
        raise ValueError("coordinate-window endpoints cannot be NaN")
    if minimum > maximum:
        raise ValueError("coordinate window must satisfy MIN <= MAX")
    return AxisWindow(minimum, maximum)


def parse_target_region(text: str) -> tuple[float, float, float, float]:
    """Parse a finite inclusive rectangle as XMIN:XMAX,YMIN:YMAX."""
    axes = text.split(",")
    if len(axes) != 2 or any(":" not in axis for axis in axes):
        raise ValueError("target-region must be XMIN:XMAX,YMIN:YMAX")
    x_axis, y_axis = (parse_axis_window(axis) for axis in axes)
    values = (x_axis.minimum, x_axis.maximum, y_axis.minimum, y_axis.maximum)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("target-region must have four finite bounds")
    return values


def parse_target_circle(text: str) -> tuple[float, float, float]:
    """Parse an inclusive arrival circle X,Y[,R], with default radius 10."""
    parts = text.split(",")
    if len(parts) not in (2, 3) or not all(part.strip() for part in parts):
        raise ValueError("target-circle must be X,Y or X,Y,RADIUS")
    try:
        circle = tuple(float(part) for part in parts)
    except ValueError as exc:
        raise ValueError("target-circle must contain numeric coordinates and radius") from exc
    if not all(math.isfinite(value) for value in circle):
        raise ValueError("target-circle values must be finite")
    x, y = circle[:2]
    radius = circle[2] if len(circle) == 3 else 10.0
    if radius <= 0:
        raise ValueError("target-circle radius must be positive")
    return (x, y, radius)


def parse_required_jump_frames(text: str) -> tuple[int, int]:
    """A bounded, inclusive zero-based input interval; separate from editable ranges."""
    parts = text.split(":")
    if len(parts) != 2 or not all(part.strip() for part in parts):
        raise ValueError("require-jump-frames must be START:END with both bounds")
    start, end = map(int, parts)
    if not 0 <= start <= end:
        raise ValueError("require-jump-frames must be ordered non-negative integer bounds")
    return start, end


def parse_drone_detection_frames(text: str) -> tuple[int, int]:
    """Inclusive zero-based interval in which acquisition must begin."""
    try:
        return parse_required_jump_frames(text)
    except (ValueError, TypeError) as exc:
        raise ValueError("require-drone-detection-frames must be START:END "
                         "with ordered non-negative bounds") from exc


def parse_floorguard_detection_frames(text: str) -> tuple[int, int]:
    """Inclusive zero-based floorguard activation window."""
    try:
        return parse_required_jump_frames(text)
    except (ValueError, TypeError) as exc:
        raise ValueError("require-floorguard-detection-frames must be START:END "
                         "with ordered non-negative bounds") from exc


def parse_required_jump_spec(value: object) -> RequiredJump:
    """Parse CLI REGION@FRAMES or a TOML {region=...,frames=...} table."""
    if isinstance(value, Mapping):
        if set(value) != {"region", "frames"}:
            raise ValueError("each require-jumps entry needs exactly region and frames")
        region, interval = value["region"], value["frames"]
        if isinstance(region, (list, tuple)):
            if len(region) != 4:
                raise ValueError("require-jumps region needs four bounds")
            region = f"{region[0]}:{region[1]},{region[2]}:{region[3]}"
        if isinstance(interval, (list, tuple)):
            if len(interval) != 2 or any(type(v) is not int for v in interval):
                raise ValueError("require-jumps frames need two integers")
            interval = f"{interval[0]}:{interval[1]}"
        if not isinstance(region, str) or not isinstance(interval, str):
            raise ValueError("require-jumps region and frames must be strings or arrays")
    elif isinstance(value, str) and "@" in value:
        region, interval = value.split("@", 1)
    else:
        raise ValueError("require-jumps must be REGION@START:END or {region, frames}")
    return RequiredJump(parse_target_region(region), parse_required_jump_frames(interval))


def parse_jump_count_range(text: str) -> tuple[int, int]:
    """Parse ``N`` or inclusive ``MIN:MAX`` successful-jump counts."""
    if ":" not in text:
        value = int(text)
        minimum = maximum = value
    else:
        minimum_text, maximum_text = text.split(":", 1)
        if not minimum_text or not maximum_text:
            raise ValueError("jump count range must include both endpoints")
        minimum = int(minimum_text)
        maximum = int(maximum_text)
    if minimum < 1 or maximum < minimum:
        raise ValueError("jump count range must satisfy 1 <= MIN <= MAX")
    return minimum, maximum


def parse_jump_length_range(text: str) -> tuple[int, int | None]:
    """Parse ``N`` or ``MIN:MAX`` hold lengths; an omitted MAX is unbounded."""
    if ":" not in text:
        value = int(text)
        minimum = maximum = value
    else:
        minimum_text, maximum_text = text.split(":", 1)
        if not minimum_text:
            raise ValueError("jump length range must include a minimum")
        minimum = int(minimum_text)
        maximum = int(maximum_text) if maximum_text else None
    if minimum < 1:
        raise ValueError("jump hold length must be at least 1 frame")
    if maximum is not None and maximum < minimum:
        raise ValueError("jump length range must satisfy MIN <= MAX")
    return minimum, maximum


def parse_worker_count(text: str) -> int:
    """Parse a positive process count or ``auto`` as zero."""
    if text.lower() == "auto":
        return 0
    try:
        workers = int(text)
    except ValueError as exc:
        raise ValueError("workers must be a positive integer or 'auto'") from exc
    if workers < 1:
        raise ValueError("workers must be a positive integer or 'auto'")
    return workers


def parse_frame_list(text: str) -> tuple[int, ...]:
    """Parse a comma-separated list of non-negative replay frame numbers."""
    parts = text.split(",")
    if not parts or any(not part.strip() for part in parts):
        raise ValueError("frame list must be comma-separated integers")
    frames = tuple(int(part.strip()) for part in parts)
    if any(frame < 0 for frame in frames):
        raise ValueError("frame numbers must be non-negative")
    if len(set(frames)) != len(frames):
        raise ValueError("frame list must not contain duplicates")
    return frames


def parse_immutable_jumps(text: str) -> tuple[ImmutableJumpSpec, ...]:
    """Parse ``FRAME[:start|length|both],...`` immutable jump specs."""
    parts = text.split(",")
    if not parts or any(not part.strip() for part in parts):
        raise ValueError(
            "immutable jumps must be comma-separated FRAME[:start|length|both] specs"
        )

    specs: list[ImmutableJumpSpec] = []
    seen_frames: set[int] = set()
    for raw_part in parts:
        part = raw_part.strip()
        fields = [field.strip() for field in part.split(":")]
        if len(fields) > 2 or not fields[0]:
            raise ValueError(
                "immutable jump specs must use FRAME[:start|length|both]"
            )
        try:
            frame = int(fields[0])
        except ValueError as exc:
            raise ValueError(
                "immutable jump frames must be non-negative integers"
            ) from exc
        if frame < 0:
            raise ValueError("immutable jump frames must be non-negative integers")
        if frame in seen_frames:
            raise ValueError("immutable jump frames must not contain duplicates")
        seen_frames.add(frame)

        mode = fields[1].lower() if len(fields) == 2 else "both"
        if mode == "start":
            specs.append(ImmutableJumpSpec(frame, True, False))
        elif mode == "length":
            specs.append(ImmutableJumpSpec(frame, False, True))
        elif mode == "both":
            specs.append(ImmutableJumpSpec(frame, True, True))
        else:
            raise ValueError(
                "immutable jump property must be start, length, or both"
            )
    return tuple(specs)


_CONFIG_TABLE_NAMES = frozenset(
    {"common", "goal", "auto", "local", "multi-splicer", "multi_splicer",
     "jump-pattern", "jump_pattern", "dump-player", "dump_player", "encode-video", "encode_video"}
)
_CONFIG_APPEND_DESTS = frozenset(
    {"retime", "auto_parents", "require_interaction", "avoid_interaction",
     "auto_require_interaction", "auto_avoid_interaction",
     "require_jumps", "auto_require_jumps",
     "require_drone_detection", "auto_require_drone_detection",
     "require_floorguard_detection", "auto_require_floorguard_detection",
     "no_drone_detection", "auto_no_drone_detection",
     "secondary_replays", "secondary_colors", "secondary_labels"}
)
_CONFIG_RESERVED_DESTS = frozenset({"config", "goal_config", "splice_config", "input", "mode"})


def _find_option_paths(argv: Sequence[str], option: str) -> tuple[Path, ...]:
    """Collect repeated CLI file options in their original left-to-right order."""
    paths: list[Path] = []
    index = 0
    while index < len(argv):
        token = str(argv[index])
        if token == option:
            if index + 1 >= len(argv) or str(argv[index + 1]).startswith("--"):
                raise SystemExit(f"argument {option}: expected one argument")
            paths.append(Path(str(argv[index + 1])))
            index += 2
            continue
        if token.startswith(option + "="):
            value = token.partition("=")[2]
            if not value:
                raise SystemExit(f"argument {option}: expected one argument")
            paths.append(Path(value))
        index += 1
    return tuple(paths)


def _find_config_path(argv: Sequence[str]) -> Path | None:
    """Preserve the historical effective config path (last configured file)."""
    paths = _find_option_paths(argv, "--config")
    return paths[-1] if paths else None


def _config_mode_section(
    data: Mapping[str, object], mode: str
) -> Mapping[str, object]:
    """Return the selected mode table, accepting underscore spelling aliases."""
    section_name = mode.replace("-", "_")
    section = data.get(mode)
    alias_section = data.get(section_name)
    if section is not None and not isinstance(section, Mapping):
        raise ValueError(f"TOML [{mode}] section must be a table")
    if alias_section is not None and not isinstance(alias_section, Mapping):
        raise ValueError(f"TOML [{section_name}] section must be a table")
    if section is not None and alias_section is not None and section is not alias_section:
        raise ValueError(
            f"TOML configuration must not define both [{mode}] and "
            f"[{section_name}] sections"
        )
    selected = section if section is not None else alias_section
    return selected if isinstance(selected, Mapping) else {}


def _normalise_config_key(key: str) -> str:
    """Normalise a TOML key or CLI option spelling to an argparse spelling."""
    return key.strip().lstrip("-").replace("-", "_")


def _add_config_alias(
    aliases: dict[str, str],
    key: str,
    destination: str,
    *,
    overwrite: bool = False,
) -> None:
    key = _normalise_config_key(key)
    if not key:
        return
    if overwrite or key not in aliases:
        aliases[key] = destination


def _config_destination_maps(
    command_parser: argparse.ArgumentParser, mode: str
) -> tuple[dict[str, str], dict[str, str]]:
    """Build general and mode-section aliases from the argparse actions."""
    general: dict[str, str] = {}
    mode_specific: dict[str, str] = {}
    mode_prefix = f"{mode.replace('-', '_')}_"

    for action in command_parser._actions:
        destination = action.dest
        if destination in _CONFIG_RESERVED_DESTS or destination == "help":
            continue
        _add_config_alias(general, destination, destination)
        for option in action.option_strings:
            _add_config_alias(general, option, destination)

        if destination.startswith(mode_prefix):
            _add_config_alias(
                mode_specific,
                destination[len(mode_prefix) :],
                destination,
                overwrite=True,
            )
        for option in action.option_strings:
            option_key = _normalise_config_key(option)
            if option_key.startswith(mode_prefix):
                _add_config_alias(
                    mode_specific,
                    option_key[len(mode_prefix) :],
                    destination,
                    overwrite=True,
                )

    # Splice TOMLs use `runs` for global Auto rounds. Allow `rounds` in
    # [auto] to mean Local population rounds PER randomly selected anchor.
    # This alias is deliberately mode-section-only.
    if mode == "auto":
        _add_config_alias(mode_specific, "rounds", "auto_splice_rounds", overwrite=True)
        # Whole-run Auto calls these "runs", whereas Local and named splices
        # call them "rounds". Accept the familiar TOML spelling in [auto]
        # without changing [multi-splicer]'s per-stage stagnation setting.
        _add_config_alias(mode_specific, "stagnation_rounds", "auto_stagnation_runs",
                          overwrite=True)

    return general, mode_specific


def _format_config_value_for_type(
    action_type: Callable[[object], object] | None, value: object
) -> object:
    """Translate convenient TOML arrays into the CLI parser's string forms."""
    if not isinstance(value, (list, tuple)):
        return value

    if action_type is parse_auto_mutations:
        from nv14_route_mutations import parse_operators
        return ",".join(parse_operators(value))
    if action_type is parse_target_circle:
        if len(value) not in (2, 3):
            raise ValueError("target-circle arrays need X, Y and optional RADIUS")
        return ",".join(str(item) for item in value)
    if action_type is parse_target_region:
        if len(value) != 4:
            raise ValueError("target-region arrays must contain XMIN, XMAX, YMIN, YMAX")
        return f"{value[0]}:{value[1]},{value[2]}:{value[3]}"
    if action_type in (parse_required_jump_frames, parse_drone_detection_frames,
                       parse_floorguard_detection_frames):
        if len(value) != 2 or any(type(v) is not int for v in value):
            raise ValueError("require-jump-frames arrays must contain two integer bounds")
        return f"{value[0]}:{value[1]}"
    if action_type is parse_target_point:
        if len(value) != 2:
            raise ValueError("target-point arrays must contain exactly two values")
        return ",".join(str(item) for item in value)
    if action_type is parse_axis_window:
        if len(value) == 1:
            return str(value[0])
        if len(value) == 2:
            return ":".join("" if item is None else str(item) for item in value)
        raise ValueError("axis-window arrays must contain one or two values")
    if action_type in (parse_jump_count_range, parse_jump_length_range):
        if len(value) == 1:
            return str(value[0])
        if len(value) == 2:
            return ":".join("" if item is None else str(item) for item in value)
        raise ValueError("jump range arrays must contain one or two values")
    if action_type in (parse_frame_list, parse_immutable_jumps):
        return ",".join(str(item) for item in value)
    raise ValueError("this TOML option does not accept an array")


def _coerce_config_value(
    action: argparse.Action, value: object, *, key: str, mode: str
) -> object:
    """Validate and convert one TOML value as if it came from the CLI."""
    if action.dest in _CONFIG_RESERVED_DESTS:
        if action.dest == "input":
            raise ValueError(
                "the input file remains positional and cannot be set in TOML"
            )
        raise ValueError(f"TOML key {key!r} is reserved for the command line")

    if action.dest == "frame_range" and isinstance(value, (list, tuple)):
        if mode != "local":
            raise ValueError(
                "multiple optimisation ranges are only supported by [local]"
            )
        if not value:
            raise ValueError(f"TOML key {key!r} must contain at least one range")
        ranges = tuple(value)
        if not all(isinstance(item, str) and item.strip() for item in ranges):
            raise ValueError(
                f"TOML key {key!r} range arrays must contain non-empty strings"
            )
        return ranges

    if isinstance(action, argparse.BooleanOptionalAction):
        if not isinstance(value, bool):
            raise ValueError(f"TOML key {key!r} must be a boolean")
        negative_options = {
            _normalise_config_key(option)
            for option in action.option_strings if option.startswith("--no-")
        }
        return not value if _normalise_config_key(key) in negative_options else value

    if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        if not isinstance(value, bool):
            raise ValueError(f"TOML key {key!r} must be a boolean")
        if isinstance(action, argparse._StoreFalseAction):
            key_name = _normalise_config_key(key)
            option_names = {
                _normalise_config_key(option)
                for option in action.option_strings
            }
            mode_prefix = f"{mode.replace('-', '_')}_"
            option_names.update(
                option_name[len(mode_prefix) :]
                for option_name in tuple(option_names)
                if option_name.startswith(mode_prefix)
            )
            if key_name in option_names:
                return not value
        return value

    if action.dest == "auto_splice_round_speeds" and isinstance(value, (list, tuple)):
        if not value or not all(isinstance(item, str) for item in value):
            raise ValueError(f"TOML key {key!r} must contain speed names")
        return parse_splice_round_speeds(",".join(value))
    if action.dest in ("auto_splice_files", "auto_splice_alt_route") and isinstance(value, (list, tuple)):
        if not value or not all(isinstance(item, str) and item.strip() for item in value):
            raise ValueError(f"TOML key {key!r} must be a nonempty array of splice file names")
        try:
            return parse_splice_files(",".join(value))
        except argparse.ArgumentTypeError as exc:
            raise ValueError(str(exc)) from exc
    if action.dest == "auto_splice_interactions" and isinstance(value, (list, tuple)):
        if not value or not all(isinstance(item, str) for item in value):
            raise ValueError(f"TOML key {key!r} must be a nonempty string array")
        try:
            return parse_splice_interactions(",".join(value))
        except argparse.ArgumentTypeError as exc:
            raise ValueError(str(exc)) from exc
    if action.dest in ("require_drone_detection", "auto_require_drone_detection"):
        values = value if isinstance(value, (list, tuple)) else [value]
        result = []
        for item in values:
            if isinstance(item, Mapping):
                if set(item) not in ({"drone", "frames"}, {"drones", "frames"}):
                    raise ValueError("each require-drone-detection table needs drone (or drones) and frames")
                selectors = item.get("drone", item.get("drones"))
                if isinstance(selectors, str):
                    selectors = [selectors]
                if (not isinstance(selectors, (list, tuple)) or not selectors
                        or any(not isinstance(v, str) or not v.strip() or "@" in v for v in selectors)):
                    raise ValueError("drone selectors must be nonempty strings")
                interval = _format_config_value_for_type(parse_drone_detection_frames, item["frames"])
                if not isinstance(interval, str):
                    raise ValueError("drone frames must be START:END or two integers")
                start, end = parse_drone_detection_frames(interval)
                result.extend(f"{selector}@{start}:{end}" for selector in selectors)
            else:
                result.append(_coerce_config_scalar(action, item, key=key))
        return result
    if action.dest in ("require_jumps", "auto_require_jumps"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"TOML key {key!r} must be an array of jump requirement tables")
        return [parse_required_jump_spec(item) for item in value]
    if action.dest in _CONFIG_APPEND_DESTS:
        values = value if isinstance(value, (list, tuple)) else [value]
        return [
            _coerce_config_scalar(action, item, key=key)
            for item in values
        ]
    return _coerce_config_scalar(action, value, key=key)


def _coerce_config_scalar(
    action: argparse.Action, value: object, *, key: str
) -> object:
    action_type = action.type
    value = _format_config_value_for_type(action_type, value)

    if action_type is None:
        if not isinstance(value, str):
            raise ValueError(f"TOML key {key!r} must be a string")
        converted = value
    elif action_type is Path:
        if not isinstance(value, str):
            raise ValueError(f"TOML key {key!r} must be a string path")
        converted = Path(value)
    elif action_type is str:
        if not isinstance(value, str):
            raise ValueError(f"TOML key {key!r} must be a string")
        converted = value
    else:
        try:
            converted = action_type(str(value))
        except (TypeError, ValueError, argparse.ArgumentTypeError) as exc:
            raise ValueError(
                f"invalid value for TOML key {key!r}: {value!r} ({exc})"
            ) from exc

    if action.choices is not None and converted not in action.choices:
        choices = ", ".join(map(str, action.choices))
        raise ValueError(
            f"invalid value for TOML key {key!r}: {converted!r}; "
            f"choose from {choices}"
        )
    return converted


def _load_config_defaults(
    config_path: Path,
    command_parser: argparse.ArgumentParser,
    mode: str,
) -> tuple[dict[str, object], dict[str, object]]:
    """Return regular and named-splicer defaults separately.

    Keep [multi-splicer] values dormant until a named splice file list is
    supplied. A reusable base config must not change ordinary Auto runs.
    """
    try:
        with config_path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError as exc:
        raise ValueError(f"TOML configuration file not found: {config_path}") from exc
    except OSError as exc:
        raise ValueError(
            f"could not read TOML configuration file {config_path}: {exc}"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"invalid TOML configuration file {config_path}: {exc}"
        ) from exc

    if not isinstance(data, Mapping):
        raise ValueError(f"TOML configuration root must be a table: {config_path}")

    for section_name, section in data.items():
        if isinstance(section, Mapping) and section_name not in _CONFIG_TABLE_NAMES:
            raise ValueError(
                f"unknown TOML section [{section_name}] in {config_path}; "
                "use [common], [goal], [auto], [multi-splicer], [local], "
                "[jump-pattern], [dump-player], or [encode-video]"
            )
        if section_name in _CONFIG_TABLE_NAMES and not isinstance(section, Mapping):
            raise ValueError(
                f"TOML [{section_name}] section must be a table"
            )

    common = data.get("common", {})
    if not isinstance(common, Mapping):
        raise ValueError(f"TOML [common] section must be a table: {config_path}")
    mode_values = _config_mode_section(data, mode)
    # This optional table is confined to Auto. It overlays [auto] values in
    # the same file, but does not change any other optimisation mode.
    multi_values = _config_mode_section(data, "multi-splicer") if mode == "auto" else {}

    raw_values: list[tuple[str, object, bool]] = [
        (str(key), value, False)
        for key, value in data.items()
        if key not in _CONFIG_TABLE_NAMES
    ]
    raw_values.extend(
        (str(key), value, False) for key, value in common.items()
    )
    goal_values = data.get("goal", {})
    if not isinstance(goal_values, Mapping):
        raise ValueError(f"TOML [goal] must be a table: {config_path}")
    # Shared endpoint objective definitions may be consumed by either mode.
    # [auto] and [local] can override any shared goal setting independently.
    if mode in ("auto", "local"):
        raw_values.extend((str(key), value, True) for key, value in goal_values.items())
    raw_values.extend(
        (str(key), value, True) for key, value in mode_values.items()
    )

    general_aliases, mode_aliases = _config_destination_maps(command_parser, mode)
    actions_by_destination = {
        action.dest: action
        for action in command_parser._actions
        if action.dest != "help"
    }
    # Unprefixed names in [multi-splicer] refer to the *named splicer*,
    # not to unrelated Auto settings (in particular iterations/rounds).
    splice_aliases = dict(mode_aliases)
    splice_aliases.update({
        "files": "auto_splice_files",
        "alt_route": "auto_splice_alt_route",
        "skip_alt_route": "auto_splice_skip_alt_route",
        "branch": "auto_splice_alt_branch",
        "alt_branch": "auto_splice_alt_branch",
        "directory": "auto_splice_directory",
        "start": "auto_splice_start",
        "start_first_round_only": "auto_splice_start_first_round_only",
        "stop": "auto_splice_stop",
        "search": "auto_splice_search",
        "iterations": "auto_splice_iterations",
        "rounds": "auto_splice_rounds",
        "stagnation_rounds": "auto_splice_stagnation_rounds",
        "auto_stagnation_rounds": "auto_splice_auto_stagnation_rounds",
        "local_stagnation_rounds": "auto_splice_local_stagnation_rounds",
        "hybrid_local_rounds": "auto_splice_hybrid_local_rounds",
        "hybrid_auto_iterations": "auto_splice_hybrid_auto_iterations",
        "hybrid_cycles": "auto_splice_hybrid_cycles",
        "hybrid_stagnation_cycles": "auto_splice_hybrid_stagnation_cycles",
        "speed": "auto_splice_speed",
        "round_speeds": "auto_splice_round_speeds",
        "frontier": "auto_splice_frontier",
        "save_frontier": "auto_splice_save_frontier",
        "lookback": "auto_splice_stage_lookback",
        "adaptive_range_lookback": "auto_splice_adaptive_range_lookback",
        "section_warning_frames": "auto_splice_section_warning_frames",
        "use_current_run": "auto_splice_use_current_run",
        "live_save_best": "auto_splice_live_save_best",
            "merge_only": "auto_splice_merge_only",
            "merge_bests": "auto_splice_merge_bests",
        "skip_startup_merge": "auto_splice_skip_startup_merge",
        "no_inter_round_auto": "auto_splice_no_inter_round_auto",
        "no_final_auto": "auto_splice_no_inter_round_auto",
        "global_auto_stagnation_rounds": "auto_splice_global_auto_stagnation_rounds",
        "inter_round_auto_stagnation_rounds": "auto_splice_global_auto_stagnation_rounds",
        "merge_verbose": "auto_splice_merge_verbose",
        "merge_repair_only": "auto_splice_merge_repair_only",
        "merge_repair_at_end": "auto_splice_merge_repair_at_end",
        "merge_repair_pairs": "auto_splice_merge_repair_pairs",
        "merge_repair_window": "auto_splice_merge_repair_window",
        "merge_repair_targets": "auto_splice_merge_repair_targets",
        "merge_repair_seams": "auto_splice_merge_repair_seams",
        "merge_repair_sweep_iterations": "auto_splice_merge_repair_sweep_iterations",
        "merge_repair_from": "auto_splice_merge_repair_from",
        "merge_repair_to": "auto_splice_merge_repair_to",
        "merge_repair_at_frame": "auto_splice_merge_repair_at_frame",
        "merge_retime_gains": "auto_splice_merge_retime_gains",
        "repair_iterations": "auto_splice_repair_iterations",
        "mutations": "auto_mutations",  # endpoint Auto, not Local mutation selection
    })
    # The dedicated table is last within its file: a splice override wins over
    # a general [auto] value, but any explicit CLI flag still wins later.
    raw_values.extend((str(key), value, "splice") for key, value in multi_values.items())
    defaults: dict[str, object] = {}
    multi_defaults: dict[str, object] = {}
    for key, value, allow_mode_aliases in raw_values:
        normalised_key = _normalise_config_key(key)
        destination = (
            (splice_aliases if allow_mode_aliases == "splice" else mode_aliases).get(normalised_key)
            if allow_mode_aliases else None
        ) or general_aliases.get(normalised_key)
        if destination is None:
            raise ValueError(
                f"unknown TOML option {key!r} for [{mode}] in {config_path}"
            )
        action = actions_by_destination[destination]
        selected = multi_defaults if allow_mode_aliases == "splice" else defaults
        selected[destination] = _coerce_config_value(
            action, value, key=key, mode=mode
        )
    return defaults, multi_defaults


# Only goal-related Local values are imported by --goal-config; Local's
# population/window search settings must never alter Auto's search algorithm.
_LOCAL_GOAL_TO_AUTO = {
    "objective": "auto_objective",
    "target_frame": "auto_target_frame",
    "frame_range": "frame_range",
    "target_region": "auto_target_region",
    "target_circle": "auto_target_circle",
    "target_object": "auto_target_object",
    "target_point": "auto_target_point",
    "arrival_start": "auto_arrival_start",
    "secondary_objective": "auto_secondary_objective",
    "velocity_frames": "auto_velocity_frames",
    "x_window": "auto_x_window",
    "y_window": "auto_y_window",
    "vx_window": "auto_vx_window",
    "vy_window": "auto_vy_window",
    "require_interaction": "auto_require_interaction",
    "avoid_interaction": "auto_avoid_interaction",
    "require_reference_interactions": "auto_require_reference_interactions",
    "require_region": "auto_require_region",
    "require_region_frames": "auto_require_region_frames",
    "require_jump_region": "auto_require_jump_region",
    "require_jump_frames": "auto_require_jump_frames",
    "require_jumps": "auto_require_jumps",
    "require_drone_detection": "auto_require_drone_detection",
    "require_drone_detection_frames": "auto_require_drone_detection_frames",
    "require_floorguard_detection": "auto_require_floorguard_detection",
    "require_floorguard_detection_frames": "auto_require_floorguard_detection_frames",
    "no_drone_detection": "auto_no_drone_detection",
    "no_drone_detection_frames": "auto_no_drone_detection_frames",
    "survive_after_goal": "auto_survive_after_goal",
    "simulate_enemies": "simulate_enemies",
}


def _load_local_goal_defaults(
    config_path: Path, local_parser: argparse.ArgumentParser
) -> dict[str, object]:
    """Adapt an unchanged Local splice TOML to Auto endpoint options.

    Parsing through Local's existing loader preserves aliases and TOML value
    conversion, including interaction arrays and rectangle string syntax.
    Unknown or invalid Local configuration still gets a useful error.
    """
    local_values, _ = _load_config_defaults(config_path, local_parser, "local")
    return {
        auto_key: local_values[local_key]
        for local_key, auto_key in _LOCAL_GOAL_TO_AUTO.items()
        if local_key in local_values
    }


_LOCAL_WINDOWS_OPTIONS = frozenset({
    "window", "window_shape", "window_span", "windows_per_pass", "local_inputs",
    "jump_start_mutation", "jump_length_mutation", "immutable_jumps", "physics_prune",
    "passes", "window_order", "restarts", "minimum_improvement",
})
_LOCAL_POPULATION_OPTIONS = frozenset({
    "iterations", "beam", "rounds", "stagnation_rounds", "repair_steps",
    "repair_lookback", "mutation_span", "checkpoint", "resume", "top_results",
    "target_region", "target_circle", "arrival_start",
    "require_region", "require_region_frames",
    "require_jump_region", "require_jump_frames", "require_jumps",
    "require_drone_detection", "require_drone_detection_frames",
    "require_floorguard_detection", "require_floorguard_detection_frames",
    "no_drone_detection", "no_drone_detection_frames", "survive_after_goal",
    "secondary_objective", "velocity_frames",
})


def _validate_local_strategy(args: argparse.Namespace, explicit: set[str]) -> None:
    if args.mode != "local":
        return
    incompatible = (
        _LOCAL_WINDOWS_OPTIONS if args.search == "population"
        else _LOCAL_POPULATION_OPTIONS
    ) & explicit
    if incompatible:
        options = ", ".join("--" + name.replace("_", "-") for name in sorted(incompatible))
        needed = "windows" if args.search == "population" else "population"
        raise SystemExit(f"{options} require --search {needed}")
    if "stage_lookback" in explicit:
        raise SystemExit("--stage-lookback is only valid inside a named multi-splicer "
                         "[local] stage file")
    if args.objective in EARLIEST_OBJECTIVES and args.search != "population":
        raise SystemExit(f"--objective {args.objective} requires --search population")


_AUTO_RANDOM_SPLICE_OPTIONS = frozenset({
    "auto_splice_points", "auto_splice_frames_per_point", "auto_splice_mode",
    "auto_splice_interactions", "auto_splice_skip_probability",
    "auto_splice_distance", "auto_splice_radius",
    "auto_splice_lookback", "auto_splice_iterations",
    "auto_splice_repair_iterations", "auto_splice_repair_anchors",
    "auto_splice_repair_searches", "auto_splice_rounds",
    "auto_splice_stagnation_rounds", "auto_splice_auto_stagnation_rounds",
    "auto_splice_local_stagnation_rounds", "auto_splice_speed", "auto_splice_round_speeds",
    "auto_splice_hybrid_local_rounds", "auto_splice_hybrid_auto_iterations",
    "auto_splice_hybrid_cycles", "auto_splice_hybrid_stagnation_cycles",
    "auto_splice_repair_rounds", "auto_splice_frontier", "auto_splice_save_frontier", "auto_splice_stage_lookback", "auto_splice_waypoint_lookback", "auto_splice_exit_lookback",
    "auto_splice_search", "auto_splice_files", "auto_splice_alt_route", "auto_splice_skip_alt_route", "auto_splice_alt_branch", "auto_splice_directory",
    "auto_splice_use_current_run",
    "auto_splice_start", "auto_splice_start_first_round_only",
    "auto_splice_stop", "auto_splice_from_best",
    "auto_splice_single", "auto_splice_no_inter_round_auto",
    "auto_splice_global_auto_stagnation_rounds",
})


_AUTO_ENDPOINT_ONLY_OPTIONS = frozenset({
    "auto_target_frame", "auto_target_region", "auto_target_circle", "auto_target_object", "auto_target_point",
    "auto_arrival_start", "auto_secondary_objective", "auto_velocity_frames", "auto_x_window", "auto_y_window",
    "auto_vx_window", "auto_vy_window", "auto_require_interaction", "auto_avoid_interaction",
    "auto_require_reference_interactions", "auto_require_region", "auto_require_region_frames", "auto_require_jump_region",
    "auto_require_jump_frames", "auto_require_jumps",
    "auto_require_drone_detection", "auto_require_drone_detection_frames",
    "auto_require_floorguard_detection", "auto_require_floorguard_detection_frames",
    "auto_no_drone_detection", "auto_no_drone_detection_frames",
    "auto_survive_after_goal", "auto_completion_policy", "auto_mutation_span",
})


def _validate_auto_goal_strategy(args: argparse.Namespace, explicit: set[str]) -> None:
    """Keep old complete-route Auto strict about unused endpoint-only switches."""
    if args.mode != "auto":
        return
    unused = sorted(_AUTO_RANDOM_SPLICE_OPTIONS & explicit)
    if unused and not args.auto_random_splice:
        raise SystemExit("--" + ", --".join(n.replace("_", "-") for n in unused)
                         + " require --auto-random-splice")
    if args.auto_random_splice and args.auto_splice_mode == "user" and not args.auto_splice_files:
        raise SystemExit("user splice mode requires --auto-splice-files or [auto] splice-files")
    if args.auto_splice_alt_route and (not args.auto_random_splice or args.auto_splice_mode != "user"):
        raise SystemExit("--splice-alt-route requires named multi-splicer mode")
    # A saved-best starting point remains ambiguous across independently
    # ordered routes; a stop boundary can be resolved to a particular route.
    if args.auto_splice_alt_route and args.auto_splice_from_best and not args.auto_splice_single:
        raise SystemExit("alternate routes cannot be combined with --splice-from-best")
    if args.auto_random_splice and args.auto_splice_files and args.auto_splice_mode != "user":
        raise SystemExit("splice-files requires --auto-splice-mode user")
    if (args.auto_random_splice and
            (args.auto_splice_start or args.auto_splice_stop or args.auto_splice_from_best)
            and args.auto_splice_mode != "user"):
        raise SystemExit("--splice-start/--splice-stop/--splice-from-best require named user splice mode")
    if (args.auto_random_splice and args.auto_splice_mode != "user" and
            "auto_splice_stage_lookback" in explicit):
        raise SystemExit("--splice-stage-lookback requires named user splice mode")
    if args.auto_random_splice and args.auto_objective == AUTO_OBJECTIVE_HIGHSCORE:
        raise SystemExit("--auto-random-splice requires --objective speedrun or an endpoint objective (not highscore)")
    if args.auto_random_splice and args.auto_splice_mode == "user":
        # These shared endpoint fields are defaults for each named Local goal,
        # even when Auto itself has the ordinary speedrun objective.
        return
    if args.auto_objective not in AUTO_OBJECTIVES:
        return
    incompatible = sorted(_AUTO_ENDPOINT_ONLY_OPTIONS & explicit)
    if incompatible:
        options = ", ".join("--" + name.replace("_", "-") for name in incompatible)
        raise SystemExit(
            f"{options} require an Auto endpoint objective "
            "(max-x, min-x, max-y, min-y, min-distance, earliest-arrival, earliest-interaction, or earliest-detection)"
        )


class _ConfigArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that applies TOML defaults before parsing the CLI."""

    def parse_args(self, args=None, namespace=None) -> argparse.Namespace:
        actual_args = list(sys.argv[1:] if args is None else args)
        config_paths = _find_option_paths(actual_args, "--config")
        splice_config_paths = _find_option_paths(actual_args, "--splice-config")
        goal_config_paths = _find_option_paths(actual_args, "--goal-config")
        command_parsers = getattr(self, "_command_parsers", {})
        mode = actual_args[0] if actual_args else None
        command_parser = command_parsers.get(mode)
        defaults = {}
        splice_overrides: set[str] = set()
        if command_parser is not None:
            try:
                # Preserve per-file precedence while keeping reusable
                # [multi-splicer] settings out of ordinary Auto campaigns.
                # Each layer is (regular settings, named-splicer settings).
                layers: list[tuple[dict[str, object], dict[str, object]]] = []
                for config_path in config_paths:
                    layers.append(_load_config_defaults(
                        config_path, command_parser, mode))
                if splice_config_paths:
                    if mode != "auto":
                        raise ValueError("--splice-config is only supported in auto mode")
                    for splice_config_path in splice_config_paths:
                        layer = _load_config_defaults(
                            splice_config_path, command_parser, mode)
                        layers.append(layer)
                        splice_overrides.update(layer[0])
                        splice_overrides.update(layer[1])

                # The shared settings may appear in examples/config.toml
                # without a files array; a later per-level --splice-config
                # supplies just that array. Do not activate the shared table
                # for unrelated Auto searches that never name splice files.
                named_splices = (mode == "auto" and (
                    any("auto_splice_files" in regular or
                        "auto_splice_files" in multi
                        for regular, multi in layers)
                    or any(token.split("=", 1)[0] == "--auto-splice-files"
                           for token in actual_args)))
                for regular, multi in layers:
                    defaults.update(regular)
                    if named_splices:
                        defaults.update(multi)

                if ("auto_splice_files" in splice_overrides
                        and "auto_splice_mode" not in splice_overrides):
                    # An explicitly selected named-splice config overrides
                    # unrelated random/physics defaults inherited from Auto.
                    defaults["auto_splice_mode"] = "user"
                if ("auto_splice_files" in splice_overrides
                        and "auto_random_splice" not in splice_overrides):
                    defaults["auto_random_splice"] = True
                if goal_config_paths:
                    if mode != "auto":
                        raise ValueError("--goal-config is only supported in auto mode")
                    for goal_config_path in goal_config_paths:
                        defaults.update(_load_local_goal_defaults(
                            goal_config_path, command_parsers["local"]))
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        # Track command-line options separately from TOML-provided values.
        # A --rounds CLI override takes precedence over a stagnation value
        # supplied by a config file; explicit CLI --stagnation-rounds still wins.
        cli_explicit: set[str] = set()
        explicit = set(defaults)
        if command_parser is not None:
            option_destinations = {
                option: action.dest for action in command_parser._actions
                for option in action.option_strings
            }
            cli_explicit.update(
                option_destinations[token.split("=", 1)[0]]
                for token in actual_args
                if token.split("=", 1)[0] in option_destinations
            )
            explicit.update(cli_explicit)
        saved_action_defaults = (
            [(action, action.default) for action in command_parser._actions
             if action.dest in defaults] if command_parser is not None else []
        )
        saved_parser_defaults = dict(command_parser._defaults) if command_parser is not None else {}
        if command_parser is not None:
            command_parser.set_defaults(**defaults)
        try:
            result = super().parse_args(actual_args, namespace)
        finally:
            if command_parser is not None:
                command_parser._defaults.clear()
                command_parser._defaults.update(saved_parser_defaults)
                for action, default in saved_action_defaults:
                    action.default = default
        if command_parser is not None:
            for token in actual_args:
                option = token.split("=", 1)[0]
                if option.startswith("--") and option not in option_destinations:
                    matches = {destination for name, destination in option_destinations.items()
                               if name.startswith(option)}
                    if len(matches) == 1:
                        explicit.update(matches)
                        cli_explicit.update(matches)
        # A requested stagnation stop must not silently inherit the default
        # one-round cap.  A CLI stagnation limit overrides TOML rounds; an
        # explicit --rounds still caps the run when both CLI flags are given.
        # The same rule applies to a TOML-only stagnation limit without rounds.
        if mode == "local" and result.search == "population":
            if result.stagnation_rounds > 0 and (
                ("stagnation_rounds" in cli_explicit and "rounds" not in cli_explicit)
                or ("stagnation_rounds" in defaults and "rounds" not in defaults
                    and "rounds" not in cli_explicit)
            ):
                result.rounds = 0
            # An explicitly requested finite round count uses its full budget
            # unless stagnation is also explicitly selected at that level.
            elif result.rounds > 0 and (
                ("rounds" in cli_explicit and "stagnation_rounds" not in cli_explicit)
                or ("rounds" in defaults and "rounds" not in cli_explicit
                    and "stagnation_rounds" not in defaults)
            ):
                result.stagnation_rounds = 0
        # Like Local --rounds, an explicit Hybrid cycle budget uses the
        # entire budget unless the caller also opts into a CLI stopping rule.
        # Shared TOML patience/speed defaults must not shorten that budget.
        if (mode == "auto" and result.auto_splice_search in
                ("hybrid", "hybrid-restart", "hybrid-local-control") and
                "auto_splice_hybrid_cycles" in cli_explicit):
            if "auto_splice_hybrid_stagnation_cycles" not in cli_explicit:
                result.auto_splice_hybrid_stagnation_cycles = 0
            if "auto_splice_speed" not in cli_explicit and result.auto_splice_speed != "vvfast":
                result.auto_splice_speed = None
        if mode == "auto" and result.auto_splice_files:
            # A named file list is sufficient to activate the integrated
            # multi-splicer: no extra random-splice flag or mode is required.
            if "auto_splice_mode" not in explicit:
                result.auto_splice_mode = "user"
            if "auto_random_splice" not in explicit:
                result.auto_random_splice = True
        # Disable the alternate branch before validation, short-route expansion,
        # goal loading, checkpoint selection, and any search/merge/repair work.
        # Keep the declaration in the TOML so clearing this option restores it.
        if mode == "auto" and result.auto_splice_skip_alt_route:
            result.auto_splice_alt_route = ()
        _validate_local_strategy(result, explicit)
        _validate_auto_goal_strategy(result, explicit)
        result._explicit_options = frozenset(explicit)
        result._cli_explicit_options = frozenset(cli_explicit)
        result._goal_config_paths = tuple(goal_config_paths)
        return result


def parse_splice_round_speeds(value: str) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise argparse.ArgumentTypeError("round-speeds requires comma-separated preset names")
    modes = tuple(mode.strip().lower() for mode in value.split(","))
    if not modes or any(mode not in ("current", "very-fast", "vfast", "fast", "normal", "slow") for mode in modes):
        raise argparse.ArgumentTypeError("round-speeds requires current,very-fast/vfast,fast,normal,slow")
    return modes


def _parse_non_negative_splice_branch(value: str) -> int:
    try:
        branch = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("splice branch must be a non-negative integer") from exc
    if branch < 0:
        raise argparse.ArgumentTypeError("splice branch must be a non-negative integer")
    return branch


def parse_splice_files(value: str) -> tuple[str, ...]:
    """Named files only, not arbitrary paths; ordering is user-controlled."""
    if not isinstance(value, str):
        raise argparse.ArgumentTypeError("splice-files requires comma-separated names")
    names = tuple(name.strip() for name in value.split(","))
    if (not names or any(not name or name in (".", "..") or "/" in name or "\\" in name
                         for name in names) or len(set(names)) != len(names)):
        raise argparse.ArgumentTypeError("splice-files requires unique, nonempty filenames without paths")
    return names


def _resolve_named_splice_files(directory: Path, names: Sequence[str]) -> tuple[tuple[str, Path], ...]:
    """Resolve .txt/.toml Local goal configurations in the given order."""
    resolved = []
    for name in names:
        suffix = Path(name).suffix.lower()
        if suffix not in ("", ".txt", ".toml"):
            raise ValueError(f"unsupported splice file extension: {name}")
        candidates = ([directory / name] if suffix else
                      [directory / (name + ".txt"), directory / (name + ".toml")])
        found = [path for path in candidates if path.is_file()]
        if len(found) != 1:
            raise ValueError(f"splice {name!r}: expected exactly one .txt/.toml file in "
                             f"{directory}, found {len(found)}")
        resolved.append((name, found[0]))
    return tuple(resolved)


# These are the population-level knobs that can be applied to BOTH Auto and
# Local inside an individual named splice. The stage goal and the backend's
# optimization settings are independent of [multi-splicer] search="both".
_SPLICE_LOCAL_BACKEND_OPTIONS: dict[str, tuple[str, ...]] = {
    "iterations": ("iterations",),
    "beam": ("beam",),
    "mutation_span": ("endpoint_mutation_span", "local_mutation_span"),
    "repair_steps": ("endpoint_repair_steps", "local_repair_steps"),
    "repair_lookback": ("endpoint_repair_lookback", "local_repair_lookback"),
    "top_results": ("backend_top_results",),
    "workers": ("workers",),
}


def _named_splice_directory(args: argparse.Namespace) -> Path:
    """Use the identical directory for pre-level physics and stage goal loading."""
    explicit_directory = getattr(args, "auto_splice_directory", None)
    if explicit_directory is not None:
        return Path(explicit_directory)
    splice_config = getattr(args, "splice_config", None)
    if splice_config is None:
        option_paths = (_find_option_paths(sys.argv[1:], "--splice-config") or
                        _find_option_paths(sys.argv[1:], "--auto-splice-config"))
        splice_config = option_paths[-1] if option_paths else None
    if splice_config is not None:
        return Path(splice_config).parent
    input_value = getattr(args, "input", None)
    if input_value is None:  # lightweight unit-test namespaces
        return Path.cwd()
    input_path = Path(input_value)
    return input_path.parent.parent / "splices" / input_path.stem


def _load_named_splice_stages(level, frames, args, directory: Path, names: Sequence[str]):
    """Apply a Local file's goal and meaningful search overrides to each stage.

    Per-stage constraints are shared by Auto and Local. A Local file's
    ``search=population`` only documents its standalone Local strategy; it
    never overrides [multi-splicer] search="both". Options that cannot be
    honored by this managed search are rejected, not silently discarded.
    """
    from nv14_user_splice import UserSpliceStage, _materialise_splice_tail
    parser = build_parser()._command_parsers["local"]
    stages = []
    cli_explicit = getattr(args, "_cli_explicit_options", frozenset())
    # The full-run Level can have guards enabled for safety even when one
    # particular stage disables them. Each stage gets its own physics Level.
    shared_enemies = (True if getattr(args, "simulate_enemies", None) is None
                      else args.simulate_enemies)
    worlds = {level.simulate_enemies: level}
    for name, path in _resolve_named_splice_files(directory, names):
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
        for section in ("auto", "multi-splicer", "jump-pattern", "dump-player", "encode-video"):
            if section in raw and raw[section]:
                raise ValueError(f"splice {name!r} ({path}): [{section}] is not a Local stage; "
                                 "use [local] and the per-level [multi-splicer] file")
        local_values, _ = _load_config_defaults(path, parser, "local")
        values = {auto_key: local_values[local_key]
                  for local_key, auto_key in _LOCAL_GOAL_TO_AUTO.items()
                  if local_key in local_values}
        if "auto_objective" not in values or "auto_target_frame" not in values:
            raise ValueError(f"splice {name!r} ({path}) requires objective and target-frame")
        search = local_values.get("search", "population")
        if search != "population":
            raise ValueError(f"splice {name!r} ({path}): search={search!r} is not supported "
                             "in the named Auto/Local population multi-splicer")
        permitted = (set(_LOCAL_GOAL_TO_AUTO) | set(_SPLICE_LOCAL_BACKEND_OPTIONS) |
                     {"search", "rounds", "stagnation_rounds", "stage_lookback", "dead_end"})
        unsupported = sorted(set(local_values) - permitted)
        if unsupported:
            raise ValueError(f"splice {name!r} ({path}): unsupported per-splice "
                             f"option(s): {', '.join(unsupported)}; these cannot be "
                             "applied to both managed backends")
        stage_enemies = (shared_enemies if _splice_enemy_cli_explicit(args)
                         else local_values.get("simulate_enemies", shared_enemies))
        if stage_enemies not in worlds:
            worlds[stage_enemies] = parse_level_string(
                level.source_level_string, simulate_enemies=stage_enemies)
        stage_level = worlds[stage_enemies]
        stage_args = argparse.Namespace(**vars(args))
        # Shared values are defaults, not unrelated goals to be discarded.
        # Explicit stage options override inherited shared Auto goal values.
        vars(stage_args).update(values)
        overrides: dict[str, object] = {}
        for local_key, config_fields in _SPLICE_LOCAL_BACKEND_OPTIONS.items():
            if local_key not in local_values:
                continue
            # Explicit CLI backend options have higher precedence than TOML.
            cli_destinations = {
                "iterations": {"auto_splice_iterations"},
                "beam": {"beam"},
                "mutation_span": {"auto_mutation_span"},
                "repair_steps": {"auto_endpoint_repair_steps"},
                "repair_lookback": {"auto_endpoint_repair_lookback"},
                "workers": {"workers"},
            }.get(local_key, set())
            if cli_destinations & cli_explicit:
                continue
            for field in config_fields:
                overrides[field] = local_values[local_key]
        # Per-stage lookback controls how many older stage frontiers can seed
        # THIS splice. An explicit global CLI override takes precedence.
        if ("stage_lookback" in local_values and
                "auto_splice_stage_lookback" not in cli_explicit):
            overrides["stage_lookback"] = local_values["stage_lookback"]
        # Per-stage Local stopping options are legitimate inherited settings.
        # Hybrid uses its own cycles instead; do not reject shared goal files
        # or turn the dormant settings into stage overrides.
        hybrid_mode = args.auto_splice_search in (
            "hybrid", "hybrid-restart", "hybrid-local-control")
        if "rounds" in local_values and not hybrid_mode:
            if args.auto_splice_auto_stagnation_rounds or args.auto_splice_local_stagnation_rounds:
                raise ValueError(f"splice {name!r} ({path}): rounds is unused with "
                                 "independent Auto/Local stagnation; remove it")
            if "auto_splice_rounds" not in cli_explicit:
                overrides["splice_rounds"] = local_values["rounds"]
        if "stagnation_rounds" in local_values and not hybrid_mode:
            # An explicit per-stage population patience overrides both backend
            # patience limits when [multi-splicer] search="both". This remains
            # a backend-round threshold, NEVER the older whole-cycle limit.
            patience = local_values["stagnation_rounds"]
            if "auto_splice_stagnation_rounds" not in cli_explicit:
                overrides["splice_stagnation_rounds"] = 0
            if (args.auto_splice_search in ("both", "endpoint-auto") and
                    "auto_splice_auto_stagnation_rounds" not in cli_explicit):
                overrides["splice_auto_stagnation_rounds"] = patience
            if (args.auto_splice_search in ("both", "local") and
                    "auto_splice_local_stagnation_rounds" not in cli_explicit):
                overrides["splice_local_stagnation_rounds"] = patience
        try:
            goal_frames = _materialise_splice_tail(frames, values["auto_target_frame"])
            goal, start, end = _auto_goal_from_options(stage_level, goal_frames, stage_args)
        except (ValueError, RuntimeError) as exc:
            raise ValueError(f"invalid splice {name!r} ({path}): {exc}") from exc
        if (getattr(args, "_single_hybrid_mode", False) and
                args.auto_splice_hybrid_auto_iterations is None):
            # The direct Hybrid shortcut uses the *same per-worker Auto round*
            # budget as `auto INPUT --goal-config GOAL`, based on the actual
            # editable window. Local keeps its independent splice budget.
            # Full multi-splicer Hybrid deliberately retains its own budget.
            overrides["hybrid_auto_iterations"] = resolve_auto_endpoint_iterations(
                full_run_iterations=args.iterations,
                endpoint_iterations=args.auto_endpoint_iterations,
                endpoint_iterations_per_frame=args.auto_endpoint_iterations_per_frame,
                range_start=start, range_end=(goal.target_frame if end is None else end),
            )
        stages.append(UserSpliceStage(name, goal, start,
                                      goal.target_frame if end is None else end,
                                      config_overrides=overrides,
                                      simulate_enemies=stage_enemies,
                                      dead_end=local_values.get("dead_end", False)))
    return tuple(stages)


def parse_splice_interactions(value: str) -> tuple[str, ...]:
    """Parse the optional physics event kinds (TOML also accepts string arrays)."""
    if not isinstance(value, str):
        raise argparse.ArgumentTypeError("splice interactions must be comma-separated")
    choices = {"switch", "walljump", "landing", "bounceblock"}
    values = tuple(part.strip().lower() for part in value.split(","))
    if not values or any(part not in choices for part in values) or len(set(values)) != len(values):
        raise argparse.ArgumentTypeError(
            "splice interactions must be unique names from switch, walljump, landing, bounceblock")
    return values


def _single_splice_both_arguments(argv: Sequence[str]) -> list[str]:
    """Adapt `both IN.ltm --goal-config goal.txt` to one named stage.

    Both and hybrid reuse multi-splicer's exact Auto/Local coordinator,
    goal verification and output checks rather than a second search engine.
    Hybrid schedules fixed 1+N rounds; both retains its historical patience.
    """
    command = list(argv)
    if not command or command[0] not in ("both", "hybrid"):
        return command
    hybrid = command[0] == "hybrid"
    command[0] = "auto"
    goal = None
    for index, item in enumerate(tuple(command)):
        if item == "--goal-config" and index + 1 < len(command):
            goal = command[index + 1]
            del command[index:index + 2]
            break
        if item.startswith("--goal-config="):
            goal = item.split("=", 1)[1]
            command.remove(item)
            break
    if goal is None:
        raise SystemExit(f"{'hybrid' if hybrid else 'both'} mode requires --goal-config SPLICE.txt")
    goal_path = Path(goal)
    if goal_path.suffix not in (".txt", ".toml"):
        raise SystemExit(f"{'hybrid' if hybrid else 'both'} goal must be a named "
                         ".txt or .toml Local goal file")
    command.extend(("--auto-splice-directory", str(goal_path.parent),
                    "--auto-splice-files", goal_path.stem,
                    "--auto-splice-search", "hybrid" if hybrid else "both"))
    explicit = {item.split("=", 1)[0] for item in command}
    defaults = ((("--auto-runs",), "1"),) if hybrid else (
        (("--splice-auto-stagnation-rounds", "--auto-splice-auto-stagnation-rounds"), "5"),
        (("--splice-local-stagnation-rounds", "--auto-splice-local-stagnation-rounds"), "20"),
        (("--auto-runs",), "1"),
    )
    for options, default in defaults:
        if not any(option in explicit for option in options):
            command.extend((options[0], default))
    return command


def _expand_named_splice_alt_route(
    primary: Sequence[str], alternate: Sequence[str],
) -> tuple[str, ...]:
    """Expand an alternate branch that rejoins the primary route.

    ``[A, X, Y, B]`` replaces the primary stages strictly between shared
    seams A and B. ``[X, Y, B]`` is also valid when the two routes have
    different beginnings: X and Y replace the primary prefix before B.
    Full routes ending in ``end`` retain their historical meaning.
    """
    primary, alternate = tuple(primary), tuple(alternate)
    if not alternate or alternate[-1] == "end":
        return alternate
    if len(set(primary)) != len(primary) or len(set(alternate)) != len(alternate):
        raise ValueError("splice-files and short alt-route must not contain duplicate names")
    left, right = alternate[0], alternate[-1]
    if right not in primary:
        raise ValueError("short alt-route must end at a name in splice-files "
                         f"(got {right!r})")
    if left in primary:
        if len(alternate) < 3:
            raise ValueError("short alt-route must contain start seam, at least one "
                             "divergent splice, and end seam")
        start, stop = primary.index(left), primary.index(right)
        if stop <= start:
            raise ValueError("short alt-route end seam must follow its start seam "
                             "in splice-files")
        prefix = primary[:start + 1]
        branch_start = 1  # The first alternate entry is the shared start seam.
    else:
        # The alternate route diverges at frame zero, before any primary
        # splice. Its first name is itself a divergent stage, not a seam.
        prefix = ()
        branch_start = 0
    duplicate = [name for name in alternate[branch_start:-1] if name in primary]
    if duplicate:
        raise ValueError("short alt-route divergent splices must not duplicate "
                         f"primary-route splices: {', '.join(duplicate)}")
    return prefix + alternate[branch_start:-1] + primary[primary.index(right):]


def _start_selects_alternate_route(
    primary_names: Sequence[str], alternate_names: Sequence[str],
    start_at: str | None,
) -> bool:
    """Select the alternate route only for an exclusively alternate start.

    Names shared between routes still use the existing interleaved search.
    Unknown names are left for the normal named-stage validation error.
    """
    return bool(start_at is not None and start_at not in primary_names and
                start_at in alternate_names)


def _check_mode_arguments(argv: Sequence[str]) -> list[str]:
    """Translate `check INPUT [SPLICE]` into read-only named Auto checking.

    Keep one goal/level parser rather than introducing a competing endpoint
    interpretation. The tas.py shortcut uses the same --check-splices mode.
    """
    command = list(argv)
    if not command or command[0] != "check":
        return command
    if len(command) >= 2 and command[1] in ("-h", "--help"):
        return ["auto", "--help"]
    if len(command) < 2 or command[1].startswith("-"):
        raise SystemExit("check requires INPUT (a positional replay path)")
    input_path = Path(command[1])
    extra = command[2:]
    single = None
    if extra and not extra[0].startswith("-"):
        single = extra.pop(0)
    if not _find_option_paths(extra, "--splice-config") and not _find_option_paths(
            extra, "--auto-splice-files"):
        inferred = (input_path.parent.parent / "splices" / input_path.stem /
                    "multi-splicer.toml")
        if inferred.is_file():
            extra = ["--splice-config", str(inferred), *extra]
    result = ["auto", str(input_path), *extra, "--check-splices"]
    if single is not None:
        result += ["--check-splice", single]
    return result


def parse_arguments(
    argv: Sequence[str] | None = None,
) -> argparse.Namespace:
    """Parse CLI arguments, applying TOML defaults before explicit CLI values."""
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    actual_argv = _check_mode_arguments(actual_argv)
    both_mode = bool(actual_argv and actual_argv[0] in ("both", "hybrid"))
    single_hybrid_mode = bool(actual_argv and actual_argv[0] == "hybrid")
    actual_argv = _single_splice_both_arguments(actual_argv)
    namespace = build_parser().parse_args(actual_argv)
    namespace._both_mode = both_mode
    namespace._single_hybrid_mode = single_hybrid_mode
    # The whole named route remains available for checkpoint promotion and
    # propagation. Only this one stage is searched; in particular Hybrid must
    # never fall through to the following splice.
    single = getattr(namespace, "auto_splice_single", None)
    if getattr(namespace, "auto_splice_start_first_round_only", False):
        if single is not None:
            raise SystemExit("--start-at-splice-first-round-only cannot be used with --single-splice")
        if namespace.auto_splice_start is None:
            raise SystemExit("--start-at-splice-first-round-only requires --start-at-splice")
        if namespace.auto_splice_from_best is not None:
            raise SystemExit("--start-at-splice-first-round-only cannot be used with --splice-from-best")
    if single is not None:
        if not (namespace.mode == "auto" and namespace.auto_splice_files):
            raise SystemExit("--single-splice requires a named multi-splicer route")
        if ((namespace.auto_splice_start is not None and namespace.auto_splice_start != single) or
                (namespace.auto_splice_stop is not None and namespace.auto_splice_stop != single)):
            raise SystemExit("--single-splice cannot select a different --splice-start/stop")
        namespace.auto_splice_start = namespace.auto_splice_stop = single
    if (namespace.mode == "auto" and namespace.auto_splice_search in
            ("hybrid", "hybrid-restart", "hybrid-local-control") and not namespace.auto_splice_files):
        raise SystemExit("hybrid splice search currently requires named --auto-splice-files "
                         "or the `hybrid` single-goal shortcut")
    if (getattr(namespace, "auto_splice_alt_route", ()) and
            getattr(namespace, "auto_splice_files", ())):
        try:
            namespace.auto_splice_alt_route = _expand_named_splice_alt_route(
                namespace.auto_splice_files, namespace.auto_splice_alt_route)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    if namespace.mode in {"dump-player", "encode-video"}:
        return namespace
    if namespace.mode != "local" and namespace.frame_range is not None:
        try:
            range_count = len(_frame_range_texts(namespace.frame_range))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if range_count != 1:
            raise SystemExit(
                "multiple optimisation ranges are only supported by local mode"
            )
    # Keep the historical Namespace return type for callers that use the
    # parser directly, while also materialising the typed configuration layer
    # once for the executable path.
    try:
        namespace._mode_configs = build_mode_configs(namespace)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return namespace


def build_parser() -> argparse.ArgumentParser:
    parser = _ConfigArgumentParser(
        description=(
            "Optimise an n v1.4 replay, dump player state, or encode video. Choose "
            "auto, check (read-only splice feasibility), local, both, hybrid "
            "(single-goal 1 Auto + N Local rounds), "
            "jump-pattern, dump-player, or encode-video."
        )
    )
    subparsers = parser.add_subparsers(
        dest="mode",
        required=True,
        metavar="{auto,check,local,jump-pattern,dump-player,encode-video}",
        title="subcommands",
        description="select an optimisation strategy, player dump, or video export",
    )
    command_parsers = {
        "auto": subparsers.add_parser(
            "auto",
            help="autonomous whole-level speedrun/highscore search",
            description="Run autonomous whole-level speedrun/highscore search.",
        ),
        "local": subparsers.add_parser(
            "local",
            help="bounded window or population endpoint search",
            description=(
                "Optimise a bounded replay segment with sliding windows or an "
                "evolving population; level completion is not required."
            ),
        ),
        "jump-pattern": subparsers.add_parser(
            "jump-pattern",
            help="successful-jump pulse search",
            description="Run exhaustive successful-jump pulse search.",
        ),
    }
    setattr(parser, "_command_parsers", command_parsers)

    auto_modes = frozenset({"auto"})
    local_modes = frozenset({"local"})
    jump_pattern_modes = frozenset({"jump-pattern"})
    fixed_frame_modes = frozenset({"local", "jump-pattern"})
    auto_and_local_modes = frozenset({"auto", "local"})

    class _CommandArguments:
        """Define an option only on the subcommands where it is valid."""

        def __init__(self, targets):
            self._targets = (
                tuple(targets.items())
                if isinstance(targets, Mapping)
                else tuple(targets)
            )

        def add_argument(self, *args, modes=None, **kwargs):
            for mode, target in self._targets:
                if modes is not None and mode not in modes:
                    # Inapplicable actions must be absent, rather than merely
                    # hidden from help. Besides allowing wrong-mode CLI flags,
                    # hidden actions would also become accepted TOML aliases in
                    # _config_destination_maps() and then be silently ignored.
                    continue
                target.add_argument(*args, **kwargs)

        def add_mutually_exclusive_group(self, **kwargs):
            return _CommandArguments(
                (
                    mode,
                    target.add_mutually_exclusive_group(**kwargs),
                )
                for mode, target in self._targets
            )

    command = _CommandArguments(command_parsers)
    command.add_argument(
        "input",
        type=Path,
        help="combined custom-level/replay text file or libTAS .ltm movie",
    )
    command.add_argument(
        "--color", action=argparse.BooleanOptionalAction, default=True,
        help="color bests, and check-mode feasible (green) / infeasible and errors (red) "
             "(default: enabled; --no-color disables)",
    )
    command.add_argument(
        "--levels-file",
        type=Path,
        help=(
            "N level database used to resolve the level data for an .ltm input"
        ),
    )
    command.add_argument(
        "--level-id",
        type=parse_ltm_level_id,
        metavar="NN-N",
        help=(
            "level identifier for an .ltm whose filename does not begin with "
            "an ID such as 00-0 or 00-0_rta; normally inferred from the filename"
        ),
    )
    command.add_argument(
        "--ltm-postroll",
        type=parse_nonnegative_int,
        metavar="N",
        help=(
            "for a raw .ltm, treat exactly N frames at the end of the active "
            "input log as post-roll instead of inferring all trailing N-idle "
            "frames; this boundary remains authoritative in Auto; use 0 to "
            "keep every post-Space frame in the replay"
        ),
    )
    command.add_argument(
        "--retime",
        type=parse_retime_spec,
        action="append",
        default=[],
        metavar="START:DELTA",
        help=(
            "pre-search replay retime; START must be an input-transition frame or "
            "'whole', DELTA is -3..-1 or +1..+3. Every transition from START "
            "onward moves together while replay length stays fixed. Repeatable; "
            "multiple specs are applied sequentially before the selected search mode"
        ),
    )
    command.add_argument(
        "--iterations",
        modes=auto_modes,
        type=int,
        default=5000,
        metavar="N",
        help=(
            "auto mode macro candidate evaluation budget per independent "
            "worker search and round (default: 5000)"
        ),
    )
    command.add_argument(
        "--auto-endpoint-iterations", modes=auto_modes,
        type=parse_nonnegative_int, default=None, metavar="N",
        help=("per-worker proposal budget for Auto with Local-style goals; "
              "defaults to --iterations, does not affect full-run Auto"),
    )
    command.add_argument(
        "--auto-endpoint-iterations-per-frame", modes=auto_modes,
        type=parse_positive_finite_float, default=None, metavar="RATE",
        help=("Auto endpoint proposals per editable frame (inclusive); "
              "used when --auto-endpoint-iterations is unset, "
              "does not affect full-run Auto"),
    )
    command.add_argument(
        "--auto-runs",
        modes=auto_modes,
        type=int,
        default=1,
        metavar="N",
        help=(
            "auto mode parallel rounds; every round restarts all workers from "
            "the best prior result; 0 repeats indefinitely until Ctrl+C "
            "(default: 1)"
        ),
    )
    command.add_argument(
        "--auto-stagnation-runs",
        modes=auto_modes,
        type=parse_nonnegative_int,
        default=0,
        metavar="N",
        help=(
            "stop after N consecutive completed Auto rounds without an "
            "objective gain or at least 0.5 px of exit-distance gain since "
            "the prior round; 0 disables this limit (default: 0)"
        ),
    )
    command.add_argument(
        "--auto-checkpoint",
        modes=auto_modes,
        type=Path,
        metavar="FILE",
        help=(
            "atomically save the complete committed Auto population and "
            "campaign state to FILE after every finished round"
        ),
    )
    command.add_argument(
        "--auto-resume",
        modes=auto_modes,
        action="store_true",
        help=(
            "resume a compatible existing --auto-checkpoint; if FILE does "
            "not yet exist, start a new checkpointed campaign"
        ),
    )
    command.add_argument(
        "--auto-parent",
        modes=auto_modes,
        dest="auto_parents",
        type=Path,
        action="append",
        default=[],
        metavar="FILE",
        help=(
            "additional completed replay used as a generation-0 Auto parent; "
            "must contain exactly the same level as positional INPUT. "
            "Repeatable"
        ),
    )
    command.add_argument(
        "--beam",
        modes=auto_modes,
        type=int,
        default=32,
        metavar="N",
        help="auto mode retained candidate population (default: 32)",
    )
    command.add_argument(
        "--max-retime",
        modes=auto_modes,
        type=int,
        default=3,
        metavar="N",
        help="auto mode maximum suffix shift in frames, from 1 to 3 (default: 3)",
    )
    command.add_argument(
        "--auto-objective", "--objective",
        modes=auto_modes, dest="auto_objective",
        choices=(*AUTO_OBJECTIVES, "max-x", "min-x", "max-y", "min-y", "min-distance", "earliest-arrival", "earliest-interaction", "earliest-detection", *sorted(VELOCITY_OBJECTIVES)),
        default=AUTO_OBJECTIVE_SPEEDRUN,
        help=(
            "auto mode objective: speedrun minimises raw completion tick; "
            "highscore maximises gold bonus ticks minus completion tick "
            "(default: speedrun)"
        ),
    )
    command.add_argument(
        "--auto-random-splice", modes=auto_modes, action="store_true",
        help="switch-safe stochastic route waypoint splicing; requires completed speedrun",
    )
    command.add_argument("--auto-splice-search", modes=auto_modes,
                         choices=("local", "endpoint-auto", "both", "hybrid", "hybrid-restart", "hybrid-local-control"),
                         default="local",
                         help="splice search: Local, endpoint Auto, both, or fixed-cycle hybrid "
                              "(hybrid shares populations; restart controls do not)")
    command.add_argument("--splice-hybrid-auto-iterations",
                         "--auto-splice-hybrid-auto-iterations",
                         dest="auto_splice_hybrid_auto_iterations", modes=auto_modes,
                         type=parse_positive_int, default=None, metavar="N",
                         help="Hybrid: independent Auto proposals per worker per round; "
                              "single-goal hybrid defaults to standalone Auto endpoint budget")
    command.add_argument("--splice-hybrid-local-rounds", "--auto-splice-hybrid-local-rounds",
                         dest="auto_splice_hybrid_local_rounds", modes=auto_modes,
                         type=parse_positive_int, default=5, metavar="N",
                         help="hybrid: uninterrupted Local rounds per 1 Auto round (default 5)")
    command.add_argument("--splice-hybrid-cycles", "--auto-splice-hybrid-cycles",
                         "--hybrid-cycles", "--cycles",
                         dest="auto_splice_hybrid_cycles", modes=auto_modes,
                         type=parse_positive_int, default=5, metavar="K",
                         help="hybrid: 1+N round cycles per stage seed (default 5); explicit CLI count uses all cycles unless CLI stagnation or speed is also set")
    command.add_argument("--splice-hybrid-stagnation-cycles", "--auto-splice-hybrid-stagnation-cycles",
                         dest="auto_splice_hybrid_stagnation_cycles", modes=auto_modes,
                         type=int, default=0, metavar="K",
                         help="hybrid: stop after K cycles without stage-objective gain (0 uses all cycles); overridden by --splice-speed")
    command.add_argument("--auto-splice-mode", modes=auto_modes,
                         choices=("random", "complexity", "physics", "user"), default="random",
                         help="waypoint selection: random (default), complexity boundaries, physical interactions, or user-named goal files")
    command.add_argument("--splice-alt-route", "--auto-splice-alt-route",
                         dest="auto_splice_alt_route", modes=auto_modes,
                         type=parse_splice_files, metavar="NAMES",
                         help="alternate named splice route, or short branch bounded by two "
                              "primary-route seam names; only divergent stages are searched")
    command.add_argument("--splice-skip-alt-route", "--auto-splice-skip-alt-route",
                         dest="auto_splice_skip_alt_route", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=False,
                         help="ignore any configured alt-route and run only the primary "
                              "named splice route (also [multi-splicer] skip-alt-route=true); "
                              "--no-splice-skip-alt-route re-enables it")
    command.add_argument("--splice-alt-branch", "--auto-splice-alt-branch", "--splice-branch",
                         dest="auto_splice_alt_branch", modes=auto_modes,
                         type=_parse_non_negative_splice_branch, default=0, metavar="N",
                         help="use LTM inputsN rather than inputs as the alternate route's "
                              "input seed (0 keeps the ordinary shared-prefix seed; "
                              "[multi-splicer] branch=N)")
    command.add_argument("--auto-splice-files", modes=auto_modes,
                         type=parse_splice_files, metavar="NAMES",
                         help="ordered comma-separated Local splice names; [auto] splice-files accepts a TOML array")
    command.add_argument("--auto-splice-directory", modes=auto_modes,
                         type=Path, metavar="DIR",
                         help="directory containing named .txt/.toml goals (default: ../splices/LEVEL relative to input)")
    command.add_argument("--check-splices", modes=auto_modes, action="store_true",
                         help="read-only: check primary splices against inputs and alternate "
                              "splices against configured inputsN (if branch=N); shared "
                              "junctions on both; no search or saving")
    command.add_argument("--check-splice", modes=auto_modes, metavar="NAME",
                         help="with --check-splices, check only this named splice; "
                              "also works without a multi-splicer route")
    command.add_argument("--single-splice", dest="auto_splice_single", modes=auto_modes,
                         metavar="NAME", help="search only this named splice, retaining the full route for checkpoint saving, merges, repair and retiming")
    command.add_argument("--no-splice-propagation", "--no-propagation", dest="auto_no_splice_propagation",
                         modes=auto_modes, action="store_true",
                         help="skip merge, bridge repair and gain retiming; still save and validate named splice checkpoints")
    command.add_argument("--splice-start", "--start-at-splice", "--auto-splice-start", dest="auto_splice_start",
                         modes=auto_modes, metavar="NAME",
                         help="first named splice to optimise (inclusive; earlier helper goals are non-binding)")
    command.add_argument("-u", "--start-at-splice-first-round-only", "--splice-start-first-round-only",
                         dest="auto_splice_start_first_round_only", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=False,
                         help="use --start-at-splice only in outer round 1; all later rounds "
                              "start from the first configured splice (also "
                              "[multi-splicer] start-first-round-only=true)")
    command.add_argument("--splice-stop", "--stop-at-splice", "--auto-splice-stop", dest="auto_splice_stop",
                         modes=auto_modes, metavar="NAME",
                         help="last named splice to search (inclusive) in each outer round; later checkpoints remain available for merge, repair and reporting")
    command.add_argument("--splice-from-best", dest="auto_splice_from_best",
                         modes=auto_modes, metavar="NAME",
                         help="seed from the best saved LTM/TXT for NAME and, by default, "
                              "search from the next splice; preserve the current verified "
                              "run as the final-score baseline")
    command.add_argument("--splice-merge-bests", dest="auto_splice_merge_bests",
                         modes=auto_modes, action="store_true",
                         help="attempt replay-verified joins of saved best checkpoints "
                              "across preceding named splices")
    command.add_argument("--skip-startup-merge", "--splice-skip-startup-merge",
                         dest="auto_splice_skip_startup_merge", modes=auto_modes,
                         action="store_true", default=False,
                         help="skip the initial saved-splice merge before search; "
                              "keep checkpoint loading and the final merge enabled")
    command.add_argument("--no-inter-round-auto", "--no-final-auto",
                         dest="auto_splice_no_inter_round_auto",
                         modes=auto_modes, action="store_true", default=False,
                         help="named multi-splicer: omit whole-run Auto between rounds "
                              "and after the final merge")
    command.add_argument("--global-auto-stagnation-rounds",
                         "--inter-round-auto-stagnation-rounds",
                         dest="auto_splice_global_auto_stagnation_rounds",
                         modes=auto_modes, type=parse_positive_int, default=5,
                         metavar="N",
                         help="named multi-splicer: stop each whole-run Auto pass "
                              "after N consecutive stagnant rounds, both between "
                              "splice rounds and after the final merge (default: 5); "
                              "frame gains or distance gains >0.1 px reset the counter; "
                              "smaller gains in the final pass guarantee two remaining rounds (capped at N)")
    command.add_argument("--splice-merge-verbose", dest="auto_splice_merge_verbose",
                         modes=auto_modes, action="store_true",
                         help="log every merge pairing/rejection (default: compact progress and saved gains)")
    command.add_argument("--splice-merge-only", "--merge", dest="auto_splice_merge_only",
                         modes=auto_modes, action="store_true",
                         help="attempt verified merges of saved named-splice bests, "
                              "report rejected joins and saved gains, then exit "
                              "without Auto/Local search (implies --splice-merge-bests)")
    command.add_argument("--splice-merge-repair-only", "--repair", dest="auto_splice_merge_repair_only",
                         modes=auto_modes, action="store_true",
                         help="standalone: try fast saved-route merges, then bounded Auto/Local "
                              "bridge repairs; save verified gains and exit (implies --splice-merge-only)")
    command.add_argument("--splice-merge-repair-at-end", dest="auto_splice_merge_repair_at_end",
                         modes=auto_modes, action="store_true",
                         help="run bounded bridge repairs after the final normal multi-splicer "
                              "merge pass (implies --splice-merge-bests)")
    command.add_argument("--splice-merge-repair-pairs", dest="auto_splice_merge_repair_pairs",
                         modes=auto_modes, type=parse_positive_int, default=48, metavar="N",
                         help="maximum independent source/suffix repair pairs per pass (default 48)")
    command.add_argument("--splice-merge-repair-from", "--splice-merge-repair-source", "--from",
                         dest="auto_splice_merge_repair_from", modes=auto_modes,
                         metavar="NAME",
                         help="only mutate a saved source stage (e.g. 527), "
                              "or 'current' for the positional input; direct grafts still run")
    command.add_argument("--splice-merge-repair-to", "--splice-merge-repair-destination", "--to",
                         dest="auto_splice_merge_repair_to", modes=auto_modes,
                         metavar="NAME",
                         help="only bridge to this later named stage (e.g. 599), "
                              "or 'completed' for a verified full-run suffix")
    command.add_argument("--merge-repair-at-frame", "--splice-merge-repair-at-frame", "--at",
                         dest="auto_splice_merge_repair_at_frame", modes=auto_modes,
                         type=parse_positive_int, metavar="FRAME", default=None,
                         help="centre bridge repair target ticks around this replay frame "
                              "(not a stage name); fails visibly if source cannot reach it; "
                              "only affects mutation-based repair")
    command.add_argument("--splice-merge-retime-gains", "--retime-gains",
                         dest="auto_splice_merge_retime_gains", modes=auto_modes,
                         action="store_true",
                         help="deterministically advance saved continuations by measured "
                              "earliest-arrival gains; default sweeps all saved gains; "
                              "--from/--to filter the sweep; standalone implies --merge")
    command.add_argument("--splice-merge-repair-window", dest="auto_splice_merge_repair_window",
                         modes=auto_modes, type=parse_positive_int, default=48, metavar="N",
                         help="editable bridge frames, independent of stage lookback (default 48)")
    command.add_argument("--splice-merge-repair-targets", dest="auto_splice_merge_repair_targets",
                         modes=auto_modes, type=parse_positive_int, default=2, metavar="N",
                         help="distinct physical suffix targets to try per pair (default 2)")
    command.add_argument("--splice-merge-repair-seams",
                         dest="auto_splice_merge_repair_seams",
                         modes=auto_modes, type=parse_positive_int, default=3, metavar="N",
                         help="distinct physical seam centres per selected source/suffix "
                              "pair (default 3; --at selects exactly one); each centre "
                              "gets the full repair-iterations budget")
    command.add_argument("--splice-merge-repair-sweep-iterations",
                         dest="auto_splice_merge_repair_sweep_iterations",
                         modes=auto_modes, type=parse_positive_int, default=2000, metavar="N",
                         help="per-worker proposals per target before moving to other repair "
                              "pairs (default 2000); repair-iterations remains the total "
                              "budget per target")
    command.add_argument("--splice-reference", dest="auto_splice_reference",
                         modes=auto_modes, type=Path, metavar="FILE",
                         help="completed same-level replay to use as a reference suffix "
                              "for verified merging of earlier gains")
    command.add_argument("--splice-each-best", dest="auto_splice_each_best",
                         modes=auto_modes, action="store_true",
                         help="also start every named splice from its own saved best checkpoint")
    command.add_argument("--register", modes=auto_modes, type=str, metavar="inputs|N",
                         help="save a persistent comparison replay from LTM inputs or inputsN; "
                              "exit without searching (does not change the best run)")
    command.add_argument("-l", "--ls-splice", "--ls-splices", dest="auto_ls_splice",
                         modes=auto_modes, action="store_true",
                         help="show saved named-splice checkpoint propagation summary and exit; "
                              "do not optimize, create or overwrite replay files")
    command.add_argument("--auto-splice-interactions", modes=auto_modes,
                         type=parse_splice_interactions,
                         default=("switch", "walljump", "landing"),
                         metavar="LIST", help="physics events, comma-separated; optional bounceblock (default switch,walljump,landing)")
    command.add_argument("--auto-splice-skip-probability", modes=auto_modes,
                         type=float, default=0.35, metavar="P",
                         help="probability of testing a route without each optional physics contact; never skip switches (default 0.35)")
    command.add_argument("--auto-splice-points", modes=auto_modes, type=int, default=5,
                         metavar="N", help="number of distinct random path waypoints per round; no extra control anchors (default 5)")
    command.add_argument("--auto-splice-frames-per-point", modes=auto_modes,
                         type=parse_positive_int, metavar="FRAMES",
                         help="derive waypoint count from current run length: approximately one per N frames, rounded half up; overrides --auto-splice-points")
    command.add_argument("--auto-splice-distance", modes=auto_modes, type=float,
                         metavar="PIXELS", help="sample every N pixels of travel instead of by count")
    command.add_argument("--auto-splice-radius", modes=auto_modes, type=float, default=16.0,
                         metavar="PIXELS", help="half-width/height of each waypoint rectangle (default 16)")
    command.add_argument("--auto-splice-lookback", modes=auto_modes, type=int, default=32,
                         metavar="N", help="seam matching and local mutation span; entire preceding waypoint interval is editable (default 32)")
    command.add_argument("--auto-splice-iterations", modes=auto_modes, type=int, default=400,
                         metavar="N", help="proposals per worker per waypoint search round (default 400)")
    command.add_argument("--auto-splice-repair-iterations", modes=auto_modes, type=int, default=250,
                         metavar="N", help="proposals per worker per continuation repair round (default 250)")
    command.add_argument("--auto-splice-rounds", modes=auto_modes, type=int, default=1,
                         metavar="N", help="fixed backend search rounds per waypoint (default 1); ignored when named-splice Auto/Local stagnation limits are set")
    command.add_argument("--splice-stagnation-rounds", "--auto-splice-stagnation-rounds",
                         dest="auto_splice_stagnation_rounds", modes=auto_modes,
                         type=int, default=0, metavar="N",
                         help="named multi-splicer: alternate Auto/Local until N consecutive cycles have no eligible stage improvement (0=legacy fixed rounds)")
    command.add_argument("--splice-live-save-best", dest="auto_splice_live_save_best",
                         modes=auto_modes, action="store_true",
                         help="verify and save each live stage improvement immediately "
                              "rather than throttle parent callbacks (costs CPU); "
                              "enabled by default for standalone Hybrid")
    command.add_argument("--splice-auto-stagnation-rounds", "--auto-splice-auto-stagnation-rounds",
                         dest="auto_splice_auto_stagnation_rounds", modes=auto_modes,
                         type=int, default=0, metavar="N",
                         help="Auto phase stops after N consecutive Auto backend rounds without an eligible improvement")
    command.add_argument("--splice-local-stagnation-rounds", "--auto-splice-local-stagnation-rounds",
                         dest="auto_splice_local_stagnation_rounds", modes=auto_modes,
                         type=int, default=0, metavar="N",
                         help="Local phase stops after N consecutive Local backend rounds without an eligible improvement")
    command.add_argument("--splice-speed", "--auto-splice-speed", dest="auto_splice_speed",
                         modes=auto_modes, choices=("vvfast", "very-fast", "vfast", "fast", "normal", "slow"),
                         help="vvfast=one input-only forward pass, stop at first worse/infeasible splice, no automatic merge/Global Auto; very-fast/vfast=exactly 1 complete cycle; fast=1, normal=3, slow=10 consecutive stagnant complete cycles (hybrid-cycles remains a hard cap)")
    command.add_argument("--splice-round-speeds", "--auto-splice-round-speeds",
                         dest="auto_splice_round_speeds", modes=auto_modes,
                         type=parse_splice_round_speeds, default=(), metavar="MODES",
                         help="comma-separated speed schedule for outer rounds, e.g. current,slow")
    command.add_argument("--auto-splice-repair-rounds", modes=auto_modes, type=int, default=1,
                         metavar="N", help="backend search rounds PER continuation repair (default 1)")
    command.add_argument("--auto-splice-repair-anchors", modes=auto_modes, type=int, default=2,
                         metavar="N", help="subsequent waypoints to repair after a splice (default 2)")
    command.add_argument("--auto-splice-frontier", modes=auto_modes, type=int,
                         default=3, metavar="N",
                         help="max partial routes carried across waypoint segments (default 3, 0 disables)")
    command.add_argument("--splice-save-frontier", "--auto-splice-save-frontier",
                         dest="auto_splice_save_frontier", modes=auto_modes,
                         type=parse_positive_int, default=64, metavar="N",
                         help="named splices: persist up to N stage routes independently of active frontier (default 64, maximum 256)")
    command.add_argument("--splice-waypoint-lookback", "--auto-splice-waypoint-lookback",
                         dest="auto_splice_waypoint_lookback", modes=auto_modes,
                         type=parse_positive_int, default=1, metavar="N",
                         help="random/complexity/physics: retain preceding N sampled "
                              "waypoint frontiers (default 1 preserves old behavior)")
    command.add_argument("--use-current-run", "--auto-splice-use-current-run",
                         dest="auto_splice_use_current_run", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=True,
                         help="named multi-splicer: include the input run as a search seed "
                              "(disable with --no-use-current-run; "
                              "the input remains a comparison baseline)")
    command.add_argument("--splice-adaptive-range-lookback", modes=auto_modes,
                         dest="auto_splice_adaptive_range_lookback", type=parse_positive_int,
                         default=50, metavar="FRAMES",
                         help="named multi-splicer only: extend an outdated editable start to the prior (or n-2) checkpoint minus N frames (default 50)")
    command.add_argument("--splice-section-warning-frames", modes=auto_modes,
                         dest="auto_splice_section_warning_frames", type=parse_positive_int,
                         default=300, metavar="FRAMES",
                         help="named multi-splicer only: warn red when a section or adapted window exceeds N frames (default 300)")
    command.add_argument("--splice-stage-lookback", "--auto-splice-stage-lookback",
                         dest="auto_splice_stage_lookback", modes=auto_modes,
                         type=parse_positive_int, default=2, metavar="N",
                         help="named multi-splicer: use up to N preceding stage frontiers as search seeds (default 2: n-1 and n-2)")
    command.add_argument("--auto-splice-exit-lookback", modes=auto_modes, type=int,
                         default=96, metavar="FRAMES",
                         help="minimum editable exit-approach horizon; overlaps nearby waypoints (default 96)")
    command.add_argument("--auto-splice-repair-searches", modes=auto_modes, type=int,
                         default=8, metavar="N",
                         help="maximum Local continuation repair searches per waypoint (default 8; 0 disables)")
    # Endpoint objectives share Local's native EndpointGoal and [goal] TOML.
    # Keep the existing completed-route speedrun/highscore CLI untouched.
    command.add_argument("--auto-velocity-frames", modes=auto_modes,
                         type=parse_required_jump_frames, metavar="START:END",
                         help="endpoint Auto: maximize/minimize velocity within this inclusive frame interval")
    command.add_argument("--auto-target-frame", "--target-frame", modes=auto_modes, type=parse_nonnegative_int,
                         metavar="FRAME", help="endpoint objective deadline/frame (defaults to replay's last input)")
    command.add_argument("--auto-target-region", "--target-region", modes=auto_modes, type=parse_target_region,
                         metavar="XMIN:XMAX,YMIN:YMAX", help="inclusive player-position constraint at the scored endpoint tick")
    command.add_argument("--auto-target-circle", "--target-circle", modes=auto_modes, type=parse_target_circle,
                         metavar="X,Y[,R]", help="earliest-arrival goal circle (radius defaults to 10)")
    command.add_argument("--auto-target-object", "--target-object", modes=auto_modes,
                         metavar="SELECTOR", help="min-distance, earliest-interaction, or earliest-detection object selector")
    command.add_argument("--auto-target-point", "--target-point", modes=auto_modes, type=parse_target_point,
                         metavar="X,Y", help="min-distance point")
    command.add_argument("--auto-arrival-start", "--arrival-start", modes=auto_modes, type=parse_nonnegative_int,
                         metavar="FRAME", help="first eligible earliest-goal frame")
    command.add_argument("--auto-secondary-objective", "--secondary-objective", modes=auto_modes,
                         choices=SECONDARY_OBJECTIVES, help="earliest goal velocity/position tie break")
    for _axis in ("x", "y", "vx", "vy"):
        command.add_argument("--auto-" + _axis + "-window", "--" + _axis + "-window", modes=auto_modes,
                             type=parse_axis_window, metavar="MIN:MAX",
                             help="inclusive endpoint constraint on " + _axis)
    command.add_argument("--auto-require-interaction", "--require-interaction", modes=auto_modes,
                         action="append", default=[], metavar="SELECTOR",
                         help="required persistent interaction at the endpoint (including trapdoor:INDEX or trapdoor:any)")
    command.add_argument("--auto-require-reference-interactions", "--require-reference-interactions", modes=auto_modes,
                         action="store_true", help="require the source's persistent interactions at target-frame")
    command.add_argument("--auto-avoid-interaction", "--avoid-interaction",
                         "--auto-require-no-interaction", "--require-no-interaction", modes=auto_modes,
                         action="append", default=[], metavar="SELECTOR",
                         help="forbidden persistent interaction at the endpoint (also --require-no-interaction)")
    command.add_argument("--auto-require-region", "--require-region", modes=auto_modes,
                         type=parse_target_region, metavar="XMIN:XMAX,YMIN:YMAX",
                         help="require the player to visit this inclusive rectangle")
    command.add_argument("--auto-require-region-frames", "--require-region-frames", modes=auto_modes,
                         type=parse_required_jump_frames, metavar="START:END",
                         help="inclusive interval to visit required region (default 0:target-frame)")
    command.add_argument("--auto-require-jump-region", "--require-jump-region", modes=auto_modes,
                         type=parse_target_region, metavar="XMIN:XMAX,YMIN:YMAX",
                         help="require a jump originating within this region")
    command.add_argument("--auto-require-jump-frames", "--require-jump-frames", modes=auto_modes,
                         type=parse_required_jump_frames, metavar="START:END",
                         help="eligible actual jump frames")
    command.add_argument("--auto-require-jumps", "--require-jumps", modes=auto_modes,
                         action="append", type=parse_required_jump_spec, default=[],
                         metavar="REGION@START:END", help="repeatable required actual jump (also TOML require-jumps list)")
    command.add_argument("--auto-require-drone-detection", "--require-drone-detection", modes=auto_modes,
                         action="append", default=[], metavar="drone:INDEX[@START:END]",
                         help="require drone acquisition (repeatable, optional individual interval)")
    command.add_argument("--auto-require-floorguard-detection", "--require-floorguard-detection", modes=auto_modes,
                         action="append", default=[], metavar="floorguard:INDEX",
                         help="require a floor guard to start chasing the player (repeatable)")
    command.add_argument("--auto-require-floorguard-detection-frames", "--require-floorguard-detection-frames", modes=auto_modes,
                         type=parse_floorguard_detection_frames, metavar="START:END",
                         help="inclusive interval for floorguard detection (default 0:target-frame)")
    command.add_argument("--auto-survive-after-goal", "--survive-after-goal", modes=auto_modes,
                         dest="auto_survive_after_goal", type=parse_nonnegative_int, default=0,
                         metavar="N", help="endpoint goal: reject replay if player dies in next N frames after objective")
    command.add_argument("--auto-require-drone-detection-frames", "--require-drone-detection-frames", modes=auto_modes,
                         type=parse_drone_detection_frames, metavar="START:END",
                         help="inclusive detection interval for all required drones")
    command.add_argument("--auto-no-drone-detection", "--no-drone-detection", modes=auto_modes,
                         action="append", default=[], metavar="drone:INDEX",
                         help="forbid the named drone from detecting the player in the chosen interval (repeatable)")
    command.add_argument("--auto-no-drone-detection-frames", "--no-drone-detection-frames", modes=auto_modes,
                         type=parse_drone_detection_frames, metavar="START:END",
                         help="inclusive interval during which selected drones must not detect the player")
    command.add_argument("--auto-completion-policy", modes=auto_modes,
                         choices=("checkpoint", "complete"), default="checkpoint",
                         help="endpoint search: allow a partial route or require a full verified finish")
    command.add_argument("--auto-mutation-span", modes=auto_modes, type=int,
                         default=24, help="maximum endpoint macro edit span")
    command.add_argument("--auto-mutations", "--splice-mutations", dest="auto_mutations",
                         modes=auto_modes, type=parse_auto_mutations, default="low",
                         metavar="PRESET|NAMES",
                         help="Auto route-scale operators: low (default), medium, high, "
                              "or comma-separated operator names; TOML arrays accepted")
    # Backward compatibility for existing TOMLs. Endpoint Auto always runs the
    # hybrid algorithm; the former legacy beam is no longer selectable.
    command.add_argument("--auto-endpoint-strategy", modes=auto_modes,
                         choices=("hybrid",), default="hybrid",
                         help=argparse.SUPPRESS)
    command.add_argument("--auto-endpoint-auto-mutation-share", modes=auto_modes,
                         type=float, default=0.5,
                         help="share of endpoint Hybrid proposals using Auto mutations "
                              "(0=Local only, 1=Auto only; default 0.5)")
    command.add_argument("--auto-progressive-refinement", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=True,
                         help="interleave Hybrid Auto exploration with persistent Local refinement "
                              "(disable to restore the previous Hybrid search)")
    command.add_argument("--auto-refinement-share", modes=auto_modes,
                         type=float, default=0.25,
                         help="initial fraction of Auto endpoint proposals reserved for Local "
                              "refinement (default 0.25)")
    command.add_argument("--auto-adaptive-refinement", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=True,
                         help="adapt the exploration/refinement split on verified gains")
    command.add_argument("--auto-refinement-cycle", modes=auto_modes,
                         type=int, default=128,
                         help="proposal slots per interleaved refinement cycle (default 128)")
    command.add_argument("--auto-refinement-polish", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=True,
                         help="use budgeted single-frame sweeps around each verified new best "
                              "(default enabled; --no-auto-refinement-polish disables)")
    command.add_argument("--auto-refinement-chain-steps", modes=auto_modes,
                         type=int, default=32,
                         help="bounded Local-style multi-frame probes per promising mutation, "
                              "spent in existing Local proposal slots (0 disables; default 32)")
    command.add_argument("--auto-shared-refinement-proposals", modes=auto_modes,
                         type=int, default=0,
                         help="additional post-search worker proposals using a best result "
                              "shared during the same round (0 disables; original budget intact)")
    command.add_argument("--auto-performance-stats", modes=auto_modes,
                         action=argparse.BooleanOptionalAction, default=False,
                         help="log per-worker duplicates, packing, survivor fast-path and timings")
    command.add_argument("--auto-endpoint-repair-steps", modes=auto_modes, type=int,
                         default=32, help="maximum goal-guided repair proposals per mutation (shared budget)")
    command.add_argument("--auto-endpoint-repair-lookback", modes=auto_modes, type=int,
                         default=40, help="frames to search around mutations, deaths and required jumps")
    command.add_argument(
        "--auto-require-reference-gold",
        modes=auto_modes,
        action="store_true",
        help=(
            "highscore mode hard constraint requiring every gold collected by "
            "the verified source replay to remain collected"
        ),
    )
    command.add_argument(
        "--auto-max-extra-ticks",
        modes=auto_modes,
        type=int,
        metavar="N",
        help=(
            "highscore mode editable search time after the source finish; "
            f"defaults to up to {GOLD_BONUS_TICKS} (one gold's timer value, "
            "or zero when the source already has every gold); "
            "speedrun mode uses 0"
        ),
    )
    command.add_argument(
        "--auto-repair-window",
        "--auto-window",
        modes=auto_modes,
        dest="auto_repair_window",
        type=int,
        default=6,
        metavar="N",
        help="auto mode consecutive direction frames in a bounded repair (default: 6)",
    )
    command.add_argument(
        "--auto-repair-lookback",
        modes=auto_modes,
        type=int,
        default=192,
        metavar="N",
        help=(
            "auto mode maximum history considered by sparse direction and "
            "+/-1 jump-boundary repair (default: 192)"
        ),
    )
    command.add_argument(
        "--auto-lookahead",
        modes=auto_modes,
        type=int,
        default=3,
        metavar="N",
        help="auto mode repair scoring lookahead in frames (default: 3)",
    )
    command.add_argument(
        "--auto-max-alignment",
        "--auto-alignment",
        modes=auto_modes,
        dest="auto_max_alignment",
        type=int,
        default=3,
        metavar="N",
        help="auto mode maximum future reference offset searched (default: 3)",
    )
    command.add_argument(
        "--auto-no-deterministic",
        modes=auto_modes,
        dest="auto_deterministic",
        action="store_false",
        default=True,
        help=(
            "skip the structured retime/pulse/jump bootstrap and start directly "
            "with the stochastic beam"
        ),
    )
    command.add_argument(
        "--auto-repair-local-steps",
        modes=auto_modes,
        type=int,
        default=1_000,
        metavar="N",
        help=(
            "fresh local-simulation ceiling for every admitted repair; there "
            "is no global repair-count limit; jump lookback, direction search, "
            "and all-input fallback share this budget; 0 makes it unlimited "
            "(default: 1000)"
        ),
    )
    command.add_argument(
        "--auto-repair-beam-width",
        modes=auto_modes,
        type=int,
        default=0,
        metavar="N",
        help="use native reward-guided repair beam of width N; 0 keeps DFS (default: 0)",
    )
    command.add_argument(
        "--auto-repair-cache-entries", modes=auto_modes,
        type=int, default=0, metavar="N",
        help="memoize up to N completed identical native repairs per worker (0 disables; max 64)",
    )
    command.add_argument(
        "--auto-adaptive-repair-windows", modes=auto_modes,
        action="store_true",
        help="try short local repair horizons before longer ones with one shared tick budget",
    )
    command.add_argument(
        "--auto-repair-search-order",
        modes=auto_modes,
        choices=AUTO_REPAIR_SEARCH_ORDERS,
        default=AUTO_REPAIR_SEARCH_ORDER_RANDOM,
        help=(
            "local repair traversal: random uses reproducible independent "
            "seeded branch orders; fixed restores the v2.12.5 branch order; "
            "the jump-vs-direction primary order is seed-derived in both modes "
            "(default: random)"
        ),
    )
    command.add_argument(
        "--auto-frame-ahead-repair-multiplier",
        modes=auto_modes,
        type=int,
        default=10,
        metavar="N",
        help=(
            "multiply both per-repair and per-campaign local-step allowances "
            "after a measured positive trajectory offset is seen in that repair "
            "campaign; 1 disables the bonus and a base allowance of 0 remains "
            "unlimited (default: 10)"
        ),
    )
    command.add_argument(
        "--auto-campaign-local-steps",
        modes=auto_modes,
        type=int,
        default=10_000,
        metavar="N",
        help=(
            "soft local-simulation ceiling per repair campaign, checked "
            "between attempts; frame-ahead campaigns multiply this by "
            "--auto-frame-ahead-repair-multiplier; 0 disables it "
            "(default: 10000)"
        ),
    )
    command.add_argument(
        "--auto-beam-repair-revisit-limit",
        modes=auto_modes,
        type=parse_positive_int,
        default=2,
        metavar="N",
        help=(
            "maximum visits to the same eight-frame failure region in one "
            "beam repair campaign before that campaign stops (default: 2)"
        ),
    )
    command.add_argument(
        "--auto-splice-repair-revisit-limit",
        modes=auto_modes,
        type=parse_positive_int,
        default=3,
        metavar="N",
        help=(
            "maximum visits to the same eight-frame failure region in one "
            "splice repair campaign before that campaign stops (default: 3)"
        ),
    )
    command.add_argument(
        "--auto-splice-plans-per-pair",
        modes=auto_modes,
        type=parse_positive_int,
        default=2,
        metavar="N",
        help=(
            "maximum ranked sectional splice plans attempted for each "
            "ordered recipient/donor pair; larger values can expose lower-"
            "ranked productive splices but increase repair work (default: 2)"
        ),
    )
    command.add_argument(
        "--auto-auxiliary-beam-seeds",
        modes=auto_modes,
        type=parse_nonnegative_int,
        default=1,
        metavar="N",
        help=(
            "maximum promising rejected splice-repair candidates seeded "
            "into one next-round child beam per surviving recipient; "
            "includes normal corridors and junctions; 0 disables "
            "(default: 1)"
        ),
    )
    command.add_argument(
        "--auto-cheap-pulses",
        modes=auto_modes,
        type=int,
        default=96,
        metavar="N",
        help=(
            "auto mode budget for the deterministic one-frame horizontal "
            "pre-sweep (default: 96)"
        ),
    )
    command.add_argument(
        "--auto-position-tolerance",
        modes=auto_modes,
        type=float,
        default=3.0,
        metavar="D",
        help="auto mode trajectory-alignment position tolerance (default: 3)",
    )
    command.add_argument(
        "--auto-velocity-tolerance",
        modes=auto_modes,
        type=float,
        default=0.75,
        metavar="D",
        help="auto mode trajectory-alignment velocity tolerance (default: 0.75)",
    )
    command.add_argument(
        "--auto-match-tolerance",
        modes=auto_modes,
        type=float,
        metavar="D",
        help=(
            "compatibility form of the integrated v2.8 weighted tolerance; "
            "maps D to position sqrt(D) and velocity sqrt(D)/2"
        ),
    )
    command.add_argument(
        "--auto-postroll",
        modes=auto_modes,
        type=int,
        default=1,
        metavar="N",
        help=(
            "compatibility option; Auto requires exactly one neutral sentinel "
            "after the encoded replay (default: 1)"
        ),
    )
    command.add_argument(
        "--auto-no-all-input-repair",
        modes=auto_modes,
        dest="auto_all_input_repair",
        action="store_false",
        default=True,
        help="disable the third-stage bounded all-input repair fallback",
    )
    command.add_argument(
        "--target-frame", modes=fixed_frame_modes, type=int
    )
    command.add_argument(
        "--range",
        modes=local_modes,
        dest="frame_range",
        metavar="START:END[,START:END...]",
        help=(
            "one or more inclusive mutable ranges; delimit CLI intervals with "
            "commas or use a TOML string array (default: complete target range)"
        ),
    )
    command.add_argument(
        "--range",
        modes=auto_modes,
        dest="frame_range",
        metavar="START:END",
        help=(
            "inclusive mutation seam/start range; suffixes may alter later "
            "frames; omit END to follow each current verified replay/search "
            "workspace (default: complete verified replay)"
        ),
    )
    command.add_argument(
        "--range",
        modes=jump_pattern_modes,
        dest="frame_range",
        metavar="START:END",
        help="inclusive mutable jump-pattern range (default: complete target range)",
    )
    command.add_argument(
        "--objective",
        modes=jump_pattern_modes,
        choices=("max-x", "min-x", "max-y", "min-y", "min-distance"),
        default="max-x",
    )
    command.add_argument(
        "--objective", modes=local_modes,
        choices=("max-x", "min-x", "max-y", "min-y", "min-distance", "earliest-arrival", "earliest-interaction", "earliest-detection", *sorted(VELOCITY_OBJECTIVES)),
        default="max-x",
    )
    command.add_argument(
        "--search", modes=local_modes, choices=("windows", "population"),
        default="windows", help="local search strategy (default: windows)",
    )
    command.add_argument(
        "--dead-end", modes=local_modes, action="store_true", default=False,
        help="named splice only: show pending checkpoint gains without yellow highlighting; "
             "does not disable search, saved seeds, or propagation",
    )
    command.add_argument(
        "--local-beam-width", "--beam-width", modes=local_modes,
        dest="local_beam_width", type=int, default=0, metavar="N",
        help="windows only: native reward-guided beam width; 0 uses original DFS (default: 0)",
    )
    command.add_argument(
        "--local-search-cache-entries", "--search-cache-entries", modes=local_modes,
        dest="local_search_cache_entries", type=int, default=0, metavar="N",
        help="windows only: cache up to N identical complete native searches per run (0 disables, max 64)",
    )
    command.add_argument(
        "--local-adaptive-windows", "--adaptive-windows", modes=local_modes,
        dest="local_adaptive_windows", action="store_true",
        help="windows only: search short trailing subsets before each full window with a shared tick budget",
    )
    command.add_argument(
        "--local-search-ticks", modes=local_modes, type=int, default=0, metavar="N",
        help="windows only: native simulation ceiling per window; 0 is unlimited unless adaptive (default: 20000)",
    )
    for option, default, help_text in (
        ("iterations", 10000, "proposal budget per worker per population round"),
        ("beam", 32, "maximum retained population candidates"),
        ("rounds", 1, "population rounds; explicit positive count disables default stagnation stopping"),
        ("stagnation-rounds", 20, "stop after this many rounds without primary or configured secondary objective gain; 0 disables; explicitly setting it restores early stopping with --rounds"),
        ("repair-steps", 64, "goal-aware repair proposals per selected failed candidate; 0 disables"),
        ("repair-lookback", 32, "maximum repair lookback, clipped to editable ranges"),
        ("mutation-span", 32, "maximum pulse or bounded section length"),
        ("top-results", 1, "number of diverse feasible output replays, best first"),
    ):
        command.add_argument("--" + option, modes=local_modes, type=int, default=default,
                             metavar="N", help=f"population only: {help_text} (default: {default})")
    command.add_argument("--stage-lookback", "--lookback", modes=local_modes,
                         dest="stage_lookback", type=parse_positive_int, default=None,
                         metavar="N",
                         help="only in a named multi-splicer [local] stage file: "
                              "use up to N previous stage frontiers as seeds")
    command.add_argument("--checkpoint", modes=local_modes, type=Path, metavar="FILE",
                         help="population only: save campaign state at completed round boundaries")
    command.add_argument("--resume", modes=local_modes, action="store_true",
                         help="population only: resume --checkpoint after validating seed, level and goal")
    command.add_argument("--velocity-frames", modes=local_modes,
                         type=parse_required_jump_frames, metavar="START:END",
                         help="population only: choose best primary velocity within this inclusive interval (default: target frame)")
    command.add_argument("--vx-window", modes=local_modes, type=parse_axis_window,
                         metavar="MIN:MAX", help="inclusive endpoint horizontal velocity bounds (windows and population)")
    command.add_argument("--vy-window", modes=local_modes, type=parse_axis_window,
                         metavar="MIN:MAX", help="inclusive endpoint vertical velocity bounds (windows and population)")
    command.add_argument("--target-region", modes=local_modes, type=parse_target_region,
                         metavar="XMIN:XMAX,YMIN:YMAX", help="population: inclusive player-position constraint at the scored endpoint tick")
    command.add_argument("--target-circle", modes=local_modes, type=parse_target_circle,
                         metavar="X,Y[,R]", help="earliest-arrival population goal: circle (default radius 10)")
    command.add_argument("--require-region", modes=local_modes, type=parse_target_region,
                         metavar="XMIN:XMAX,YMIN:YMAX",
                         help="population only: player must visit this rectangle within the required interval")
    command.add_argument("--require-region-frames", modes=local_modes, type=parse_required_jump_frames,
                         metavar="START:END", help="population only: inclusive visit interval")
    command.add_argument("--require-jump-region", modes=local_modes, type=parse_target_region,
                         metavar="XMIN:XMAX,YMIN:YMAX",
                         help="population only: require an actual jump originating inside this inclusive rectangle")
    command.add_argument("--require-jump-frames", modes=local_modes, type=parse_required_jump_frames,
                         metavar="START:END",
                         help="population only: inclusive jump interval (default: first editable frame through target-frame)")
    command.add_argument("--require-jumps", modes=local_modes, action="append",
                         type=parse_required_jump_spec, default=[], metavar="REGION@START:END",
                         help="population only: repeatable actual jump constraints (also TOML require-jumps list)")
    command.add_argument("--require-drone-detection", modes=local_modes,
                         action="append", default=[], metavar="drone:INDEX[@START:END]",
                         help="population only: require drone acquisition (repeatable, optional individual interval)")
    command.add_argument("--require-floorguard-detection", modes=local_modes,
                         action="append", default=[], metavar="floorguard:INDEX",
                         help="population only: require floor guard to start chasing (repeatable)")
    command.add_argument("--require-floorguard-detection-frames", modes=local_modes,
                         type=parse_floorguard_detection_frames, metavar="START:END",
                         help="population only: inclusive floorguard detection interval")
    command.add_argument("--survive-after-goal", modes=local_modes,
                         type=parse_nonnegative_int, default=0, metavar="N",
                         help="population only: require survival for N frames after the objective")
    command.add_argument("--require-drone-detection-frames", modes=local_modes,
                         type=parse_drone_detection_frames, metavar="START:END",
                         help="population only: inclusive required detection interval")
    command.add_argument("--no-drone-detection", modes=local_modes,
                         action="append", default=[], metavar="drone:INDEX",
                         help="population only: forbid selected drone detection (repeatable)")
    command.add_argument("--no-drone-detection-frames", modes=local_modes,
                         type=parse_drone_detection_frames, metavar="START:END",
                         help="population only: inclusive interval without detection")
    command.add_argument("--arrival-start", modes=local_modes, type=parse_nonnegative_int,
                         metavar="FRAME", help="first eligible arrival, interaction, or detection frame (default: first editable frame)")
    command.add_argument("--secondary-objective", modes=local_modes,
                         choices=SECONDARY_OBJECTIVES, default=None,
                         help="earliest-arrival/earliest-interaction/earliest-detection population only: tie-break at equal endpoint frames; min-exit-distance requires an exit-door earliest-interaction goal (default: none)")
    command.add_argument(
        "--target-object",
        modes=fixed_frame_modes,
        metavar="SELECTOR",
        help=(
            "min-distance anchor, earliest-interaction object, or earliest-detection thwump: TYPE, TYPE:INDEX, "
            "TYPE:INDEX.ANCHOR or TYPE:any; exits support .door/.switch; "
            "interaction targets support gold, switches, locked doors, trapdoors and exit completion"
        ),
    )
    command.add_argument(
        "--target-point",
        modes=fixed_frame_modes,
        type=parse_target_point,
        metavar="X,Y",
        help="min-distance target as an explicit point rather than a level object",
    )
    command.add_argument(
        "--list-objects",
        action="store_true",
        help=(
            "list stable target-object selectors and supported local required/"
            "forbidden interaction selectors in the level, then exit"
        ),
    )
    command.add_argument(
        "--require-interaction",
        modes=local_modes,
        action="append",
        default=[],
        metavar="SELECTOR",
        help=(
            "local mode hard route-state requirement; repeatable selectors support "
            "gold:INDEX, gold:any, switch:INDEX, switch:any, "
            "exit:INDEX.switch, locked testdoor:INDEX, testdoor:any, "
            "trapdoor:INDEX, and trapdoor:any"
        ),
    )
    command.add_argument(
        "--require-reference-interactions",
        modes=local_modes,
        action="store_true",
        help=(
            "local mode: require every exact gold, exit switch, and locked-door "
            "switch interaction made by the post-retime reference replay through "
            "--target-frame"
        ),
    )
    command.add_argument(
        "--avoid-interaction", "--require-no-interaction",
        modes=local_modes,
        action="append",
        default=[],
        metavar="SELECTOR",
        help=(
            "local mode hard prohibition (--require-no-interaction alias); repeatable selectors support gold:INDEX, "
            "gold:any, switch:INDEX, switch:any, exit:INDEX.switch, persistent "
            "testdoor:INDEX/testdoor:any, and trapdoor:TESTDOOR_INDEX/"
            "trapdoor:any; :any forbids every matching object"
        ),
    )
    command.add_argument(
        "--window",
        modes=local_modes,
        type=int,
        default=4,
        help=(
            "number of mutable frames searched together; consecutive by default, "
            "or selected sparsely on sparse/mixed passes"
        ),
    )
    command.add_argument(
        "--window-shape",
        modes=local_modes,
        choices=("contiguous", "sparse", "mixed"),
        default="contiguous",
        help=(
            "local mode frame-set shape: contiguous = ordinary consecutive "
            "windows; sparse = randomly select --window mutable frames while "
            "intervening replay frames stay fixed; mixed = alternate sparse then "
            "contiguous on successive passes (default: contiguous)"
        ),
    )
    command.add_argument(
        "--window-span",
        modes=local_modes,
        type=int,
        metavar="N",
        help=(
            "sparse and mixed shapes: maximum inclusive span containing the "
            "selected frames on sparse passes; must be at least --window "
            "(default: full mutable range)"
        ),
    )
    command.add_argument(
        "--windows-per-pass",
        modes=local_modes,
        type=int,
        metavar="N",
        help=(
            "sparse and mixed shapes: distinct random frame sets sampled on each "
            "sparse pass; defaults to the number of ordinary contiguous windows"
        ),
    )
    command.add_argument(
        "--local-inputs",
        modes=local_modes,
        choices=("all", "direction"),
        default="all",
        help=(
            "local mode input alphabet: all = L/N/R crossed with jump held/released "
            "using default inactive-jump DFS pruning; direction = vary only L/N/R and preserve "
            "the replay's jump-held sequence (default: all)"
        ),
    )
    command.add_argument(
        "--jump-start-mutation",
        modes=local_modes,
        type=int,
        default=0,
        metavar="X",
        help=(
            "direction-only local random/mixed search: independently mutate each "
            "complete in-range jump pulse start by an integer in [-X,+X] on every "
            "random restart; 0 is included (default: 0)"
        ),
    )
    command.add_argument(
        "--jump-length-mutation",
        modes=local_modes,
        type=int,
        default=0,
        metavar="Y",
        help=(
            "direction-only local random/mixed search: independently mutate each "
            "complete in-range jump hold length by an integer in [-Y,+Y] on every "
            "random restart; length remains >=1 and 0 is included (default: 0)"
        ),
    )
    command.add_argument(
        "--immutable-jumps",
        modes=local_modes,
        type=parse_immutable_jumps,
        default=(),
        metavar="F[:PROPERTY],...",
        help=(
            "direction-only local jump mutation: comma-separated source jump "
            "starts with optional :start, :length, or :both; bare frames default "
            "to :both (example: 42,73:start,105:length)"
        ),
    )
    command.add_argument(
        "--physics-prune",
        modes=local_modes,
        action="store_true",
        help=(
            "direction-only local mode: enable optional horizontal kinematic "
            "branch-and-bound; assumes no future object/collision-derived "
            "horizontal boosts"
        ),
    )
    command.add_argument("--passes", modes=local_modes, type=int, default=2)
    command.add_argument(
        "--window-order",
        modes=local_modes,
        choices=("forward", "reverse", "random", "mixed"),
        default="forward",
        help=(
            "local mode window traversal: forward/reverse order by temporal centre; "
            "random uses independent shuffled restarts; mixed compares one forward, "
            "one reverse and the requested random restarts (default: forward)"
        ),
    )
    command.add_argument(
        "--restarts",
        modes=local_modes,
        type=int,
        default=10,
        help=(
            "local random/mixed window order: number of independent randomized "
            "runs; direction-only jump mutation is re-sampled for every random "
            "restart (default: 10)"
        ),
    )
    command.add_argument(
        "--seed",
        modes=auto_and_local_modes,
        type=parse_seed,
        metavar="N|random",
        help=(
            "reproducible random seed for auto mode, local sparse/mixed sampling, "
            "random/mixed window order, direction-only jump mutation, and Auto's "
            "randomized local repair traversal; auto and local population accept 'random' to "
            "choose and print a fresh 64-bit seed once per run, otherwise auto "
            "defaults to 0; window search generates and prints one when needed"
        ),
    )
    command.add_argument(
        "--minimum-improvement",
        modes=local_modes,
        type=float,
        default=0.0,
    )
    command.add_argument(
        "--python-resimulate",
        modes=fixed_frame_modes,
        action="store_true",
        help=(
            "debugging only: re-simulate returned native Local or jump-pattern "
            "results with the Python reference emulator and require exact parity; "
            "disabled by default"
        ),
    )
    command.add_argument(
        "--jumps",
        modes=jump_pattern_modes,
        type=parse_jump_count_range,
        default=(2, 3),
        metavar="MIN:MAX",
        help=(
            "jump-pattern mode: successful Player.jump() count to search; "
            "a single integer requests exactly that many (default: 2:3)"
        ),
    )
    command.add_argument(
        "--jump-length",
        modes=jump_pattern_modes,
        type=parse_jump_length_range,
        default=(1, None),
        metavar="MIN:MAX",
        help=(
            "jump-pattern mode: inclusive held-jump length range in frames; "
            "omit MAX for the longest pulse that fits (default: 1:)"
        ),
    )
    command.add_argument(
        "--minimum-gap",
        modes=jump_pattern_modes,
        type=int,
        default=1,
        help=(
            "jump-pattern mode: minimum released frames between pulses "
            "(default: 1)"
        ),
    )
    command.add_argument(
        "--top-results",
        modes=jump_pattern_modes,
        type=int,
        default=10,
        help="jump-pattern mode: number of ranked feasible patterns to retain",
    )
    command.add_argument(
        "--workers",
        type=parse_worker_count,
        default=0,
        metavar="N|auto",
        help=(
            "mode-aware parallelism: auto and local use worker processes for "
            "independent searches or trajectories; multi-splicer direct grafts "
            "also use CPU processes without increasing search proposal budgets; "
            "jump-pattern uses native C shards in worker threads; auto selects "
            "up to 8 available CPUs for merges, and 1 forces serial (default: auto)"
        ),
    )
    command.add_argument(
        "--fixed-jump-frames",
        modes=jump_pattern_modes,
        type=parse_frame_list,
        default=(),
        metavar="F1,F2,...",
        help=(
            "jump-pattern mode: comma-separated source replay jump-start frames "
            "whose start timing is fixed while hold length remains searchable"
        ),
    )
    command.add_argument(
        "--x-window",
        modes=fixed_frame_modes,
        type=parse_axis_window,
        metavar="MIN:MAX",
        help=(
            "inclusive permitted x range at the target frame; normally used "
            "with a max-y or min-y objective (one endpoint may be omitted)"
        ),
    )
    command.add_argument(
        "--y-window",
        modes=fixed_frame_modes,
        type=parse_axis_window,
        metavar="MIN:MAX",
        help=(
            "inclusive permitted y range at the target frame; normally used "
            "with a max-x or min-x objective (one endpoint may be omitted)"
        ),
    )
    command.add_argument(
        "-o",
        "--output",
        type=Path,
        help=(
            "same-format main output: combined text for text input or an .ltm "
            "movie for .ltm input"
        ),
    )
    command.add_argument(
        "--config",
        type=Path,
        help=(
            "TOML defaults file; repeat --config to layer files left-to-right "
            "(later values win); command-line options override all files"
        ),
    )
    command.add_argument(
        "--splice-config",
        modes=auto_modes,
        type=Path,
        metavar="MULTI_SPLICER.toml",
        help=(
            "additional named multi-splicer TOML applied after --config "
            "(use [multi-splicer] for splice-files and per-run overrides; "
            "old [auto] splice files are also supported); CLI flags win"
        ),
    )
    command.add_argument(
        "--goal-config",
        modes=auto_modes,
        type=Path,
        metavar="LOCAL_SPLICE.toml",
        help=(
            "Auto endpoint goal from an unchanged [local] splice TOML; "
            "only goal, range and enemy-simulation keys are imported, "
            "overriding --config defaults but not explicit CLI switches"
        ),
    )
    command.add_argument(
        "--replay-output",
        type=Path,
        help="optional file receiving only the packed replay string",
    )
    enemy_group = command.add_mutually_exclusive_group()
    enemy_group.add_argument(
        "--simulate-enemies",
        dest="simulate_enemies",
        action="store_true",
        default=None,
        help=(
            "enable supported enemy simulation (currently floorguards, zap, laser and "
            "chaingun drones, homing launchers and gauss turrets); enabled by "
            "default in auto and local population; disabled in local windows and jump-pattern"
        ),
    )
    enemy_group.add_argument(
        "--no-simulate-enemies",
        dest="simulate_enemies",
        action="store_false",
        default=None,
        help="disable supported enemy simulation (overrides the auto-mode default)",
    )
    from nv14_dump import add_player_dump_arguments

    dump_parser = subparsers.add_parser(
        "dump-player", help="dump native player/visual state to CSV",
        description="Write one post-tick player/visual CSV row through completion, death, or input end.",
    )
    add_player_dump_arguments(dump_parser)
    command_parsers["dump-player"] = dump_parser
    from nv14_video import add_video_arguments

    video_parser = subparsers.add_parser(
        "encode-video", help="render a native replay to a silent MP4 (optional Pillow + FFmpeg)",
        description="Render the level, animated ninja and live native objects through completion, death, or input end.",
    )
    add_video_arguments(video_parser)
    command_parsers["encode-video"] = video_parser
    return parser


def _ranked_output_path(path: Path, rank: int) -> Path:
    return path if rank == 1 else path.with_name(f"{path.stem}.rank{rank:02d}{path.suffix}")



def _user_splice_output_paths(
    stage_names: Sequence[str],
    output_path: Path,
    replay_output_path: Path | None,
    *,
    protected_paths: Sequence[tuple[str, Path | None]] = (),
) -> dict[str, tuple[Path, Path | None]]:
    """Separate trial checkpoints beside final output, one per named splice.

    Names may explicitly include .txt/.toml, but the output label always uses
    the filename's stem. Detect collisions before running any searches, so a
    stage checkpoint cannot overwrite the input, config, or main result.
    """
    # When --replay-output is not specified, keep the LTM movie AND a TXT
    # companion for each temporary checkpoint; don't alter final output.
    if replay_output_path is None and output_path.suffix.lower() == ".ltm":
        replay_output_path = output_path.with_suffix(".txt")
    destinations: dict[str, tuple[Path, Path | None]] = {}
    occupied: list[tuple[str, Path | None]] = [
        ("final output", output_path),
        ("final replay output", replay_output_path),
        *protected_paths,
    ]
    for name in stage_names:
        label = Path(name).stem if Path(name).suffix.lower() in (".txt", ".toml") else name
        if not label or label in (".", "..") or "/" in label or "\\" in label:
            raise ValueError(f"invalid named splice output label: {name!r}")
        main_path = output_path.with_name(f"{output_path.stem}_{label}{output_path.suffix}")
        replay_path = (replay_output_path.with_name(
            f"{replay_output_path.stem}_{label}{replay_output_path.suffix}")
            if replay_output_path is not None else None)
        for title, candidate in ((f"splice {name!r} output", main_path),
                                 (f"splice {name!r} replay output", replay_path)):
            if candidate is None:
                continue
            if candidate.exists() and candidate.is_dir():
                raise ValueError(f"{title} must be a file: {candidate}")
            for other_title, other_path in occupied:
                if other_path is not None and _paths_alias(candidate, other_path):
                    raise ValueError(f"{title} and {other_title} must be different files: {candidate}")
            occupied.append((title, candidate))
        destinations[name] = main_path, replay_path
    return destinations


def _atomic_write_binary(path: Path, data: bytes) -> None:
    """Atomically copy an already-serialized LTM to an alias checkpoint."""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.",
                                         suffix=".tmp", delete=False) as file:
            temp = Path(file.name)
            file.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _user_splice_alias_ltm_path(
    output_path: Path, replay_output_path: Path | None, name: str,
) -> Path | None:
    """An LTM named like the TXT companion, in addition to optim_STAGE.ltm."""
    if output_path.suffix.lower() != ".ltm" or replay_output_path is None:
        return None
    label = Path(name).stem if Path(name).suffix.lower() in (".txt", ".toml") else name
    alias = replay_output_path.with_name(f"{replay_output_path.stem}_{label}.ltm")
    primary = output_path.with_name(f"{output_path.stem}_{label}.ltm")
    return None if _paths_alias(alias, primary) else alias


def _user_splice_frontier_path(main_path: Path) -> Path:
    """Compact, atomic sidecar beside the existing best-stage checkpoint."""
    return main_path.with_suffix(".frontier.json")


def _user_splice_frontier_identity(level: Level, stage) -> dict[str, object]:
    enabled = level.simulate_enemies if stage.simulate_enemies is None else stage.simulate_enemies
    return {
        "version": 1,
        "level_sha256": hashlib.sha256(
            (level.source_level_string or "").encode("utf-8")).hexdigest(),
        "stage": stage.name,
        "range": [stage.start, stage.end],
        "goal": repr(stage.goal),
        "simulate_enemies": enabled,
    }


def _load_user_splice_frontiers(
    level: Level, stages, stage_outputs: Mapping[str, tuple[Path, Path | None]],
    *, level_identifier: str | None = None,
) -> dict[str, tuple[tuple[InputFrame, ...], ...]]:
    """Restore only matching stage/level populations, never trust raw scores."""
    prefix = f"{level_identifier} " if level_identifier else ""
    restored = {}
    for stage in stages:
        path = _user_splice_frontier_path(stage_outputs[stage.name][0])
        if not path.exists():
            continue
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("frontier checkpoint exceeds 16 MiB")
            document = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(document, dict) or document.get("version") != 1:
                raise ValueError("unknown frontier checkpoint format")
            expected = _user_splice_frontier_identity(level, stage)
            if any(document.get(key) != value for key, value in expected.items()):
                print(f"[{time.strftime('%H:%M:%S')}] {prefix}[auto:user-splice:resume] {stage.name!r}: "
                      "skipped frontier for changed level or splice settings", flush=True)
                continue
            replay_strings = document.get("replays")
            if not isinstance(replay_strings, list) or len(replay_strings) > 256 or not all(
                    isinstance(value, str) for value in replay_strings):
                raise ValueError("invalid frontier replay list")
            entries = []
            for record in replay_strings:
                frames = tuple(editable_frames(decode_complex_replay(record).frames))
                if frames not in entries:
                    entries.append(frames)
            restored[stage.name] = tuple(entries)
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            print(f"[{time.strftime('%H:%M:%S')}] {prefix}[auto:user-splice:resume] skipping unreadable frontier "
                  f"{path}: {exc}", flush=True)
    return restored


def _protect_unreadable_splice_output(
    path: Path | None, *, level_identifier: str | None = None,
) -> None:
    """Back up unreadable old checkpoints *when* replacing them, not on load."""
    prefix = f"{level_identifier} " if level_identifier else ""
    if path is None or not path.is_file():
        return
    try:
        if path.suffix.lower() == ".ltm":
            LtmMovie.load(path)
        else:
            record = path.read_text(encoding="utf-8").strip()
            try:
                decode_complex_replay(record)
            except (TypeError, ValueError):
                decode_complex_replay(parse_combined_level_replay(record).replay_string)
    except (OSError, UnicodeError, ValueError, LtmError):
        backup = path.with_name(path.name + ".unverified.bak")
        if not backup.exists():
            _atomic_write_binary(backup, path.read_bytes())
        print(f"[{time.strftime('%H:%M:%S')}] {prefix}[auto:user-splice:resume] preserved unreadable old checkpoint "
              f"at {backup}", flush=True)


def _user_splice_provenance_path(main: Path) -> Path:
    return main.with_name(main.name + ".provenance.json")


def _user_splice_trials_path(main: Path) -> Path:
    return main.with_name(main.name + ".seed-trials.json")


def _read_user_splice_sidecar(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == 1:
            return data
    except (OSError, ValueError, UnicodeError):
        pass
    return {}


def _load_user_splice_provenance(
    outputs: Mapping[str, tuple[Path, Path | None]],
) -> dict[str, dict[str, object]]:
    """Trust ancestry only when it belongs to the exact saved movie bytes.

    This prevents stale metadata from masquerading as a newer stage best when
    a merge, route selection or an external tool replaces the checkpoint.
    """
    result = {}
    for name, (main, _text) in outputs.items():
        if not main.is_file():
            continue
        record = _read_user_splice_sidecar(_user_splice_provenance_path(main))
        if not record:
            continue
        try:
            digest = hashlib.sha256(main.read_bytes()).hexdigest()
        except OSError:
            continue
        if record.get("movie_sha256") == digest:
            result[name] = record
    return result


def _load_user_splice_seed_trials(
    outputs: Mapping[str, tuple[Path, Path | None]],
) -> dict[str, dict[str, object]]:
    return {name: record for name, (main, _text) in outputs.items()
            if (record := _read_user_splice_sidecar(_user_splice_trials_path(main)))}


def _load_user_splice_checkpoints(
    stage_outputs: dict[str, tuple[Path, Path | None]],
    output_path: Path,
    replay_output_path: Path | None,
    *, level_identifier: str | None = None,
    reporting_bodies: dict[str, dict[tuple[InputFrame, ...], tuple[InputFrame, ...]]] | None = None,
) -> dict[str, tuple[tuple[InputFrame, ...], ...]]:
    """Read all existing stage files, allowing older and newer output names.

    An unreadable existing checkpoint is an error: overwriting an unknown
    previous score would violate the never-regress checkpoint guarantee.
    """
    prefix = f"{level_identifier} " if level_identifier else ""
    checkpoints: dict[str, tuple[tuple[InputFrame, ...], ...]] = {}
    for name, (main, replay) in stage_outputs.items():
        alias = _user_splice_alias_ltm_path(output_path, replay_output_path, name)
        candidates: list[tuple[InputFrame, ...]] = []
        seen_paths: set[Path] = set()
        for path in (main, alias, replay):
            if path is None or not path.exists() or path.resolve() in seen_paths:
                continue
            seen_paths.add(path.resolve())
            try:
                if path.suffix.lower() == ".ltm":
                    frames = LtmMovie.load(path).replay_frames
                else:
                    text = path.read_text(encoding="utf-8").strip()
                    try:
                        frames = decode_complex_replay(text).frames
                    except (ValueError, TypeError):
                        frames = decode_complex_replay(
                            parse_combined_level_replay(text).replay_string).frames
            except (OSError, UnicodeError, ValueError, LtmError) as exc:
                print(f"[{time.strftime('%H:%M:%S')}] {prefix}[auto:user-splice:resume] skipping unreadable stage "
                      f"checkpoint {path}: {exc}", flush=True)
                continue
            canonical = tuple(editable_frames(frames))
            if canonical not in candidates:
                candidates.append(canonical)
                if reporting_bodies is not None and name == "end":
                    # Retain exact packed trigger bits for display, without
                    # changing the normalised inputs used for search/scoring.
                    reporting_bodies.setdefault(name, {})[canonical] = tuple(frames)
        if candidates:
            checkpoints[name] = tuple(candidates)
    return checkpoints


def _population_output_paths(
    config: LocalConfig,
    *,
    input_path: Path,
    output_path: Path,
    replay_output_path: Path | None,
    levels_file_path: Path | None = None,
    config_path: Path | None = None,
) -> tuple[tuple[Path, Path | None], ...]:
    """Check every possible ranked destination before any checkpoint is saved."""
    destinations = tuple(
        (_ranked_output_path(output_path, rank),
         _ranked_output_path(replay_output_path, rank) if replay_output_path is not None else None)
        for rank in range(1, config.top_results + 1)
    )
    protected = [("input", input_path), ("levels file", levels_file_path),
                 ("TOML configuration", config_path)]
    outputs = []
    for rank, (main_path, packed_path) in enumerate(destinations, 1):
        outputs.append((f"rank {rank} output", main_path))
        if packed_path is not None:
            outputs.append((f"rank {rank} replay output", packed_path))
    if config.checkpoint_path is not None:
        outputs.append(("population checkpoint", config.checkpoint_path))
    for index, (label, path) in enumerate(outputs):
        if path.exists() and path.is_dir():
            raise ValueError(f"{label} must be a file: {path}")
        for other_label, other_path in protected + outputs[:index]:
            if other_path is not None and _paths_alias(path, other_path):
                raise ValueError(f"{label} and {other_label} must be different files: {path}")
    return destinations


def _run_local_population(
    source: _LoadedSource,
    level: Level,
    frames: Sequence[InputFrame],
    config: LocalConfig,
    *,
    input_path: Path,
    output_path: Path,
    replay_output_path: Path | None,
    config_path: Path | None = None,
    color: bool = True,
    goal_paths: Sequence[Path] = (),
) -> None:
    """Dispatch bounded population search independently of Local's window loop."""
    from nv14_endpoint import EndpointGoal, RequiredJump, verify_endpoint
    from nv14_population import PopulationConfig, optimise_local_population
    from nv14_replay import simulate_through_frame

    target_frame = config.target_frame
    if target_frame is None or not 0 <= target_frame < len(frames):
        raise SystemExit(f"target frame must be between 0 and {len(frames) - 1}")
    try:
        ranges = parse_frame_ranges(config.frame_range or f"0:{target_frame}", target_frame=target_frame)
        destinations = _population_output_paths(
            config, input_path=input_path, output_path=output_path,
            replay_output_path=replay_output_path, levels_file_path=source.levels_file_path,
            config_path=config_path,
        )
        target = None
        interaction_target = None
        if config.objective == "min-distance":
            if (config.target_object is None) == (config.target_point is None):
                raise ValueError("--objective min-distance requires exactly one of --target-object or --target-point")
            target = (resolve_target_object(level, config.target_object)
                      if config.target_object is not None else target_from_point(config.target_point))
        elif config.objective == "earliest-interaction":
            interaction_target = resolve_interaction_target(level, config.target_object)
        elif config.objective == "earliest-detection":
            interaction_target = resolve_detection_target(level, config.target_object)
        required = tuple(resolve_interaction_requirement(level, selector) for selector in config.require_interaction)
        if config.require_reference_interactions:
            reference_state = simulate_through_frame(level, frames, target_frame)
            required = merge_interaction_requirements(
                required, reference_interaction_requirements(level, reference_state),
            )
        avoided = merge_interaction_avoidances(tuple(
            resolve_interaction_avoidance(level, selector) for selector in config.avoid_interaction
        ))
        goal = EndpointGoal(
            target_frame=target_frame, objective=config.objective, target=target,
            x_window=config.x_window, y_window=config.y_window,
            vx_window=config.vx_window, vy_window=config.vy_window,
            target_region=config.target_region,
            target_circle=config.target_circle,
            velocity_frames=config.velocity_frames,
            arrival_start=(config.arrival_start if config.arrival_start is not None else ranges[0][0])
            if config.objective in EARLIEST_OBJECTIVES else 0,
            required_interactions=required, avoided_interactions=avoided,
            secondary_objective=config.secondary_objective,
            interaction_target=interaction_target,
            required_jumps=config.required_jumps,
            require_region=config.require_region,
            require_region_frames=config.require_region_frames,
            **_drone_goal_kwargs(level, config.require_drone_detection,
                                 config.require_drone_detection_frames),
            required_floorguard_detections=_resolve_floorguard_detection(level, config.require_floorguard_detection),
            require_floorguard_detection_frames=config.require_floorguard_detection_frames,
            forbidden_drone_detections=_resolve_drone_detection(level, config.no_drone_detection, option="no-drone-detection"),
            no_drone_detection_frames=config.no_drone_detection_frames,
            survive_after_goal=config.survive_after_goal,
            require_jump_region=config.require_jump_region,
            require_jump_frames=(config.require_jump_frames or (ranges[0][0], target_frame))
            if config.require_jump_region is not None else None,
        )
        search_config = PopulationConfig(
            iterations=config.iterations, beam=config.beam, rounds=config.rounds,
            stagnation_rounds=config.stagnation_rounds, workers=config.workers,
            seed=config.seed, top_results=config.top_results,
            repair_steps=config.repair_steps, repair_lookback=config.repair_lookback,
            mutation_span=config.mutation_span, checkpoint_path=config.checkpoint_path,
            resume=config.resume,
        )
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc

    # Compare new verified Local endpoints with the *pre-run* saved record,
    # including a named splice checkpoint. A backend-local best alone is not
    # evidence of a new absolute best.
    saved_best_color = _auto_saved_best_color_reference(
        source, level, output_path, replay_output_path,
        objective=config.objective, endpoint_goal=goal,
        goal_paths=goal_paths, display_context="local",
    )

    original = tuple(frames)
    mutable = {frame for start, end in ranges for frame in range(start, end + 1)}
    checkpoint_written = False

    def verified_candidate(candidate):
        replay_string = encode_complex_replay(candidate.frames)
        packed = decode_complex_replay(replay_string).frames
        if len(packed) != len(original):
            raise ValueError("population output changed the replay length")
        for index, (before, after) in enumerate(zip(original, packed)):
            if index not in mutable and (before.left, before.right, before.jump) != (after.left, after.right, after.jump):
                raise ValueError(f"population output changed held input outside --range at frame {index}")
        evaluation = verify_endpoint(
            level, packed, goal, expected=candidate.evaluation,
            python_resimulate=config.python_resimulate,
        )
        if not evaluation.feasible:
            raise ValueError("population output does not satisfy the endpoint goal")
        restored = _preserve_endpoint_post_goal_inputs(
            original, packed, goal, evaluation.frame,
        )
        if restored != tuple(packed):
            # Re-encode first: a jump held across the splice boundary can
            # change the trigger bit on the first restored tick. Verify the
            # exact encoded stream, never an uncanonicalised concatenation.
            replay_string = encode_complex_replay(restored)
            packed = tuple(editable_frames(decode_complex_replay(replay_string).frames))
            # Late prohibitions (e.g. no drone detection) can invalidate a
            # previously feasible search candidate after suffix restoration.
            try:
                evaluation = verify_endpoint(
                    level, packed, goal, expected=evaluation,
                    python_resimulate=config.python_resimulate,
                )
            except ValueError as exc:
                raise _PostGoalPreservationError(
                    f"restored post-goal inputs fail endpoint verification: {exc}"
                ) from exc
        cleaned, evaluation = _clean_verified_endpoint_output(
            level, packed, goal, evaluation, editable_ranges=ranges,
            python_resimulate=config.python_resimulate)
        return encode_complex_replay(cleaned), cleaned, evaluation

    def secondary_summary(evaluation) -> str:
        if config.secondary_objective is None or not evaluation.feasible:
            return ""
        return f"; secondary {config.secondary_objective}={evaluation.secondary_value:.15g}"

    def interaction_summary(evaluation) -> str:
        event = "detection" if config.objective == "earliest-detection" else "interaction"
        summary = (f"; {event}=" + ",".join(atom.label for atom in evaluation.interaction_events)
                   if evaluation.interaction_events else "")
        if goal.required_jumps:
            for index, event in enumerate(evaluation.jump_events, 1):
                summary += (f"; required jump {index} missing" if event is None else
                            f"; required jump {index} at frame {event[0]}")
        if goal.require_jump_region is not None:
            if evaluation.jump_event is None:
                summary += "; required jump missing"
            else:
                frame, x, y = evaluation.jump_event
                summary += f"; required jump at frame {frame}, origin ({x:.12g}, {y:.12g})"
        return summary

    def show_population_progress(message: str) -> None:
        if message.startswith("[local:population:baseline]"):
            _print_baseline_line(message, color=color)
        else:
            # Backend-local "new best so far" is not an absolute-best claim.
            # Only the verified [local:best] callback is green/yellow.
            print(message, flush=True)

    def save_best(candidate) -> bool:
        nonlocal checkpoint_written
        try:
            replay_string, _packed, evaluation = verified_candidate(candidate)
        except _PostGoalPreservationError as exc:
            print(f"[local:checkpoint] rejected post-goal input changes: {exc}", flush=True)
            return False
        _write_result(source, output_path, replay_output_path, replay_string)
        checkpoint_written = True
        absolute = saved_best_color.new_absolute_best(evaluation.objective_key)
        report = _print_best_line if absolute else _print_temporary_line
        report(
            f"[local:best] frame {evaluation.frame}; score {evaluation.score:.15g}; "
            f"position ({evaluation.x:.12g}, {evaluation.y:.12g}); "
            f"velocity ({evaluation.vx:.12g}, {evaluation.vy:.12g})"
            f"{secondary_summary(evaluation)}{interaction_summary(evaluation)}"
            + ("; new absolute best" if absolute else "; improves input only"),
            color=color,
        )
        return True

    try:
        result = optimise_local_population(
            level, frames, goal=goal, frame_ranges=ranges, config=search_config,
            best_callback=save_best,
            progress=show_population_progress,
        )
        if not result.candidates:
            if result.interrupted:
                # Ctrl+C before a feasible result exists is still an interrupt,
                # not a failed optimisation. Do not touch any prior output.
                print("population search interrupted; no feasible endpoint found; "
                      "existing output retained", flush=True)
                raise SystemExit(130)
            raise ValueError("no feasible endpoint candidate was found")
        # Verify every ranked replay before publishing the final result set.
        verified = []
        for candidate in result.candidates:
            try:
                checked = verified_candidate(candidate)
            except _PostGoalPreservationError:
                # Never publish a ranked result with an altered post-goal
                # suffix; try the next-ranked candidate if one is available.
                continue
            verified.append((candidate, *checked))
            if len(verified) >= config.top_results:
                break
        if not verified:
            raise ValueError("no population candidate remains feasible with preserved post-goal inputs")
    except (RuntimeError, ValueError) as exc:
        status = ("the most recent verified best replay remains on disk" if checkpoint_written
                  else "no output was written")
        raise SystemExit(f"{exc}; {status}") from exc

    print()
    baseline = result.baseline
    _print_baseline_line(
        f"baseline frame {baseline.frame}: score={baseline.score:.15g}; "
        f"position=({baseline.x:.15g}, {baseline.y:.15g}); "
        f"velocity=({baseline.vx:.15g}, {baseline.vy:.15g}); feasible={baseline.feasible}"
        f"{secondary_summary(baseline)}{interaction_summary(baseline)}",
        color=color,
    )
    print(f"local population: objective={config.objective}; rounds={result.rounds}; "
          f"evaluations={result.evaluations}; feasible outputs={len(verified)}/{config.top_results}")
    if config.objective == "earliest-arrival":
        print(f"arrival target: {config.target_circle if config.target_circle is not None else config.target_region}; eligible frames {goal.arrival_start}:{target_frame}; "
              "position, velocity and interaction constraints apply at the arrival frame")
    elif config.objective in ("earliest-interaction", "earliest-detection"):
        event = "detection" if config.objective == "earliest-detection" else "interaction"
        print(f"{event} target: {interaction_target.selector}; eligible frames {goal.arrival_start}:{target_frame}; "
              f"position, velocity and route constraints apply on a fresh {event} tick")
        print(f"resolved {event} targets: " + ", ".join(atom.label for atom in interaction_target.alternatives))
    else:
        print(f"endpoint verification through frame {target_frame}; later replay inputs retained")
    if config.objective in EARLIEST_OBJECTIVES and config.secondary_objective is not None:
        label = ("detection" if config.objective == "earliest-detection" else
                 "interaction" if interaction_target is not None else "arrival")
        print(f"{label} tie-break: {config.secondary_objective}, then fewer changed frames, then encoded inputs")
    for index, requirement in enumerate(goal.required_jumps, 1):
        print(f"required jump {index}: region={requirement.region}; eligible frames "
              f"{requirement.frames[0]}:{requirement.frames[1]}")
    if goal.require_jump_region is not None:
        print(f"required jump region: {goal.require_jump_region}; eligible frames "
              f"{goal.require_jump_frames[0]}:{goal.require_jump_frames[1]} (jump origin, inclusive)")
    if required:
        print("required interactions satisfied: " + format_interaction_requirements(required))
    if avoided:
        print("forbidden interactions avoided: " + format_interaction_avoidances(avoided))
    for rank, ((_candidate, replay_string, packed, evaluation), (main_path, packed_path)) in enumerate(zip(verified, destinations), 1):
        _write_result(source, main_path, packed_path, replay_string)
        changed = changed_frame_indices(original, packed)
        print(f"  {rank}. frame={evaluation.frame}; score={evaluation.score:.15g}; "
              f"position=({evaluation.x:.15g}, {evaluation.y:.15g}); "
              f"velocity=({evaluation.vx:.15g}, {evaluation.vy:.15g}); changed frames={len(changed)}"
              f"{secondary_summary(evaluation)}{interaction_summary(evaluation)}")
        print(f"wrote {main_path}")
        if packed_path is not None:
            print(f"wrote {packed_path}")
    if getattr(result, "interrupted", False):
        print("population search interrupted; saved the best verified results")
        raise SystemExit(130)


def _resolve_drone_detection(level, selectors: Sequence[str], *, option: str = "require-drone-detection") -> tuple[int, ...]:
    """Resolve drone:N as the Nth type-6 object, not a native scene id."""
    if not selectors:
        return ()
    if not getattr(level, "simulate_enemies", False):
        raise ValueError(f"{option} needs simulate-enemies = true for this stage")
    descriptors = (level.object_descriptors() if hasattr(level, "object_descriptors") else
                   ({"object_type": spec.obj_type, "load_index": spec.load_index}
                    for spec in level.all_specs))
    drones = [int(item["load_index"]) for item in descriptors if item["object_type"] == 6]
    result = []
    for selector in selectors:
        selector = selector.strip().lower()
        if selector == "drone":
            if len(drones) != 1:
                raise ValueError("drone is ambiguous: use drone:N")
            index = 0
        elif selector.startswith("drone:") and selector[6:].isdigit():
            index = int(selector[6:])
        else:
            raise ValueError(f"{option} needs a drone:N selector, got {selector!r}")
        if index >= len(drones):
            raise ValueError(f"drone:{index} does not exist (level has {len(drones)} drones)")
        result.append(drones[index])
    if len(result) != len(set(result)):
        raise ValueError(f"{option} contains duplicate drones")
    return tuple(result)


def _drone_goal_kwargs(level, selectors: Sequence[str], shared_frames) -> dict:
    """Resolve legacy selectors or individual SELECTOR@START:END predicates."""
    if not any("@" in selector for selector in selectors):
        return {"required_drone_detections": _resolve_drone_detection(level, selectors),
                "require_drone_detection_frames": shared_frames}
    if shared_frames is not None or any("@" not in selector for selector in selectors):
        raise ValueError("cannot combine timed drone requirements with legacy shared drone detection frames or selectors")
    events = []
    for spec in selectors:
        selector, interval = spec.split("@", 1)
        index, = _resolve_drone_detection(level, (selector,))
        events.append((index, parse_drone_detection_frames(interval)))
    return {"required_drone_events": tuple(events)}


def _resolve_floorguard_detection(level, selectors: Sequence[str]) -> tuple[int, ...]:
    """Resolve floorguard:N using type-4 serialized object order."""
    if not selectors:
        return ()
    if not getattr(level, "simulate_enemies", False):
        raise ValueError("require-floorguard-detection needs simulate-enemies = true for this stage")
    descriptors = (level.object_descriptors() if hasattr(level, "object_descriptors") else
                   ({"object_type": spec.obj_type, "load_index": spec.load_index}
                    for spec in level.all_specs))
    guards = [int(item["load_index"]) for item in descriptors if item["object_type"] == 4]
    result = []
    for selector in selectors:
        selector = selector.strip().lower()
        if selector == "floorguard":
            if len(guards) != 1:
                raise ValueError("floorguard is ambiguous: use floorguard:N")
            index = 0
        elif selector.startswith("floorguard:") and selector[11:].isdigit():
            index = int(selector[11:])
        else:
            raise ValueError(f"require-floorguard-detection needs a floorguard:N selector, got {selector!r}")
        if index >= len(guards):
            raise ValueError(f"floorguard:{index} does not exist (level has {len(guards)} floorguards)")
        result.append(guards[index])
    if len(result) != len(set(result)):
        raise ValueError("require-floorguard-detection contains duplicate floorguards")
    return tuple(result)


def _auto_goal_from_options(level: Level, replay_frames: Sequence[InputFrame],
                            args: argparse.Namespace) -> tuple[EndpointGoal, int, int | None]:
    """Resolve Auto/--goal-config endpoint options identically for all searches."""
    frame = (len(replay_frames) - 1 if args.auto_target_frame is None
             else args.auto_target_frame)
    if not 0 <= frame < len(replay_frames):
        raise ValueError("auto target-frame must lie inside the replay")
    start, end = parse_auto_frame_range(args.frame_range, target_frame=frame)
    if end is not None and end > frame:
        raise ValueError("auto endpoint range must not extend beyond target-frame")
    if args.auto_objective == "min-distance":
        if (args.auto_target_object is None) == (args.auto_target_point is None):
            raise ValueError("min-distance requires exactly one of target-object or target-point")
        target = (resolve_target_object(level, args.auto_target_object)
                  if args.auto_target_object is not None else target_from_point(args.auto_target_point))
    else:
        if args.auto_target_point is not None or (args.auto_target_object is not None
                and args.auto_objective not in ("earliest-interaction", "earliest-detection")):
            raise ValueError("target-point/object requires min-distance, earliest-interaction, or earliest-detection")
        target = None
    if args.auto_objective in ("earliest-interaction", "earliest-detection") and args.auto_target_object is None:
        raise ValueError(f"{args.auto_objective} requires target-object")
    if args.auto_arrival_start is not None and args.auto_objective not in EARLIEST_OBJECTIVES:
        raise ValueError("arrival-start requires earliest-arrival, earliest-interaction, or earliest-detection")
    if args.auto_require_jumps and args.auto_require_jump_region is not None:
        raise ValueError("require-jumps cannot be combined with require-jump-region")
    if args.auto_require_jump_frames is not None and args.auto_require_jump_region is None:
        raise ValueError("require-jump-frames requires require-jump-region")
    interaction_target = (resolve_detection_target(level, args.auto_target_object)
                          if args.auto_objective == "earliest-detection" else
                          resolve_interaction_target(level, args.auto_target_object)
                          if args.auto_objective == "earliest-interaction" else None)
    required = tuple(resolve_interaction_requirement(level, name)
                     for name in args.auto_require_interaction)
    if args.auto_require_reference_interactions:
        from nv14_replay import simulate_through_frame
        reference_state = simulate_through_frame(level, replay_frames, frame)
        required = merge_interaction_requirements(required,
            reference_interaction_requirements(level, reference_state))
    avoided = tuple(resolve_interaction_avoidance(level, name)
                    for name in args.auto_avoid_interaction)
    goal = EndpointGoal(
        target_frame=frame, objective=args.auto_objective, target=target,
        target_region=args.auto_target_region,
        target_circle=args.auto_target_circle,
        velocity_frames=args.auto_velocity_frames,
        arrival_start=(start if args.auto_arrival_start is None else args.auto_arrival_start)
        if args.auto_objective in EARLIEST_OBJECTIVES else 0,
        secondary_objective=args.auto_secondary_objective,
        interaction_target=interaction_target,
        x_window=args.auto_x_window, y_window=args.auto_y_window,
        vx_window=args.auto_vx_window, vy_window=args.auto_vy_window,
        required_interactions=required, avoided_interactions=avoided,
        required_jumps=tuple(args.auto_require_jumps),
        require_region=args.auto_require_region,
        require_region_frames=args.auto_require_region_frames,
        **_drone_goal_kwargs(level, args.auto_require_drone_detection,
                                 args.auto_require_drone_detection_frames),
        required_floorguard_detections=_resolve_floorguard_detection(level, args.auto_require_floorguard_detection),
        require_floorguard_detection_frames=args.auto_require_floorguard_detection_frames,
        forbidden_drone_detections=_resolve_drone_detection(level, args.auto_no_drone_detection, option="no-drone-detection"),
        no_drone_detection_frames=args.auto_no_drone_detection_frames,
        survive_after_goal=getattr(args, "auto_survive_after_goal", 0),
        require_jump_region=args.auto_require_jump_region,
        require_jump_frames=(args.auto_require_jump_frames or (start, frame))
        if args.auto_require_jump_region is not None else None,
    )
    return goal, start, end


def _named_splice_enemy_simulation(args: argparse.Namespace, default: bool) -> bool:
    """Choose safe physics for full-run verification, not per-stage search.

    Individual named splices may enable or disable enemies independently.
    Search and checkpoint evaluation use each stage's own physics world;
    final run verification keeps enemies enabled if ANY stage needs them.
    Explicit CLI flags override both the default and all stage flags.
    """
    if (getattr(args, "mode", None) != "auto" or
            getattr(args, "auto_splice_mode", None) != "user"):
        return default
    names = tuple(dict.fromkeys((*(getattr(args, "auto_splice_files", ()) or ()),
                                 *(getattr(args, "auto_splice_alt_route", ()) or ()))))
    if not names:
        return default
    if _splice_enemy_cli_explicit(args):
        return default
    parser = build_parser()._command_parsers["local"]
    any_enabled = False
    for _, path in _resolve_named_splice_files(_named_splice_directory(args), names):
        values, _ = _load_config_defaults(path, parser, "local")
        any_enabled |= bool(values.get("simulate_enemies", default))
    return default or any_enabled


def _splice_enemy_cli_explicit(args: argparse.Namespace) -> bool:
    """Recognize a real CLI flag rather than a default loaded from TOML."""
    explicit = getattr(args, "_cli_explicit_options", None)
    if explicit is not None:
        return "simulate_enemies" in explicit
    return any(arg.split("=", 1)[0] in ("--simulate-enemies", "--no-simulate-enemies")
               for arg in sys.argv[1:])


def _apply_no_splice_propagation(args: argparse.Namespace) -> None:
    """Disable only propagation phases, never stage checkpoint persistence.

    This applies to a named single-splice search and to full multi-splicer
    runs. Explicit standalone merge/repair/retime operations cannot also be
    disabled: reject that contradictory request instead of silently skipping.
    """
    if not getattr(args, "auto_no_splice_propagation", False):
        return
    if any(name in getattr(args, "_cli_explicit_options", ()) for name in (
            "auto_splice_merge_only", "auto_splice_merge_repair_only",
            "auto_splice_merge_retime_gains")):
        raise SystemExit("--no-propagation cannot be combined with explicit --merge/--repair/--retime-gains")
    args.auto_splice_merge_only = False
    args.auto_splice_merge_repair_only = False
    args.auto_splice_merge_bests = False
    args.auto_splice_merge_repair_at_end = False
    args.auto_splice_merge_retime_gains = False


def _check_input_splices(level: Level, frames: Sequence[InputFrame],
                         args: argparse.Namespace, *, color: bool,
                         alternate_frames: Sequence[InputFrame] | None = None) -> bool:
    """Read-only named-goal checks using each route's actual LTM input branch.

    When inputsN is configured, shared junctions are checked on *both* routes.
    A feasible result on inputs must not mask an infeasible inputsN junction.
    No checkpoint, output, frontier or search backend is opened here.
    """
    from nv14_endpoint import EndpointEvaluator
    from nv14_user_splice import _materialise_splice_tail, _stage_summary_text

    directory = _named_splice_directory(args)
    primary = tuple(args.auto_splice_files or ())
    alternate = tuple(args.auto_splice_alt_route or ())
    requested = args.check_splice
    if requested is None and not primary and not alternate:
        raise ValueError("check requires a multi-splicer.toml with splice-files "
                         "or an explicit splice name (tas.py check LEVEL SPLICE)")

    if alternate_frames is None:
        # No separate branch: retain the original deduplicated check.
        names = ((requested,) if requested is not None else
                 tuple(dict.fromkeys((*primary, *alternate))))
        routes = (("", frames, names),)
    else:
        # Alt-only targets use inputsN. A shared junction is independently
        # checked on both branches. Explicit unlisted goals use inputs.
        if requested is None:
            primary_names, alternate_names = primary, alternate
        else:
            primary_names = ((requested,) if requested in primary or
                             requested not in alternate else ())
            alternate_names = ((requested,) if requested in alternate else ())
        routes = ((" [inputs]", frames, primary_names),
                  (f" [inputs{args.auto_splice_alt_branch}]", alternate_frames,
                   alternate_names))

    checked = 0
    feasible = 0
    for label, route_frames, names in routes:
        if not names:
            continue
        stages = _load_named_splice_stages(level, route_frames, args,
                                           directory, names)
        for stage in stages:
            # Each goal may explicitly choose simulate-enemies=false. This matches
            # the physics used for stage checkpoints, not the global final-run gate.
            stage_level = (level if level.simulate_enemies == stage.simulate_enemies
                           else parse_level_string(level.source_level_string,
                                                   simulate_enemies=stage.simulate_enemies))
            workspace = _materialise_splice_tail(route_frames, stage.goal.target_frame)
            evaluation = EndpointEvaluator(stage_level, stage.goal).evaluate(workspace)
            checked += 1
            if evaluation.feasible:
                feasible += 1
                _print_check_line(
                    f"[check:feasible] {stage.name!r}{label}: "
                    f"{_stage_summary_text(stage.goal, evaluation, level=stage_level)}; "
                    f"simulate-enemies={str(stage.simulate_enemies).lower()}",
                    feasible=True, color=color)
            else:
                reasons = []
                if evaluation.dead or evaluation.terminal_dead:
                    reasons.append(f"player died (last simulated frame {evaluation.terminal_frame})")
                if evaluation.missing_interactions:
                    reasons.append("missing required interactions")
                if evaluation.violated_interactions:
                    reasons.append("forbidden interactions")
                if evaluation.missing_jump or evaluation.missing_jump_indices:
                    reasons.append("missing required jump")
                if evaluation.missing_region:
                    reasons.append("required region not visited")
                if evaluation.missing_floorguard_indices:
                    reasons.append("required floorguard detection missing")
                if evaluation.missing_drone_indices:
                    reasons.append("required drone detection missing")
                if evaluation.violated_drone_indices:
                    reasons.append("forbidden drone detection")
                if evaluation.pending_no_drone_detection:
                    reasons.append("no-drone-detection interval incomplete")
                if evaluation.missing_survival:
                    reasons.append("survival requirement not met")
                if not reasons:
                    reasons.append("objective/goal constraints not met")
                _print_check_line(
                    f"[check:infeasible] {stage.name!r}{label}: "
                    f"{', '.join(reasons)}; "
                    f"target frame {stage.goal.target_frame}; "
                    f"simulate-enemies={str(stage.simulate_enemies).lower()}",
                    feasible=False, color=color)
    _print_check_line(
        f"[check:summary] {'input branches' if alternate_frames is not None else 'input run'}: "
        f"{feasible}/{checked} "
        f"{'route-specific splice checks' if alternate_frames is not None else 'named splices'} "
        "feasible; "
        "no search or files written", feasible=feasible == checked, color=color)
    return feasible == checked


def _inter_round_multisplicer_auto_enabled(args: argparse.Namespace) -> bool:
    """Only complete multi-stage routes get additional whole-level Auto passes."""
    # The standalone Hybrid/Both shortcuts reuse the named-route coordinator
    # with one goal. So do explicit one-file Auto/Local/Hybrid searches.
    # Their own backend stopping policy still applies, but must not be followed
    # (or interrupted between rounds) by an unrelated global Auto campaign.
    primary = tuple(args.auto_splice_files or ())
    alternate = (() if args.auto_splice_skip_alt_route else
                 tuple(args.auto_splice_alt_route or ()))
    multi_stage = len(primary) > 1 or len(alternate) > 1
    return (multi_stage and not getattr(args, "_both_mode", False)
            and getattr(args, "auto_splice_speed", None) != "vvfast"
            and not (args.auto_ls_splice or args.auto_splice_merge_only
                     or args.auto_splice_merge_repair_only
                     or args.auto_splice_single is not None
                     or args.auto_splice_stop is not None
                     or args.auto_splice_no_inter_round_auto))


def _promote_verified_global_auto_splice_bests(
    level: Level, completed: tuple[InputFrame, ...], stages,
    saved_stage_candidates: Mapping[str, Sequence[tuple[InputFrame, ...]]],
    save_stage_best: Callable[[str, tuple[InputFrame, ...]], None],
    *, route_references: Sequence[AutoEvaluation] = (),
) -> tuple[str, ...]:
    """Promote an already verified whole-run Auto winner to better stage records.

    Standalone Auto ranks completion time, not each named goal. A full-run
    improvement can also beat independently saved stage checkpoints (including
    'end'), so compare every goal in the authoritative full-run physics world.
    Never invent a post-finish fixed-frame goal, and never replace a better
    stored stage result. The caller has verified the *serialized* completion.
    """
    from nv14_endpoint import EndpointEvaluator
    from nv14_user_splice import _materialise_splice_tail

    if not stages:
        return ()
    completed = tuple(editable_frames(completed))
    # The caller only invokes this after verifying a canonical completed run.
    # A too-short stage workspace is padded for endpoint evaluation *only*;
    # the checkpoint writer receives the exact completed replay.
    workspace = _materialise_splice_tail(
        completed, max(stage.goal.target_frame for stage in stages))
    improved: list[str] = []
    eligible = {}
    for stage in stages:
        evaluator = EndpointEvaluator(level, stage.goal)
        scored = evaluator.evaluate(workspace)
        if not scored.feasible or scored.frame > len(completed):
            continue
        old_best = None
        for existing in saved_stage_candidates.get(stage.name, ()):
            if route_references:
                body = tuple(editable_frames(existing))
                if body not in eligible:
                    checked = evaluate_replay_with_sentinel(level, body)
                    eligible[body] = (not checked.valid or
                                      _route_compatible(route_references, checked))
                if not eligible[body]:
                    continue
            old = evaluator.evaluate(_materialise_splice_tail(
                existing, stage.goal.target_frame))
            if old.feasible and old.frame <= len(existing) and (
                    old_best is None or old.objective_key < old_best):
                old_best = old.objective_key
        if not record_improves(scored.objective_key, old_best):
            continue
        save_stage_best(stage.name, completed)
        improved.append(stage.name)
    return tuple(improved)


def _run_inter_round_multisplicer_auto(
    level: Level, candidates: Sequence[Sequence[InputFrame] | None],
    *, args: argparse.Namespace, source: _LoadedSource,
    output_path: Path, replay_output_path: Path | None,
    level_identifier: str, color: bool, round_number: int,
    final_pass: bool = False,
    stages: Sequence["UserSpliceStage"] = (),
    stage_promotion: Callable[[tuple[InputFrame, ...]], Sequence[str]] | None = None,
    route_inputs: Sequence[Sequence[InputFrame]] = (),
) -> tuple[InputFrame, ...] | None:
    """Polish the best *verified completed* replay between or after splice rounds.

    This is deliberately separate from stage endpoint scoring. In particular,
    an enemy-disabled stage checkpoint is not a suitable Auto starting replay.
    Only publish a strictly better, reverified serialized full-run result.
    """
    # The canonical level normally already includes every enabled splice's
    # enemies. Reassert the invariant from the resolved stage settings here,
    # before even testing the seed, rather than inheriting a stage-local world.
    if stages and not level.simulate_enemies and any(
            stage.simulate_enemies is True for stage in stages):
        if level.source_level_string is None:
            raise ValueError("global Auto enemy simulation requires original level source")
        level = parse_level_string(level.source_level_string, simulate_enemies=True)

    def message(detail: str) -> str:
        tag = "final-auto" if final_pass else "inter-round-auto"
        return _timestamped_line(f"[auto:user-splice:{tag}] {detail}",
                                 level_identifier=level_identifier)

    route_references = _completed_route_references(level, route_inputs)

    incompatible_output = False

    def preserve_incompatible_output():
        nonlocal incompatible_output
        if not incompatible_output:
            _backup_incompatible_route_files(output_path, replay_output_path)
            incompatible_output = True

    # Another stage or a previous round may have saved a completed winner.
    # Always inspect the exact saved replay as well as the in-memory seed.
    options = [(candidate, False) for candidate in candidates]
    if output_path.is_file():
        try:
            saved = _load_source(
                output_path, levels_file_path=source.levels_file_path,
                explicit_level_id=source.level_id, ltm_postroll=None,
                probe_ltm_neutral_tail=False)
            if saved.combined.level_string != source.combined.level_string:
                raise ValueError("saved output belongs to a different level")
            if saved.ltm_movie is not None:
                # Preserve neutral coasting ticks through completion, as in
                # the standalone Auto saved-best reference reader.
                options.append((_probe_auto_ltm_completion_tail(
                    level, saved.ltm_movie), True))
            else:
                options.append((decode_complex_replay(
                    saved.combined.replay_string).frames, True))
        except (OSError, LtmError, ValueError, RuntimeError) as exc:
            print(message(f"ignoring unusable saved output: {exc}"), flush=True)

    recovered = _recover_saved_completion(
        level, None, None, replay_output_path, route_references=route_references,
        on_incompatible=preserve_incompatible_output)
    if recovered is not None:
        options.append((recovered, True))
    best = None
    best_key = None
    best_evaluation = None
    for candidate, from_disk in options:
        if candidate is None:
            continue
        body = tuple(editable_frames(candidate))
        # Allow an old workspace to contain trailing frames after its finish,
        # but never invent completion where the full-physics trace cannot.
        try:
            evaluation = evaluate_replay_with_sentinel(level, body)
            if not evaluation.valid or evaluation.finish_tick is None:
                continue
            body = body[:evaluation.finish_tick]
            checked = verify_trimmed_replay(level, body)
        except (RuntimeError, ValueError):
            continue
        if not _route_compatible(route_references, checked):
            if from_disk:
                preserve_incompatible_output()
            print(message("ignored completed seed failing source route controls"), flush=True)
            continue
        key = auto_candidate_outcome_key(
            AutoCandidate((*body, InputFrame()), checked, "inter-round-auto seed"),
            AUTO_OBJECTIVE_SPEEDRUN)
        if best_key is None or key < best_key:
            best, best_key = body, key
            best_evaluation = checked
    if best is None:
        print(message("skipped: no verified completed replay under full physics and route controls"),
              flush=True)
        return None

    if incompatible_output:
        _write_result(source, output_path, replay_output_path,
                      encode_complex_replay(best))
        print(message(f"restored route-compatible active completion ({len(best)} frames); "
                      "not a new improvement"), flush=True)

    # Keep the whole-run search independent from a splice's editable window,
    # goal, and enemy override. Use standalone Auto settings, not endpoint Auto.
    tolerance = args.auto_position_tolerance
    velocity_tolerance = args.auto_velocity_tolerance
    if args.auto_match_tolerance is not None:
        tolerance = math.sqrt(args.auto_match_tolerance)
        velocity_tolerance = tolerance / 2.0
    seed = (int.from_bytes(os.urandom(8), "big") if args.seed == "random"
            else 0 if args.seed is None else int(args.seed))
    config = AutoConfig(
        iterations=args.iterations, beam_width=args.beam,
        max_retime=args.max_retime, seed=seed,
        repair_window=args.auto_repair_window,
        repair_lookback=args.auto_repair_lookback,
        repair_lookahead=args.auto_lookahead,
        max_alignment=args.auto_max_alignment,
        deterministic_phase=args.auto_deterministic,
        repair_local_limit=args.auto_repair_local_steps,
        repair_beam_width=args.auto_repair_beam_width,
        repair_cache_entries=args.auto_repair_cache_entries,
        repair_adaptive_windows=args.auto_adaptive_repair_windows,
        repair_search_order=args.auto_repair_search_order,
        frame_ahead_repair_multiplier=args.auto_frame_ahead_repair_multiplier,
        repair_campaign_local_limit=args.auto_campaign_local_steps,
        beam_repair_revisit_limit=args.auto_beam_repair_revisit_limit,
        splice_repair_revisit_limit=args.auto_splice_repair_revisit_limit,
        splice_plans_per_pair=args.auto_splice_plans_per_pair,
        auxiliary_beam_seeds=args.auto_auxiliary_beam_seeds,
        range_start=0, range_end=None,
        cheap_pulse_limit=args.auto_cheap_pulses,
        all_input_repair=args.auto_all_input_repair,
        alignment_position_tolerance=tolerance,
        alignment_velocity_tolerance=velocity_tolerance,
        objective=AUTO_OBJECTIVE_SPEEDRUN,
    )
    if config.iterations == 0:
        print(message("skipped: Auto has zero proposal iterations"), flush=True)
        return best
    timing = ("after final merge" if final_pass else
              f"between rounds {round_number} and {round_number + 1}")
    print(message(f"{timing}: starting whole-run Auto from verified "
                  f"{len(best)}-frame completion; "
                  f"simulate-enemies={str(getattr(level, 'simulate_enemies', False)).lower()}; "
                  f"{args.auto_splice_global_auto_stagnation_rounds} stagnant rounds; "
                  f"reset on frame gains or >0.1 px distance gains; "
                  + ("smaller gains ensure at least 2 rounds remain (capped at the limit); " if final_pass else "")
                  + f"no fixed round cap; workers {args.workers or 'auto'}"), flush=True)
    published = 0
    winner = best

    def publish(candidate: AutoCandidate) -> None:
        nonlocal best_key, best_evaluation, published, winner
        # Verify the exact text that _write_result will serialize. Relevant
        # stage checkpoints are promoted only after the completed winner passes
        # this gate, using each named goal's independent full-physics ranking.
        packed = tuple(editable_frames(decode_complex_replay(
            encode_complex_replay(candidate.frames)).frames))
        try:
            checked = verify_trimmed_replay(
                level, packed, expected_finish_tick=candidate.finish_tick,
                expected_gold_mask=candidate.evaluation.final_gold_mask,
                expected_gold_bonus_ticks=candidate.evaluation.gold_bonus_ticks)
        except ValueError as exc:
            print(message(f"discarded unverifiable Auto candidate: {exc}"),
                  flush=True)
            return
        if not _route_compatible(route_references, checked):
            print(message("discarded Auto candidate failing source route controls"), flush=True)
            return
        key = auto_candidate_outcome_key(
            AutoCandidate((*packed, InputFrame()), checked, "verified inter-round-auto"),
            AUTO_OBJECTIVE_SPEEDRUN)
        if not record_improves(key, best_key):
            return
        # Only clean verified winners, not the millions of search proposals.
        # A completed movie has no live continuation after its sentinel.
        packed = clean_ineffective_air_jumps(level, packed, completed_run=True)
        _write_result(source, output_path, replay_output_path,
                      encode_complex_replay(packed))
        previous_evaluation = best_evaluation
        best_key = key
        best_evaluation = checked
        published += 1
        winner = packed
        if stage_promotion is not None:
            promoted = tuple(stage_promotion(packed))
            if promoted:
                print(message(f"propagated completed Auto gain to "
                              f"{len(promoted)} splice checkpoint(s): "
                              + ", ".join(repr(name) for name in promoted)),
                      flush=True)
        # Ranking uses centre-to-centre distance; the visible value must
        # match the signed pre-finish door edge gap shown by named splices.
        old_gap = pre_finish_exit_edge_distance_text(level, previous_evaluation)
        new_gap = pre_finish_exit_edge_distance_text(level, checked)
        _print_best_line(message(f"new verified absolute best: "
                                 f"{len(packed)} frames; exit distance "
                                 f"{old_gap} -> {new_gap} px; saved"),
                         color=color)

    def progress(update: AutoProgress) -> None:
        if update.phase == "baseline":
            return
        print(message(f"{update.phase}: {update.message}"), flush=True)

    campaign = optimise_autonomous_campaign(
        level, best, config, workers=args.workers,
        runs=0, stagnation_runs=args.auto_splice_global_auto_stagnation_rounds,
        stagnation_distance_threshold=0.1,
        stagnation_small_gain_min_remaining=2 if final_pass else 0,
        progress=progress,
        best_callback=publish, status=lambda line: print(message(line), flush=True),
        level_identifier=level_identifier)
    # A normally returned campaign can have a final leader not reported by its
    # callback (e.g. at the last round boundary); apply the same save gate.
    publish(campaign.result.best)
    print(message(f"{'interrupted' if campaign.interrupted else 'complete'}: "
                  f"{campaign.completed_runs} Auto round(s), "
                  f"{published} verified absolute improvement(s) saved"), flush=True)
    if campaign.interrupted:
        # Keep the outer round uncommitted: resume retries its last splice
        # round and the interrupted global pass, never skipping Auto.
        raise KeyboardInterrupt
    return winner


def main() -> None:
    args = parse_arguments()
    if args.mode == "dump-player":
        from nv14_dump import run_player_dump

        return run_player_dump(args)
    if args.mode == "encode-video":
        from nv14_video import run_video_encode

        return run_video_encode(args)
    mode_configs = getattr(args, "_mode_configs", None)
    if mode_configs is None:
        mode_configs = build_mode_configs(args)
    common_config = mode_configs.common
    local_config = mode_configs.local
    jump_pattern_config = mode_configs.jump_pattern
    input_path = common_config.input_path
    output_path = common_config.output_path
    replay_output_path = common_config.replay_output_path
    if getattr(args, "register", None) is not None and getattr(args, "auto_ls_splice", False):
        raise SystemExit("--register and -l are separate read/write operations")
    if getattr(args, "auto_ls_splice", False) and not (
        args.mode == "auto" and args.auto_random_splice and args.auto_splice_mode == "user"
    ):
        raise SystemExit("-l/--ls-splice/--ls-splices requires named multi-splicer Auto mode with splice files")
    if args.mode == "auto" and args.check_splice is not None and not args.check_splices:
        raise SystemExit("--check-splice requires --check-splices")
    if args.mode == "auto" and args.check_splices:
        if not args.auto_splice_files and args.check_splice is None:
            _print_check_line(
                "[check:error] --check-splices needs a named splice route or "
                "--check-splice NAME", feasible=False, color=common_config.color,
                error=True)
            raise SystemExit(1)
    _apply_no_splice_propagation(args)
    # Listing saved checkpoints is read-only, and must take precedence over
    # merge/search settings inherited from TOML or supplied on the CLI.
    # In particular, a persistent merge-only=true must never block `-l`.
    summary_only = bool(getattr(args, "auto_ls_splice", False))
    # A stage selector requests normal stage optimisation, even if a reusable
    # [multi-splicer] config enables standalone --merge/--repair/--retime-gains.
    # This is intentionally independent of TOML vs CLI origin: mixing the
    # switches must not block a more specific --start-at-splice request.
    stage_selection = bool(args.mode == "auto" and (
        getattr(args, "auto_splice_start", None) or
        getattr(args, "auto_splice_stop", None) or
        getattr(args, "auto_splice_from_best", None) or
        getattr(args, "auto_splice_reference", None) is not None))
    standalone_mode = not (summary_only or stage_selection)
    repair_only = bool(getattr(args, "auto_splice_merge_repair_only", False)) and standalone_mode
    repair_at_end = bool(getattr(args, "auto_splice_merge_repair_at_end", False)) and not summary_only
    # Retiming is a normal search feature for a selected splice too. Only
    # explicit CLI --retime-gains without a stage selector is standalone.
    retime_gains = (bool(getattr(args, "auto_splice_merge_retime_gains", False))
                    and (standalone_mode or bool(getattr(args, "auto_splice_single", None))))
    # TOML merge-retime-gains=true enables a search *feature*, not the
    # standalone --retime-gains mode. Preserve the existing TOML merge-only and
    # repair-only switches, but require an explicit CLI --retime-gains for a
    # retime-only pass; otherwise run the normal named-splice search.
    retime_only_requested = (
        "auto_splice_merge_retime_gains" in
        getattr(args, "_cli_explicit_options", frozenset())
    )
    merge_only = (standalone_mode and (
        getattr(args, "auto_splice_merge_only", False) or repair_only or
        (retime_gains and retime_only_requested)))
    vvfast_search = (args.mode == "auto" and args.auto_splice_speed == "vvfast"
                     and not (summary_only or merge_only or args.check_splices or
                              getattr(args, "register", None) is not None))
    if vvfast_search:
        if not (args.auto_random_splice and args.auto_splice_mode == "user" and
                args.auto_splice_files):
            raise SystemExit("vvfast requires named splices")
        if args.auto_splice_from_best is not None or args.auto_splice_reference is not None:
            raise SystemExit("vvfast uses only the supplied input replay")
        args.auto_runs = 1
        args.auto_stagnation_runs = 0
        args.auto_splice_rounds = 1
        args.auto_splice_round_speeds = ()
        args.auto_splice_stagnation_rounds = 0
        args.auto_splice_auto_stagnation_rounds = 0
        args.auto_splice_local_stagnation_rounds = 0
        args.auto_splice_use_current_run = True
        args.auto_splice_each_best = False
        args.auto_splice_merge_bests = False
        args.auto_splice_merge_repair_at_end = False
        args.auto_splice_merge_retime_gains = False
        args.auto_splice_no_inter_round_auto = True
        repair_at_end = retime_gains = False
    announce_stage_selection = bool(stage_selection and not summary_only and (
        args.auto_splice_merge_only or args.auto_splice_merge_repair_only or
        args.auto_splice_merge_retime_gains))
    if (repair_only or repair_at_end) and not (args.mode == "auto" and
            args.auto_random_splice and args.auto_splice_mode == "user" and
            args.auto_splice_files):
        raise SystemExit("splice merge repair requires named multi-splicer Auto mode")
    if merge_only and args.auto_splice_skip_startup_merge:
        raise SystemExit("--skip-startup-merge cannot be combined with standalone --merge/--repair/--retime-gains")
    if merge_only:
        # Standalone fast merge and standalone bridge repair both take priority
        # over a persistent [multi-splicer] merge-repair-at-end setting. There
        # is no normal search end in either mode, so do not run end repairs.
        repair_at_end = False
    if merge_only:
        if not (args.mode == "auto" and args.auto_random_splice and
                args.auto_splice_mode == "user" and args.auto_splice_files):
            raise SystemExit("--splice-merge-only requires named multi-splicer Auto mode with splice files")
    try:
        source = _load_source(
            input_path,
            levels_file_path=common_config.levels_file_path,
            explicit_level_id=common_config.level_id,
            ltm_postroll=common_config.ltm_postroll,
            probe_ltm_neutral_tail=args.mode == "auto",
        )
    except LtmError as exc:
        if args.mode == "auto" and args.check_splices:
            _print_check_line(f"[check:error] {exc}", feasible=False,
                              color=common_config.color, error=True)
            raise SystemExit(1) from exc
        raise SystemExit(str(exc)) from exc
    combined = source.combined
    run_level_label = source.level_id or common_config.input_path.stem
    if announce_stage_selection:
        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:mode] "
              "stage selection overrides standalone merge/repair/retiming mode; "
              "running selected splice search", flush=True)
    if getattr(args, "register", None) is not None and output_path is None:
        raise SystemExit("--register requires --output to locate its persistent comparison file")
    # Registration is a dedicated command, not an optimisation run.  Snapshot
    # one editor branch before searching, touching neither best LTM nor splices.
    if getattr(args, "register", None) is not None:
        from nv14_registered_baseline import registered_path, write_registered_run
        requested = args.register.strip().lower()
        if requested == "inputs" or requested == "0":
            branch = 0
        elif requested.isdecimal() and int(requested) > 0:
            branch = int(requested)
        else:
            raise SystemExit("--register expects inputs or a non-negative numeric LTM branch (e.g. 9)")
        if source.ltm_movie is None:
            raise SystemExit("--register requires an LTM input")
        try:
            movie = (source.ltm_movie if branch == 0 else
                     LtmMovie.load(input_path, postroll_frames=common_config.ltm_postroll,
                                   branch=branch))
            snapshot = tuple(editable_frames(movie.replay_frames))
            registration = registered_path(output_path)
            if _paths_alias(registration, input_path) or _paths_alias(registration, output_path):
                raise ValueError("registered comparison path conflicts with an input/output movie")
            write_registered_run(registration, level_id=source.level_id,
                                 level_string=combined.level_string,
                                 branch=branch, frames=snapshot)
        except (LtmError, OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:register] "
              f"registered {'inputs' if branch == 0 else f'inputs{branch}'} "
              f"({len(snapshot)} frames) as comparison in {registration}; "
              "no search or checkpoint changes", flush=True)
        return

    if source.ltm_movie is not None and source.ltm_movie.warning is not None:
        print(f"warning: {source.ltm_movie.warning}", file=sys.stderr)
    simulate_enemies = (
        (args.mode == "auto" or (local_config is not None and local_config.search == "population"))
        if common_config.simulate_enemies is None
        else common_config.simulate_enemies
    )
    # Full-run verification retains guards when any named splice needs them.
    # Each named stage separately constructs its selected physics world.
    try:
        if not getattr(args, "check_splices", False):
            simulate_enemies = _named_splice_enemy_simulation(args, simulate_enemies)
    except (ValueError, OSError, tomllib.TOMLDecodeError) as exc:
        raise SystemExit(str(exc)) from exc
    level = parse_level_string(
        combined.level_string,
        simulate_enemies=simulate_enemies,
    )
    if (args.mode == "auto" and
            getattr(args, "auto_splice_mode", None) == "user" and
            not getattr(args, "auto_ls_splice", False)):
        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:physics] final-run simulate-enemies="
              f"{str(simulate_enemies).lower()} (individual stages may differ)",
              flush=True)

    if args.list_objects:
        print(format_level_objects(level))
        return
    if args.mode == "auto" and args.check_splices:
        # Must run before mandatory output-path checks, checkpoint loading,
        # cleanup, and any merge/repair/search dispatch.
        replay_to_check = decode_complex_replay(combined.replay_string)
        if source.promote_ltm_neutral_tail:
            assert source.ltm_movie is not None
            try:
                replay_to_check = ComplexReplay(
                    _probe_auto_ltm_completion_tail(level, source.ltm_movie))
            except (RuntimeError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc
        try:
            alternate_frames = None
            if (args.auto_splice_alt_branch and args.auto_splice_alt_route and
                    (args.check_splice is None or
                     args.check_splice in args.auto_splice_alt_route)):
                if source.ltm_movie is None:
                    raise ValueError("[multi-splicer] branch requires an LTM input movie")
                try:
                    alternate_movie = LtmMovie.load(
                        input_path, postroll_frames=common_config.ltm_postroll,
                        branch=args.auto_splice_alt_branch)
                except LtmError as exc:
                    raise ValueError(
                        f"cannot read alternate route inputs{args.auto_splice_alt_branch}: "
                        f"{exc}") from exc
                alternate_frames = tuple(editable_frames(alternate_movie.replay_frames))
            all_feasible = _check_input_splices(
                level, replay_to_check.frames, args, color=common_config.color,
                alternate_frames=alternate_frames)
        except (ValueError, RuntimeError, OSError, tomllib.TOMLDecodeError) as exc:
            _print_check_line(f"[check:error] {exc}", feasible=False,
                              color=common_config.color, error=True)
            raise SystemExit(1) from exc
        if not all_feasible:
            raise SystemExit(1)
        return

    if common_config.output_path is None:
        if getattr(args, "auto_ls_splice", False):
            raise SystemExit("--ls-splice requires --output (the existing final-replay path) "
                             "to locate saved splice checkpoints")
        raise SystemExit("--output is required unless --list-objects is used")
    assert output_path is not None
    if source.ltm_movie is not None and output_path.suffix.lower() != ".ltm":
        raise SystemExit("an .ltm input requires an .ltm --output path")
    if source.ltm_movie is None and output_path.suffix.lower() == ".ltm":
        raise SystemExit(
            "a combined text input cannot create an .ltm output without an LTM template"
        )


    auto_parent_sources: list[tuple[Path, _LoadedSource]] = []
    if args.mode == "auto" and not (getattr(args, "auto_ls_splice", False) or merge_only):
        for parent_number, parent_path in enumerate(args.auto_parents, start=2):
            try:
                parent_source = _load_source(
                    parent_path,
                    levels_file_path=(
                        common_config.levels_file_path
                        if parent_path.suffix.lower() == ".ltm"
                        else None
                    ),
                    explicit_level_id=(
                        common_config.level_id
                        if parent_path.suffix.lower() == ".ltm"
                        else None
                    ),
                    ltm_postroll=(
                        common_config.ltm_postroll
                        if parent_path.suffix.lower() == ".ltm"
                        else None
                    ),
                    probe_ltm_neutral_tail=(
                        parent_path.suffix.lower() == ".ltm"
                    ),
                )
            except LtmError as exc:
                raise SystemExit(
                    f"could not load auto parent #{parent_number} "
                    f"{parent_path}: {exc}"
                ) from exc
            if parent_source.combined.level_string != combined.level_string:
                raise SystemExit(
                    f"auto parent #{parent_number} {parent_path} is not for "
                    "exactly the same level as positional INPUT"
                )
            if (
                parent_source.ltm_movie is not None
                and parent_source.ltm_movie.warning is not None
            ):
                print(
                    f"warning: auto parent #{parent_number}: "
                    f"{parent_source.ltm_movie.warning}",
                    file=sys.stderr,
                )
            auto_parent_sources.append((parent_path, parent_source))

    try:
        _validate_output_paths(
            input_path,
            output_path,
            replay_output_path,
        )
        _validate_levels_output_paths(
            source.levels_file_path,
            output_path,
            replay_output_path,
        )
        for parent_path, parent_source in auto_parent_sources:
            _validate_output_paths(
                parent_path,
                output_path,
                replay_output_path,
            )
            _validate_levels_output_paths(
                parent_source.levels_file_path,
                output_path,
                replay_output_path,
            )
        if args.mode == "auto":
            if args.auto_resume and args.auto_checkpoint is None:
                raise ValueError(
                    "--auto-resume requires --auto-checkpoint FILE"
                )
            if args.auto_checkpoint is not None:
                protected_paths: list[tuple[str, Path | None]] = [
                    ("input", input_path),
                    ("output", output_path),
                    ("replay output", replay_output_path),
                    ("levels file", source.levels_file_path),
                ]
                for parent_number, (parent_path, parent_source) in enumerate(
                    auto_parent_sources,
                    start=2,
                ):
                    protected_paths.extend(
                        (
                            (f"auto parent #{parent_number}", parent_path),
                            (
                                f"auto parent #{parent_number} levels file",
                                parent_source.levels_file_path,
                            ),
                        )
                    )
                _validate_auto_checkpoint_path(
                    args.auto_checkpoint,
                    protected_paths,
                )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.mode != "auto" and (
        (local_config is not None and local_config.target_frame is None)
        or (jump_pattern_config is not None and jump_pattern_config.target_frame is None)
    ):
        raise SystemExit(
            "--target-frame is required for local and jump-pattern unless "
            "--list-objects is used"
        )

    replay = decode_complex_replay(combined.replay_string)
    recorded_summary_frames = tuple(replay.frames) if summary_only else None
    if source.promote_ltm_neutral_tail:
        assert source.ltm_movie is not None
        try:
            replay = ComplexReplay(
                _probe_auto_ltm_completion_tail(level, source.ltm_movie)
            )
        except (RuntimeError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
    source_frames = editable_frames(replay.frames)
    retimed_frames = source_frames
    applied_retimes: list[RetimeMutation] = []
    for spec_index, (start_spec, delta) in enumerate(
            () if getattr(args, "auto_ls_splice", False) else common_config.retime, start=1):
        transitions = input_transition_frames(retimed_frames)
        if not transitions:
            raise SystemExit("cannot retime a replay with no input transitions")
        suffix_start = transitions[0] if start_spec == "whole" else start_spec
        mutation = RetimeMutation(int(suffix_start), delta)
        try:
            retimed_frames = apply_suffix_retime(retimed_frames, mutation)
        except ValueError as exc:
            raise SystemExit(f"invalid --retime #{spec_index}: {exc}") from exc
        applied_retimes.append(mutation)
        print(
            f"retime {spec_index}: suffix transition {mutation.suffix_start} "
            f"{mutation.delta:+d} frame(s)"
        )
    # A cut-off replay implicitly holds no buttons after its last input.
    # Materialise neutral ticks through the inclusive target frame so Local
    # and endpoint Auto can both optimise and verify an otherwise absent tail.
    # Also pad the reference, which is used to score the baseline. Completed-
    # run Auto is deliberately unaffected: its replay length is significant.
    target = None
    tail_mode = None
    if args.mode == "local" and local_config is not None:
        target = local_config.target_frame
        tail_mode = "local"
    elif (args.mode == "auto" and not args.auto_random_splice
          and args.auto_objective not in AUTO_OBJECTIVES):
        target = args.auto_target_frame
        tail_mode = "auto:goal"
    if target is not None and target >= 0:
        needed = target + 1
        source_frames = source_frames + [InputFrame()] * max(0, needed - len(source_frames))
        extra = max(0, needed - len(retimed_frames))
        if extra:
            retimed_frames = retimed_frames + [InputFrame()] * extra
            print(f"{tail_mode}: appended {extra} neutral input frame(s) through frame {target}")
    replay = ComplexReplay(retimed_frames)

    auto_parent_frames: list[tuple[InputFrame, ...]] = []
    for parent_number, (_parent_path, parent_source) in enumerate(
        auto_parent_sources,
        start=2,
    ):
        parent_replay = decode_complex_replay(parent_source.combined.replay_string)
        if parent_source.promote_ltm_neutral_tail:
            assert parent_source.ltm_movie is not None
            try:
                parent_replay = ComplexReplay(
                    _probe_auto_ltm_completion_tail(
                        level,
                        parent_source.ltm_movie,
                    )
                )
            except (RuntimeError, ValueError) as exc:
                raise SystemExit(
                    f"could not probe auto parent #{parent_number} "
                    f"neutral tail: {exc}"
                ) from exc
        parent_retimed_frames = editable_frames(parent_replay.frames)
        for spec_index, (start_spec, delta) in enumerate(
            common_config.retime,
            start=1,
        ):
            transitions = input_transition_frames(parent_retimed_frames)
            if not transitions:
                raise SystemExit(
                    f"cannot apply --retime #{spec_index} to auto parent "
                    f"#{parent_number}: replay has no input transitions"
                )
            suffix_start = transitions[0] if start_spec == "whole" else start_spec
            mutation = RetimeMutation(int(suffix_start), delta)
            try:
                parent_retimed_frames = apply_suffix_retime(
                    parent_retimed_frames,
                    mutation,
                )
            except ValueError as exc:
                raise SystemExit(
                    f"invalid --retime #{spec_index} for auto parent "
                    f"#{parent_number}: {exc}"
                ) from exc
        auto_parent_frames.append(tuple(parent_retimed_frames))

    if args.mode == "auto" and args.auto_random_splice:
        from nv14_replay import identical_replay_physics

        def encode_splice_replay(frames):
            # Named splice continuations are cleaned against their own *scored*
            # stage goals by stage_export/stage_checkpoint/save_frontier. Do not
            # run a second, unbounded cleanup when publishing their final or
            # provisional output: post-goal Shift is user input, even if idle.
            if args.auto_splice_mode == "user":
                return encode_complex_replay(frames)
            if target_goal is not None:
                from nv14_endpoint import EndpointEvaluator
                from nv14_user_splice import _materialise_splice_tail
                scored = EndpointEvaluator(level, target_goal).evaluate(
                    _materialise_splice_tail(frames, target_goal.target_frame))
                if not scored.feasible:
                    return encode_complex_replay(frames)
                last_editable = scored.frame
            else:
                # Speedrun outputs are canonically completed. Protect any
                # serialized continuation after the actual finish as well.
                checked = evaluate_replay_with_sentinel(level, frames)
                if not checked.valid or checked.finish_tick is None:
                    return encode_complex_replay(frames)
                if checked.finish_tick == len(frames):
                    return encode_complex_replay(clean_ineffective_air_jumps(
                        level, frames, completed_run=True))
                last_editable = checked.finish_tick
            return encode_complex_replay(clean_ineffective_air_jumps(
                level, frames, editable_ranges=((0, last_editable),),
                terminal_goal_frame=last_editable))

        def encode_named_final_replay(frames):
            # Named stage/frontier outputs still use the protected prefix
            # cleanup. Only the separate full-run output is terminal.
            if (getattr(args, "_single_hybrid_mode", False) or
                    args.auto_splice_single is not None or args.auto_splice_stop is not None):
                return encode_splice_replay(frames)
            return encode_complex_replay(clean_ineffective_air_jumps(
                level, frames, completed_run=True))

        if (args.auto_splice_mode == "user" and not getattr(args, "_both_mode", False)
                and _find_option_paths(sys.argv[1:], "--goal-config")):
            raise SystemExit("user splice mode uses its own named goal files; omit --goal-config")
        target_goal = None
        target_start, target_end = 0, None
        if (args.auto_splice_mode != "user"
                and args.auto_objective != AUTO_OBJECTIVE_SPEEDRUN):
            try:
                target_goal, target_start, target_end = _auto_goal_from_options(
                    level, replay.frames, args)
            except (ValueError, RuntimeError) as exc:
                raise SystemExit(str(exc)) from exc
        if not args.auto_ls_splice and (args.auto_parents or args.auto_checkpoint or args.auto_resume):
            raise SystemExit("random splice does not support auto parents or checkpoint/resume")
        try:
            if args.auto_splice_mode == "user":
                from nv14_user_splice import optimise_user_splices
                directory = _named_splice_directory(args)
                if args.auto_splice_skip_alt_route:
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                          "skip-alt-route enabled: using primary route only", flush=True)
                from nv14_registered_baseline import registered_path, load_registered_run
                try:
                    registered_frames = load_registered_run(
                        registered_path(output_path), level_id=source.level_id,
                        level_string=combined.level_string)
                except ValueError as exc:
                    raise ValueError(str(exc)) from exc
                stages = _load_named_splice_stages(level, replay.frames, args,
                                                   directory, args.auto_splice_files)
                alternate_stages = (_load_named_splice_stages(
                    level, replay.frames, args, directory, args.auto_splice_alt_route)
                    if args.auto_splice_alt_route else ())
                alt_branch_frames = None
                if (alternate_stages and args.auto_splice_alt_branch and
                        not (summary_only or merge_only or args.auto_splice_single)):
                    if source.ltm_movie is None:
                        raise ValueError("[multi-splicer] branch requires an LTM input movie")
                    try:
                        alt_movie = LtmMovie.load(
                            input_path, postroll_frames=common_config.ltm_postroll,
                            branch=args.auto_splice_alt_branch)
                    except LtmError as exc:
                        raise ValueError(f"cannot read alternate route inputs"
                                         f"{args.auto_splice_alt_branch}: {exc}") from exc
                    alt_branch_frames = tuple(editable_frames(alt_movie.replay_frames))
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                          f"alternate route input: inputs{args.auto_splice_alt_branch} "
                          f"({len(alt_branch_frames)} replay frames); "
                          "primary route retains inputs", flush=True)
                # A --start-at-splice name may belong only to the alternate
                # route. In that case search its suffix (including the shared
                # rejoin and end) rather than trying to index it in the primary
                # route. Never launch the unrelated primary branch first.
                # Shared names retain the existing interleaved-route behavior.
                selected = args.auto_splice_start
                if alternate_stages and not args.auto_ls_splice and selected is not None:
                    available = {stage.name for stage in (*stages, *alternate_stages)}
                    if selected not in available:
                        raise ValueError(
                            f"start splice {selected!r} is not in either named route; "
                            f"available splices: {', '.join(sorted(available))}")
                # An alternate-only stop, like an alternate-only start, selects
                # that branch as the active search route. Shared stop names
                # retain the interleaved primary/alternate route campaign.
                stop_selected = args.auto_splice_stop
                primary_route_names = tuple(stage.name for stage in stages)
                alternate_route_names = tuple(stage.name for stage in alternate_stages)
                if alternate_stages and not args.auto_ls_splice and stop_selected is not None:
                    available = set(primary_route_names) | set(alternate_route_names)
                    if stop_selected not in available:
                        raise ValueError(
                            f"stop splice {stop_selected!r} is not in either named route; "
                            f"available splices: {', '.join(sorted(available))}")
                stop_selects_alternate = _start_selects_alternate_route(
                    primary_route_names, alternate_route_names, stop_selected)
                start_selects_alternate = _start_selects_alternate_route(
                    primary_route_names, alternate_route_names, selected)
                if (stop_selects_alternate and selected is not None and
                        selected not in alternate_route_names):
                    raise ValueError("--stop-at-splice on the alternate route cannot "
                                     "be combined with a primary-only start splice")
                if (alternate_stages and not args.auto_ls_splice and
                        (start_selects_alternate or stop_selects_alternate)):
                    stages, alternate_stages = alternate_stages, ()
                    if alt_branch_frames is not None:
                        # A selected alternate-only route must not seed from inputs.
                        replay = ComplexReplay(alt_branch_frames)
                    boundary = (f"--start-at-splice {selected!r}" if start_selects_alternate
                                else f"--stop-at-splice {stop_selected!r}")
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                          f"{boundary} selects the alternate route; "
                          "searching its selected stages", flush=True)
                if args.auto_splice_single is not None:
                    # All stages on the selected route are still loaded for
                    # saved candidates, suffix merges and reporting, but there
                    # must never be a second route search (or a later stage).
                    if args.auto_splice_single not in {stage.name for stage in stages}:
                        available = {stage.name for stage in (*stages, *alternate_stages)}
                        raise ValueError(f"single splice {args.auto_splice_single!r} not in named route; "
                                         f"available: {', '.join(sorted(available))}")
                    alternate_stages = ()
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:mode] "
                          f"single splice {args.auto_splice_single!r}: search only this stage; "
                          "other stages are checkpoint/propagation sources", flush=True)
                if vvfast_search and alternate_stages:
                    alternate_stages = ()
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:vvfast:route] "
                          "one selected route; skipping alternate route", flush=True)
                all_stages = tuple({stage.name: stage for stage in
                                    (*stages, *alternate_stages)}.values())
                all_names = tuple(stage.name for stage in all_stages)
                if (alternate_stages and not (summary_only or merge_only) and
                        args.auto_runs == 0):
                    raise SystemExit("alt-route requires finite --auto-runs: "
                                     "an unlimited primary campaign would never reach "
                                     "the alternate route")
                stage_outputs = _user_splice_output_paths(
                    all_names, output_path, replay_output_path,
                    protected_paths=(("input", input_path),
                                     ("TOML config", args.config),
                                     ("splice config", args.splice_config),
                                     ("levels file", source.levels_file_path),
                                     *((f"splice goal {name}", path) for name, path in
                                       _resolve_named_splice_files(directory, all_names))),
                )

                # Restore best stage checkpoints and their small diverse frontier
                # sidecars before searching. Every stored replay is reverified
                # under the current stage goals in optimise_user_splices.
                reporting_stage_bodies = {} if summary_only else None
                saved_stage_candidates = _load_user_splice_checkpoints(
                    stage_outputs, output_path, replay_output_path, level_identifier=run_level_label,
                    reporting_bodies=reporting_stage_bodies)
                saved_stage_frontiers = ({} if args.auto_ls_splice else
                                         _load_user_splice_frontiers(
                                             level, all_stages, stage_outputs, level_identifier=run_level_label))
                for stage_name, main_pair in stage_outputs.items():
                    archive_path = _user_splice_frontier_path(main_pair[0])
                    for title, protected in (("input", input_path),
                                             ("output", output_path),
                                             ("replay output", replay_output_path),
                                             ("config", args.config),
                                             ("splice config", args.splice_config),
                                             ("levels file", source.levels_file_path),
                                             *((f"stage {name}", path)
                                               for name, pair in stage_outputs.items()
                                               for path in pair if path is not None)):
                        if protected is not None and _paths_alias(archive_path, protected):
                            raise ValueError(f"frontier path {archive_path} conflicts with {title}")

                def save_frontier(name: str, frames: tuple[tuple[InputFrame, ...], ...]) -> None:
                    path = _user_splice_frontier_path(stage_outputs[name][0])
                    stage = next(item for item in all_stages if item.name == name)
                    document = _user_splice_frontier_identity(level, stage)
                    goal, stage_level = hybrid_stage_context(name)
                    if vvfast_search:
                        stage_level = level
                    from nv14_endpoint import EndpointEvaluator
                    from nv14_user_splice import _materialise_splice_tail
                    evaluator = EndpointEvaluator(stage_level, goal)
                    published = []
                    for item in frames:
                        # Frontiers are replay continuations, not just stage
                        # scores: never rewrite their original post-goal keys.
                        scored = evaluator.evaluate(
                            _materialise_splice_tail(item, goal.target_frame))
                        canonical = (clean_ineffective_air_jumps(
                            level, item, editable_ranges=((0, scored.frame),),
                            terminal_goal_frame=scored.frame)
                            if scored.feasible else tuple(item))
                        if (canonical != tuple(item) and stage_level is not level and
                                not identical_replay_physics(stage_level, item, canonical)):
                            canonical = item
                        published.append(encode_complex_replay(canonical))
                    document["replays"] = published
                    _atomic_write_text(path, json.dumps(document, separators=(",", ":")) + "\n")
                if not args.auto_ls_splice:
                    for stage_name, candidates in saved_stage_candidates.items():
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:resume] {stage_name!r}: "
                              f"read {len(candidates)} distinct saved replay(s)", flush=True)
                # The alternate LTM name shares the replay output basename.
                # Collision checks cover it before the first checkpoint write.
                alias_outputs = {}
                for stage_name in stage_outputs:
                    alias = _user_splice_alias_ltm_path(
                        output_path, replay_output_path, stage_name)
                    if alias is not None and source.ltm_movie is not None:
                        for label, protected in (("input", input_path),
                                                 ("config", args.config),
                                                 ("splice config", args.splice_config),
                                                 ("final output", output_path),
                                                 ("final replay", replay_output_path),
                                                 *((f"splice {key} output", path)
                                                   for key, pair in stage_outputs.items()
                                                   for path in pair if path is not None)):
                            if protected is not None and _paths_alias(alias, protected):
                                raise ValueError(f"splice LTM alias {alias} conflicts with {label}")
                        alias_outputs[stage_name] = alias

                # Standalone Hybrid publishes its own live session leader even
                # when an older, better stage checkpoint already exists. Keep
                # this scratch output distinct from both the absolute stage
                # checkpoint and the verified completed-run output.
                hybrid_session_outputs = {}
                if (vvfast_search or getattr(args, "_single_hybrid_mode", False)) and not (summary_only or merge_only):
                    session_suffix = ".vvfast.session" if vvfast_search else ".session"
                    protected = [("input", input_path),
                                 ("output", output_path),
                                 ("replay output", replay_output_path),
                                 ("config", args.config),
                                 ("splice config", args.splice_config),
                                 ("levels file", source.levels_file_path)]
                    protected.extend((f"stage {key}", path)
                                     for key, pair in stage_outputs.items()
                                     for path in pair if path is not None)
                    protected.extend((f"stage {key} alias", path)
                                     for key, path in alias_outputs.items())
                    names = tuple(f"{name}{session_suffix}" for name in all_names)
                    distinct = _user_splice_output_paths(
                        names, output_path, replay_output_path, protected_paths=protected)
                    hybrid_session_outputs = {
                        name: distinct[f"{name}{session_suffix}"] for name in all_names}
                    # A prior session's file must not masquerade as a result of
                    # this invocation if no new candidate is found.
                    for paths in hybrid_session_outputs.values():
                        for path in paths:
                            if path is not None:
                                path.unlink(missing_ok=True)

                # Named stage outputs are section checkpoints, not shortened
                # completed movies. Keep the invocation's downstream N controls
                # even when a merge/search supplies a short replay for this stage.
                # The active history changes to inputsN during alternate phases.
                # Auto's completion probe may already have trimmed replay.frames
                # to the first finish tick. Use the raw LTM input history when
                # available: it is the only reliable source of post-goal N keys.
                original_checkpoint_inputs = tuple(editable_frames(
                    alt_branch_frames
                    if alt_branch_frames is not None and
                    (start_selects_alternate or stop_selects_alternate)
                    else (source.ltm_movie.replay_frames if source.ltm_movie is not None
                          else replay.frames)))
                checkpoint_suffix_source = [original_checkpoint_inputs]
                hybrid_stage_worlds = {level.simulate_enemies: level}
                def hybrid_stage_context(name: str):
                    stage = next(item for item in all_stages if item.name == name)
                    enabled = (level.simulate_enemies if stage.simulate_enemies is None
                               else stage.simulate_enemies)
                    if enabled not in hybrid_stage_worlds:
                        hybrid_stage_worlds[enabled] = parse_level_string(
                            level.source_level_string, simulate_enemies=enabled)
                    return stage.goal, hybrid_stage_worlds[enabled]

                def stage_checkpoint(name: str, frames):
                    cleaned = tuple(frames)
                    goal, stage_level = hybrid_stage_context(name)
                    if vvfast_search:
                        stage_level = level
                    from nv14_endpoint import EndpointEvaluator
                    from nv14_user_splice import _materialise_splice_tail
                    evaluator = EndpointEvaluator(stage_level, goal)
                    # The incoming stage replay may have been trimmed at an
                    # early finish. Neutral ticks after completion are only an
                    # evaluation workspace; the saved LTM needs the original
                    # continuation after the actual goal tick.
                    scored = evaluator.evaluate(
                        _materialise_splice_tail(cleaned, goal.target_frame))
                    if not scored.feasible:
                        raise ValueError(f"stage {name!r} no longer meets its goal")
                    through = scored.frame + goal.survive_after_goal
                    if goal.velocity_frames is not None:
                        through = max(through, goal.velocity_frames[1])
                    original = cleaned if vvfast_search else checkpoint_suffix_source[0]
                    protected = _materialise_splice_tail(cleaned, through)
                    restored = (protected[:through + 1] + original[through + 1:])
                    checked = evaluator.evaluate(
                        _materialise_splice_tail(restored, goal.target_frame))
                    if (not checked.feasible or checked.frame != scored.frame or
                            checked.objective_key != scored.objective_key):
                        raise ValueError(
                            f"cannot preserve original post-goal inputs for stage {name!r} "
                            "without changing the verified goal result")
                    # Cleanup must not cross the actual goal arrival. The
                    # restored suffix is deliberate user input, even when an
                    # equivalent physics trace makes its Shift holds look idle.
                    canonical = clean_ineffective_air_jumps(
                        level, restored, editable_ranges=((0, scored.frame),),
                        terminal_goal_frame=scored.frame)
                    if canonical != restored:
                        if (stage_level is not level and not identical_replay_physics(
                                stage_level, restored, canonical)):
                            return restored
                        rechecked = evaluator.evaluate(
                            _materialise_splice_tail(canonical, goal.target_frame))
                        if (not rechecked.feasible or rechecked.frame != scored.frame or
                                rechecked.objective_key != scored.objective_key):
                            return restored
                    return canonical

                # Seed trials are independent of whether a checkpoint wins.
                # Preserve them across restarts; each source record refers to
                # one exact checkpoint prefix hash, so old attempts cannot be
                # confused with newer gains at that same splice name.
                stage_trials = _load_user_splice_seed_trials(stage_outputs)

                def record_stage_seed(name: str, source_name: str | None,
                                      source_prefix_id: str | None) -> None:
                    entry = stage_trials.setdefault(name, {
                        "version": 1, "observed": True, "sources": {}})
                    entry["observed"] = True
                    sources = entry.setdefault("sources", {})
                    if source_name is not None and source_prefix_id is not None:
                        if sources.get(source_name) == source_prefix_id:
                            return
                        sources[source_name] = source_prefix_id
                    _atomic_write_text(_user_splice_trials_path(stage_outputs[name][0]),
                                       json.dumps(entry, sort_keys=True) + "\n")

                def record_stage_provenance(name: str,
                                            origin: Mapping[str, object]) -> None:
                    main = stage_outputs[name][0]
                    record = {"version": 1, "source": origin.get("source", "unknown"),
                              "ancestors": origin.get("ancestors", {}),
                              "movie_sha256": hashlib.sha256(main.read_bytes()).hexdigest()}
                    _atomic_write_text(_user_splice_provenance_path(main),
                                       json.dumps(record, sort_keys=True) + "\n")

                checked_historical_stages = set()

                def save_stage_best(name: str, frames: tuple[InputFrame, ...],
                                    *, from_global_auto: bool = False) -> None:
                    main_path, packed_path = stage_outputs[name]
                    # A readable but route-incompatible completed historical
                    # checkpoint is not a valid active record. Preserve its
                    # original movie and companion before replacing them.
                    if completion_control_refs and name not in checked_historical_stages:
                        checked_historical_stages.add(name)
                        old_candidates = _load_user_splice_checkpoints(
                            {name: (main_path, packed_path)}, output_path, replay_output_path,
                            level_identifier=run_level_label).get(name, ())
                        for old in old_candidates:
                            evaluated = evaluate_replay_with_sentinel(level, old)
                            if (evaluated.valid and evaluated.finish_tick is not None and
                                    not _route_compatible(completion_control_refs, evaluated)):
                                _backup_incompatible_route_files(
                                    main_path, packed_path, alias_outputs.get(name))
                                break
                    # Global Auto's input is a verified completed movie. Preserve
                    # its actual continuation, rather than restoring the original
                    # post-goal suffix from the stage-search input. Verify and
                    # compare its goal under full physics before calling here.
                    replay_text = encode_complex_replay(
                        tuple(editable_frames(frames)) if from_global_auto
                        else stage_checkpoint(name, frames))
                    _protect_unreadable_splice_output(main_path, level_identifier=run_level_label)
                    _protect_unreadable_splice_output(packed_path, level_identifier=run_level_label)
                    if (source.ltm_movie is not None and packed_path is not None
                            and not from_global_auto):
                        # An LTM may regard trailing neutral ticks as implicit
                        # post-roll. Save an ordinary checkpoint as it will
                        # actually load from the movie, not as the workspace.
                        # A verified Global Auto completion instead has an
                        # exact known body length, even when Shift cleanup
                        # turns its last inputs into neutral coasting ticks.
                        _write_result(source, main_path, None, replay_text)
                        loaded = LtmMovie.load(main_path)
                        try:
                            _atomic_write_text(packed_path, encode_complex_replay(
                                loaded.replay_frames) + "\n")
                        except OSError as exc:
                            raise SystemExit(f"could not write stage replay output {packed_path}: {exc}") from exc
                    else:
                        _write_result(source, main_path, packed_path, replay_text)
                    alias = alias_outputs.get(name)
                    if alias is not None:
                        # Copy the exact movie that was just written, rather
                        # than reserializing frames and risking LTM differences.
                        alias.parent.mkdir(parents=True, exist_ok=True)
                        _atomic_write_binary(alias, main_path.read_bytes())
                    # Any generic stage writer can replace a shared seam with
                    # a replay from either route. Only the route coordinator
                    # may attach a new route label to the resulting movie.
                    main_path.with_suffix('.route.json').unlink(missing_ok=True)
                    if from_global_auto:
                        record_stage_provenance(name, {
                            "source": "verified global Auto", "ancestors": {}})
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:stage-checkpoint] {name!r}: saved "
                          f"{main_path}" + (f" and {packed_path}" if packed_path else "") +
                          (" (verified global Auto completion; stage goal improved)"
                           if from_global_auto else
                           " (stage-feasible; full-run completion not required)"), flush=True)

                def promote_global_auto_splices(completed: tuple[InputFrame, ...]) -> tuple[str, ...]:
                    # Reload on each accepted Auto winner. Between global Auto
                    # passes, normal splice searches/merges may replace these
                    # checkpoint files; no stale in-memory rank is authoritative.
                    saved = _load_user_splice_checkpoints(
                        stage_outputs, output_path, replay_output_path,
                        level_identifier=run_level_label)
                    return _promote_verified_global_auto_splice_bests(
                        level, completed, all_stages, saved,
                        lambda name, movie: save_stage_best(
                            name, movie, from_global_auto=True),
                        route_references=completion_control_refs)

                def save_hybrid_session_best(name: str, frames: tuple[InputFrame, ...]) -> None:
                    main_path, packed_path = hybrid_session_outputs[name]
                    replay_text = encode_complex_replay(stage_checkpoint(name, frames))
                    # For LTM, publish a TXT replay that exactly matches what
                    # the newly written movie loads (implicit post-roll ticks
                    # can otherwise make the two files disagree).
                    if source.ltm_movie is not None and packed_path is not None:
                        _write_result(source, main_path, None, replay_text)
                        loaded = LtmMovie.load(main_path)
                        _atomic_write_text(packed_path,
                                           encode_complex_replay(loaded.replay_frames) + "\n")
                    else:
                        _write_result(source, main_path, packed_path, replay_text)
                    session_mode = "vvfast" if vvfast_search else "hybrid"
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:{session_mode}:session-checkpoint] "
                          f"{name!r}: saved {main_path}"
                          + (f" and {packed_path}" if packed_path else "")
                          + (" (carried result; stage-feasible)" if vvfast_search else
                             " (best of current Hybrid invocation; stage-feasible)"),
                          flush=True)

                splice_config = RandomSpliceConfig(
                    iterations=args.auto_splice_iterations,
                    splice_rounds=args.auto_splice_rounds,
                    splice_stagnation_rounds=args.auto_splice_stagnation_rounds,
                    splice_auto_stagnation_rounds=args.auto_splice_auto_stagnation_rounds,
                    splice_local_stagnation_rounds=args.auto_splice_local_stagnation_rounds,
                    hybrid_local_rounds=args.auto_splice_hybrid_local_rounds,
                    hybrid_auto_iterations=args.auto_splice_hybrid_auto_iterations,
                    hybrid_cycles=args.auto_splice_hybrid_cycles,
                    hybrid_stagnation_cycles=args.auto_splice_hybrid_stagnation_cycles,
                    splice_speed=args.auto_splice_speed,
                    splice_round_speeds=args.auto_splice_round_speeds,
                    live_save_best=(args.auto_splice_live_save_best or
                                    bool(getattr(args, "_single_hybrid_mode", False))),
                    search_backend=args.auto_splice_search,
                    endpoint_max_retime=args.max_retime,
                    endpoint_mutation_span=args.auto_mutation_span,
                    endpoint_route_mutations=args.auto_mutations,
                    endpoint_repair_steps=args.auto_endpoint_repair_steps,
                    endpoint_repair_lookback=args.auto_endpoint_repair_lookback,
                    endpoint_auto_mutation_share=args.auto_endpoint_auto_mutation_share,
                    endpoint_progressive_refinement=args.auto_progressive_refinement,
                    endpoint_refinement_share=args.auto_refinement_share,
                    endpoint_adaptive_refinement=args.auto_adaptive_refinement,
                    endpoint_refinement_cycle=args.auto_refinement_cycle,
                    endpoint_refinement_polish=args.auto_refinement_polish,
                    endpoint_refinement_chain_steps=args.auto_refinement_chain_steps,
                    endpoint_shared_refinement_proposals=args.auto_shared_refinement_proposals,
                    endpoint_performance_stats=args.auto_performance_stats,
                    lookback=args.auto_splice_lookback,
                    beam=args.beam, workers=max(1, args.workers),
                    repair_iterations=args.auto_splice_repair_iterations,
                    rounds=args.auto_runs, stagnation_rounds=args.auto_stagnation_runs,
                    frontier=max(1, args.auto_splice_frontier),
                    save_frontier=args.auto_splice_save_frontier,
                    stage_lookback=args.auto_splice_stage_lookback,
                    adaptive_range_lookback=args.auto_splice_adaptive_range_lookback,
                    section_warning_frames=args.auto_splice_section_warning_frames,
                    seed=(int.from_bytes(os.urandom(8), "big") if args.seed == "random"
                          else 0 if args.seed is None else int(args.seed)),
                )
                summary_frames = (original_checkpoint_inputs if vvfast_search and
                                  len(original_checkpoint_inputs) >= len(replay.frames)
                                  else replay.frames)
                recorded_full_run_frames = recorded_summary_frames
                saved_final_frames = None
                saved_final_movie = None
                if output_path.is_file():
                    # A named-splice summary compares saved intermediate bests
                    # against the *saved final replay*, not the original input.
                    try:
                        saved_final = _load_source(
                            output_path, levels_file_path=source.levels_file_path,
                            explicit_level_id=source.level_id or common_config.level_id,
                            ltm_postroll=common_config.ltm_postroll)
                    except (LtmError, OSError, ValueError) as exc:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:resume] ignoring unreadable saved output "
                              f"{output_path}: {exc}", flush=True)
                    else:
                        if saved_final.combined.level_string != combined.level_string:
                            raise ValueError(f"saved final replay {output_path} belongs to "
                                             "a different level; choose a different output path")
                        recorded_final_frames = decode_complex_replay(
                            saved_final.combined.replay_string).frames
                        saved_final_frames = tuple(editable_frames(recorded_final_frames))
                        saved_final_movie = saved_final.ltm_movie
                        if args.auto_ls_splice:
                            summary_frames = saved_final_frames
                            recorded_full_run_frames = recorded_final_frames
                route_inputs = (tuple(editable_frames(replay.frames)),)
                if alternate_stages and alt_branch_frames is not None:
                    route_inputs += (alt_branch_frames,)
                completion_control_refs = (() if args.auto_ls_splice else
                                           _completed_route_references(level, route_inputs))
                recovered = None
                incompatible_saved_output = False

                def preserve_incompatible_saved_output():
                    nonlocal incompatible_saved_output
                    if not incompatible_saved_output:
                        _backup_incompatible_route_files(output_path, replay_output_path)
                        incompatible_saved_output = True

                if not args.auto_ls_splice:
                    recovered = _recover_saved_completion(
                        level, saved_final_frames, saved_final_movie, replay_output_path,
                        route_references=completion_control_refs,
                        on_incompatible=preserve_incompatible_saved_output)
                    if recovered is not None:
                        if recovered != saved_final_frames:
                            print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                                  f"[auto:user-splice:resume] recovered verified saved "
                                  f"completion: {len(recovered)} frames", flush=True)
                        saved_final_frames = recovered
                    if incompatible_saved_output:
                        # A backup is not an active record. Repair the active
                        # slot with the strongest compatible saved/input body,
                        # without announcing a newly discovered improvement.
                        compatible_inputs = _recover_saved_completion(
                            level, route_inputs[0], None, None,
                            route_references=completion_control_refs)
                        input_key = _route_completion_key(level, compatible_inputs,
                                                          completion_control_refs)
                        saved_key = _route_completion_key(level, recovered,
                                                          completion_control_refs)
                        if input_key is not None and record_improves(input_key, saved_key):
                            recovered = compatible_inputs
                        if recovered is not None:
                            _write_result(source, output_path, replay_output_path,
                                          encode_complex_replay(recovered))
                            saved_final_frames = recovered
                            print(f"[auto:user-splice:resume] restored route-compatible "
                                  f"active completion ({len(recovered)} frames); "
                                  "not a new improvement", flush=True)
                reference_frames = None
                if args.auto_splice_reference is not None and not args.auto_ls_splice:
                    ref_path = args.auto_splice_reference
                    try:
                        ref_source = _load_source(
                            ref_path, levels_file_path=source.levels_file_path,
                            explicit_level_id=common_config.level_id,
                            ltm_postroll=common_config.ltm_postroll)
                        if ref_source.combined.level_string != combined.level_string:
                            raise ValueError("reference replay is for a different level")
                        reference_frames = tuple(editable_frames(decode_complex_replay(
                            ref_source.combined.replay_string).frames))
                        if ref_source.promote_ltm_neutral_tail and ref_source.ltm_movie is not None:
                            reference_frames = tuple(editable_frames(
                                _probe_auto_ltm_completion_tail(level, ref_source.ltm_movie)))
                    except (LtmError, OSError, ValueError) as exc:
                        # Bare complex replay .txt files are also supported.
                        if ref_path.suffix.lower() != '.txt':
                            raise ValueError(f"cannot load splice reference {ref_path}: {exc}") from exc
                        reference_frames = tuple(editable_frames(
                            decode_complex_replay(ref_path.read_text(encoding='utf-8')).frames))
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:reference] loaded {ref_path}; "
                          f"{len(reference_frames)} frames; full replay will be verified", flush=True)
                resume_state_path = output_path.with_suffix(".splice-search.json")
                resume_state = None
                if not (args.auto_ls_splice or merge_only or vvfast_search) and resume_state_path.is_file():
                    try:
                        if resume_state_path.stat().st_size > 128 * 1024:
                            raise ValueError("named splice resume state exceeds 128 KiB")
                        resume_state = json.loads(resume_state_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError, UnicodeError) as exc:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:resume] ignoring unreadable active "
                              f"search state {resume_state_path}: {exc}", flush=True)
                def persist_resume_state(state):
                    if state is None:
                        resume_state_path.unlink(missing_ok=True)
                    else:
                        # Begin a fresh campaign with a clean backend checkpoint;
                        # otherwise stale results from an earlier source seed
                        # could be accepted after a crash before round one.
                        if (resume_state is None or
                                state.get("phase") != resume_state.get("phase")):
                            name = state["stage"]
                            backend = state["phase"]["backend"]
                            path = stage_outputs[name][0].with_suffix(
                                f".{backend}.round.json")
                            path.unlink(missing_ok=True)
                            path.with_suffix(path.suffix + ".prev").unlink(missing_ok=True)
                        _atomic_write_text(resume_state_path, json.dumps(
                            state, separators=(",", ":"), sort_keys=True) + "\n")

                # Save the completed outer-pass number separately from the
                # in-flight backend state. This covers Ctrl+C between phases.
                progress_file = output_path.with_suffix(".splice-progress.json")
                progress_identity = {
                    "level": hashlib.sha256(level.source_level_string.encode()).hexdigest(),
                    "source": hashlib.sha256(encode_complex_replay(tuple(
                        editable_frames(replay.frames))).encode()).hexdigest(),
                    "stages": [repr(stage) for stage in stages],
                    "alternate_stages": [repr(stage) for stage in alternate_stages],
                    "alternate_input_branch": args.auto_splice_alt_branch,
                    "alternate_input_sha256": (
                        hashlib.sha256(encode_complex_replay(alt_branch_frames).encode()).hexdigest()
                        if alt_branch_frames is not None else None),
                    "config": repr(splice_config),
                    "from_best": args.auto_splice_from_best,
                    "start_from_stage_bests": args.auto_splice_each_best,
                    "reference_sha256": (hashlib.sha256(encode_complex_replay(reference_frames).encode()).hexdigest()
                                          if reference_frames is not None else None),
                    "merge_stage_bests": args.auto_splice_merge_bests or merge_only or repair_at_end,
                    "merge_repair_at_end": repair_at_end,
                    "merge_repair_pairs": args.auto_splice_merge_repair_pairs,
                    "merge_repair_window": args.auto_splice_merge_repair_window,
                    "merge_repair_targets": args.auto_splice_merge_repair_targets,
                    "merge_repair_seams": args.auto_splice_merge_repair_seams,
                    "merge_repair_sweep_iterations": args.auto_splice_merge_repair_sweep_iterations,
                    "merge_repair_from": args.auto_splice_merge_repair_from,
                    "merge_repair_to": args.auto_splice_merge_repair_to,
                    "merge_repair_at_frame": args.auto_splice_merge_repair_at_frame,
                    "merge_retime_gains": retime_gains,
                    "start_at": args.auto_splice_start,
                    **({"start_first_round_only": True}
                       if args.auto_splice_start_first_round_only else {}),
                    "stop_at": args.auto_splice_stop,
                    # A route round now covers every branch and the shared
                    # suffix; old phase-by-phase campaigns cannot resume as
                    # though their pass counter had the same meaning.
                    "interleaved_route_rounds": 1 if alternate_stages else 0,
                }
                completed_passes = 0
                if not (args.auto_ls_splice or merge_only or vvfast_search) and progress_file.is_file():
                    try:
                        record = json.loads(progress_file.read_text(encoding="utf-8"))
                        if record["identity"] != progress_identity or (
                                type(record["next_round"]) is not int or
                                record["next_round"] < 0 or
                                (splice_config.rounds and record["next_round"] > splice_config.rounds)):
                            raise ValueError("incompatible completed-pass checkpoint")
                        completed_passes = record["next_round"]
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:resume] ignoring stale completed-pass "
                              f"state {progress_file}: {exc}", flush=True)
                # A completed run is not an instruction to skip a new manual
                # invocation with the same source and --auto-runs budget. Keep
                # genuine *in-flight* resumes, but restart a finished campaign.
                if (resume_state is None and splice_config.rounds and
                        completed_passes >= splice_config.rounds):
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:resume] previous outer campaign "
                          "finished; starting a fresh pass from the current "
                          "input (saved stage bests retained)", flush=True)
                    completed_passes = 0
                def persist_outer_round(round_no):
                    if round_no is None:
                        progress_file.unlink(missing_ok=True)
                    else:
                        _atomic_write_text(progress_file, json.dumps(
                            {"identity": progress_identity, "next_round": round_no},
                            separators=(",", ":"), sort_keys=True) + "\n")

                def backend_round_path(name: str, backend: str) -> str:
                    return str(stage_outputs[name][0].with_suffix(
                        f".{backend}.round.json"))

                if merge_only:
                    report = "repair-only" if repair_only else "merge-only"
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:{report}] current input: "
                          f"{input_path.resolve()}; saved completed run: "
                          f"{output_path.resolve()} (if verified); "
                          "only the positional input is treated as manual edits",
                          flush=True)
                # Interleave alternate branches before searching their shared
                # suffix. Both reconvergence candidates are independently
                # searched and retained; the lower-ranked route is not lost
                # merely because the other branch reaches the seam first.
                if (alternate_stages and not (args.auto_ls_splice or merge_only)):
                    from nv14_endpoint import EndpointEvaluator
                    from nv14_user_splice import _materialise_splice_tail

                    primary_names = [item.name for item in stages]
                    alt_names = [item.name for item in alternate_stages]
                    prefix_count = 0
                    for left, right in zip(primary_names, alt_names):
                        if left != right:
                            break
                        prefix_count += 1
                    tail_names = set(primary_names[prefix_count:])
                    rejoin_name = next((name for name in alt_names[prefix_count:]
                                        if name in tail_names), None)
                    rejoin_index = (primary_names.index(rejoin_name)
                                    if rejoin_name is not None else None)
                    start_index = (primary_names.index(args.auto_splice_start)
                                   if args.auto_splice_start is not None else 0)
                    stop_index = (primary_names.index(args.auto_splice_stop)
                                  if args.auto_splice_stop is not None else len(stages) - 1)
                    if start_index > stop_index:
                        raise ValueError("splice start must not be after splice stop")
                    if (rejoin_index is not None and
                            (start_index < rejoin_index or args.auto_splice_start_first_round_only)
                            and prefix_count <= rejoin_index):
                        alt_rejoin_index = alt_names.index(rejoin_name, prefix_count)
                        shared_prefix = stages[start_index:prefix_count]
                        primary_branch = stages[max(start_index, prefix_count):rejoin_index]
                        other_branch = alternate_stages[prefix_count:alt_rejoin_index]
                        shared_rejoin = stages[rejoin_index]
                        shared_suffix = stages[rejoin_index + 1:stop_index + 1]
                        # A stop inside the prefix/primary branch is searched
                        # without launching a later alternate branch or rejoin.
                        # The complete stage archive is still available for
                        # startup/final merges in every configured outer round.
                        before_rejoin = (tuple(stages[start_index:stop_index + 1])
                                         if stop_index < rejoin_index else ())
                        # Every segment has its own interrupted-backend state;
                        # one branch must never load another route's checkpoint.
                        input_completion = evaluate_replay_with_sentinel(level, replay.frames)
                        completed_best = [recovered if recovered is not None else
                                          tuple(editable_frames(replay.frames))
                                          if (input_completion.valid and
                                              input_completion.finish_tick == len(replay.frames))
                                          else None]
                        phase_attempts = phase_evaluations = phase_improvements = 0
                        captured: dict[str, tuple[InputFrame, ...]] = {}

                        def stage_world(stage):
                            enabled = (level.simulate_enemies if stage.simulate_enemies is None
                                       else stage.simulate_enemies)
                            if enabled == level.simulate_enemies:
                                return level
                            return parse_level_string(level.source_level_string,
                                                      simulate_enemies=enabled)

                        def stage_rank(stage, frames):
                            if frames is None:
                                return None
                            workspace = _materialise_splice_tail(
                                tuple(editable_frames(frames)), stage.goal.target_frame)
                            evaluation = EndpointEvaluator(stage_world(stage), stage.goal).evaluate(workspace)
                            return evaluation.objective_key if evaluation.feasible else None

                        def better_stage(stage, left, right):
                            left_score = stage_rank(stage, left)
                            right_score = stage_rank(stage, right)
                            if left_score is None:
                                return right
                            if right_score is None:
                                return left
                            return left if left_score <= right_score else right

                        def known_primary_prefix(stage, candidate, alternate_seed, primary_seeds):
                            # Stage archives from older campaigns may already
                            # contain the primary replay. Do not call that an
                            # alternate merely because it won a helper goal.
                            # Compare exact controls through the actual goal,
                            # not a nominal splice number or rounded position.
                            from nv14_user_splice import _replay_control_prefix
                            if candidate is None:
                                return False
                            evaluator = EndpointEvaluator(stage_world(stage), stage.goal)
                            evaluation = evaluator.evaluate(_materialise_splice_tail(
                                candidate, stage.goal.target_frame))
                            if not evaluation.feasible:
                                return False
                            through = evaluation.frame + stage.goal.survive_after_goal
                            if stage.goal.velocity_frames is not None:
                                through = max(through, stage.goal.velocity_frames[1])
                            prefix = _replay_control_prefix(candidate, through)
                            return (prefix != _replay_control_prefix(alternate_seed, through) and
                                    any(prefix == _replay_control_prefix(primary, through)
                                        for primary in primary_seeds if primary is not None))

                        def best_independent_alternate(stage, candidates, alternate_seed, primary_seeds):
                            winner = None
                            for candidate in candidates:
                                if (stage_rank(stage, candidate) is not None and
                                        not known_primary_prefix(stage, candidate, alternate_seed, primary_seeds)):
                                    winner = better_stage(stage, winner, candidate)
                            return winner

                        def phase_best_callback(frames):
                            canonical = tuple(editable_frames(frames))
                            checked = evaluate_replay_with_sentinel(level, canonical)
                            if not checked.valid or checked.finish_tick != len(canonical):
                                # A branch may have only a provisional endpoint
                                # checkpoint. Never publish it as the final run.
                                return
                            key = _route_completion_key(level, canonical, completion_control_refs)
                            if key is None:
                                return
                            old_key = _route_completion_key(level, completed_best[0],
                                                            completion_control_refs)
                            if not record_improves(key, old_key):
                                print(f"[auto:user-splice:route] branch-local completion "
                                      "does not improve the shared full-run record; "
                                      "shared output retained", flush=True)
                                return
                            canonical = clean_ineffective_air_jumps(
                                level, canonical, completed_run=True)
                            completed_best[0] = canonical
                            _write_result(source, output_path, replay_output_path,
                                          encode_complex_replay(canonical))

                        def run_route_phase(label, phase_stages, phase_input, *,
                                            checkpoints=None, frontiers=None,
                                            checkpoint_writer=None, frontier_writer=None,
                                            extra_seeds=(), from_saved_final=True,
                                            merge_at_start=False, repair_at_finish=False):
                            nonlocal phase_attempts, phase_evaluations, phase_improvements
                            if not phase_stages:
                                return tuple(editable_frames(phase_input)), {}
                            phase_results = {}
                            checkpoint_suffix_source[0] = (
                                tuple(editable_frames(alt_branch_frames))
                                if label.startswith('alternate') and alt_branch_frames is not None
                                else original_checkpoint_inputs)
                            def save_result(name, frames):
                                if frames is not None:
                                    previous = phase_results.get(name)
                                    phase_results[name] = better_stage(
                                        next(item for item in phase_stages if item.name == name),
                                        previous, tuple(editable_frames(frames)))

                            # Saved stage checkpoints can be read by the next
                            # phase, but never by a different branch's join
                            # search. That is what preserves route identity.
                            loaded = (_load_user_splice_checkpoints(
                                stage_outputs, output_path, replay_output_path, level_identifier=run_level_label)
                                if checkpoints is None else checkpoints)
                            archive = (_load_user_splice_frontiers(
                                level, phase_stages, stage_outputs, level_identifier=run_level_label)
                                if frontiers is None else frontiers)
                            checkpoint_path = output_path.with_suffix(
                                f".{label}.splice-search.json")
                            checkpoint = None
                            if checkpoint_path.is_file():
                                try:
                                    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                                except (OSError, UnicodeError, ValueError):
                                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:resume] ignoring unreadable "
                                          f"{checkpoint_path}", flush=True)
                            def save_phase_state(state):
                                if state is None:
                                    checkpoint_path.unlink(missing_ok=True)
                                else:
                                    _atomic_write_text(checkpoint_path,
                                                       json.dumps(state, separators=(',', ':')) + '\n')
                            def phase_backend(name, backend):
                                return str(stage_outputs[name][0].with_suffix(
                                    f".{label}.{backend}.round.json"))
                            print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                                  f"round {outer_round+1}/{splice_config.rounds} {label}: " +
                                  ' -> '.join(item.name for item in phase_stages), flush=True)
                            # Run exactly this outer round in the current phase.
                            # Passing its real index preserves round-specific
                            # speed presets and in-flight backend checkpoints.
                            # Vary the stochastic seed between outer rounds,
                            # rather than replaying identical random proposals.
                            phase_config = replace(
                                splice_config, rounds=outer_round + 1,
                                seed=splice_config.seed + outer_round)
                            phase_result = optimise_user_splices(
                                level, phase_input, phase_stages, phase_config,
                                merge_workers=(args.workers or _automatic_jump_worker_count()),
                                resume_outer_round=outer_round,
                                completion_policy=args.auto_completion_policy,
                                registered_comparison_frames=registered_frames,
                                use_current_run=args.auto_splice_use_current_run,
                                start_from_stage_bests=(args.auto_splice_each_best
                                                       if from_saved_final else False),
                                reference_frames=reference_frames,
                                merge_stage_bests=merge_at_start or repair_at_finish or retime_gains,
                                skip_startup_merge=args.auto_splice_skip_startup_merge,
                                merge_verbose=args.auto_splice_merge_verbose,
                                merge_repair_at_end=repair_at_finish,
                                merge_repair_pairs=args.auto_splice_merge_repair_pairs,
                                merge_repair_window=args.auto_splice_merge_repair_window,
                                merge_repair_targets=args.auto_splice_merge_repair_targets,
                                merge_repair_seams=args.auto_splice_merge_repair_seams,
                                merge_repair_sweep_iterations=args.auto_splice_merge_repair_sweep_iterations,
                                merge_repair_from=args.auto_splice_merge_repair_from,
                                merge_repair_to=args.auto_splice_merge_repair_to,
                                merge_repair_at_frame=args.auto_splice_merge_repair_at_frame,
                                merge_retime_gains=retime_gains,
                                best_callback=phase_best_callback,
                                stage_best_callback=(checkpoint_writer if checkpoint_writer is not None
                                                     else save_stage_best),
                                stage_result_callback=save_result,
                                initial_seeds=extra_seeds,
                                seed_from_saved_final=from_saved_final,
                                saved_stage_provenance=_load_user_splice_provenance(stage_outputs),
                                saved_stage_trials=_load_user_splice_seed_trials(stage_outputs),
                                stage_provenance_callback=(
                                    record_stage_provenance if checkpoint_writer is None else None),
                                stage_seed_callback=record_stage_seed,
                                saved_stage_candidates=loaded,
                                saved_stage_frontiers=archive,
                                saved_final_frames=completed_best[0],
                                completion_route_references=completion_control_refs,
                                reporting_input_frames=replay.frames,
                                frontier_callback=(frontier_writer if frontier_writer is not None
                                                   else save_frontier),
                                resume_state=checkpoint,
                                save_resume_state=save_phase_state,
                                backend_checkpoint_path=phase_backend,
                                progress=lambda message: _print_user_splice_progress(
                                    message, color=common_config.color,
                                    level_identifier=(source.level_id or common_config.input_path.stem)),
                            )
                            phase_attempts += phase_result.attempts
                            phase_evaluations += phase_result.evaluations
                            phase_improvements += phase_result.improvements
                            return phase_result.frames, phase_results

                        def saved_stage_seed(name):
                            candidates = _load_user_splice_checkpoints(
                                stage_outputs, output_path, replay_output_path, level_identifier=run_level_label).get(name, ())
                            stage = next(item for item in all_stages if item.name == name)
                            feasible = [(stage_rank(stage, candidate), candidate)
                                        for candidate in candidates]
                            feasible = [(rank, candidate) for rank, candidate in feasible
                                        if rank is not None]
                            return min(feasible, key=lambda item: item[0])[1] if feasible else None

                        initial_input = tuple(editable_frames(replay.frames))

                        def polish_between_route_rounds(outer_round):
                            nonlocal phase_improvements, stagnant_route_rounds
                            if (not _inter_round_multisplicer_auto_enabled(args) or
                                    outer_round + 1 >= splice_config.rounds):
                                return
                            previous = completed_best[0]
                            polished = _run_inter_round_multisplicer_auto(
                                level, (previous, saved_final_frames, replay.frames),
                                args=args, source=source, output_path=output_path,
                                replay_output_path=replay_output_path,
                                level_identifier=run_level_label,
                                color=common_config.color, round_number=outer_round + 1,
                                stages=all_stages,
                                stage_promotion=promote_global_auto_splices,
                                route_inputs=route_inputs)
                            if polished is None:
                                return

                            def completed_key(frames):
                                if frames is None:
                                    return None
                                frames = tuple(editable_frames(frames))
                                checked = evaluate_replay_with_sentinel(level, frames)
                                if not checked.valid or checked.finish_tick != len(frames):
                                    return None
                                try:
                                    checked = verify_trimmed_replay(level, frames)
                                except ValueError:
                                    return None
                                return auto_candidate_outcome_key(
                                    AutoCandidate((*frames, InputFrame()), checked,
                                                  "inter-round route best"),
                                    AUTO_OBJECTIVE_SPEEDRUN)

                            previous_key = completed_key(previous)
                            polished_key = completed_key(polished)
                            if (polished_key is not None and
                                    record_improves(polished_key, previous_key)):
                                completed_best[0] = polished
                                phase_improvements += 1
                                stagnant_route_rounds = 0


                        def merge_all_saved_stages(phase, *, repair=False):
                            nonlocal phase_attempts, phase_evaluations, phase_improvements
                            checkpoint_suffix_source[0] = original_checkpoint_inputs
                            # The merge pass needs *both* branch populations,
                            # not just the current suffix's stage subset.
                            joined_branches = sorted(
                                (*primary_branch, *other_branch),
                                key=lambda item: item.goal.target_frame)
                            joined_stages = tuple((
                                *stages[:prefix_count], *joined_branches,
                                *stages[rejoin_index:]))
                            print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] {phase}: "
                                  "merge across both branch archives", flush=True)
                            merged = optimise_user_splices(
                                level, initial_input, joined_stages, splice_config,
                                merge_workers=(args.workers or _automatic_jump_worker_count()),
                                completion_policy=args.auto_completion_policy,
                                registered_comparison_frames=registered_frames,
                                merge_stage_bests=True, merge_only=True,
                                merge_repair_only=repair,
                                merge_verbose=args.auto_splice_merge_verbose,
                                merge_repair_pairs=args.auto_splice_merge_repair_pairs,
                                merge_repair_window=args.auto_splice_merge_repair_window,
                                merge_repair_targets=args.auto_splice_merge_repair_targets,
                                merge_repair_seams=args.auto_splice_merge_repair_seams,
                                merge_repair_sweep_iterations=args.auto_splice_merge_repair_sweep_iterations,
                                merge_repair_from=args.auto_splice_merge_repair_from,
                                merge_repair_to=args.auto_splice_merge_repair_to,
                                merge_repair_at_frame=args.auto_splice_merge_repair_at_frame,
                                merge_retime_gains=retime_gains,
                                saved_final_frames=completed_best[0],
                                completion_route_references=completion_control_refs,
                                saved_stage_provenance=_load_user_splice_provenance(stage_outputs),
                                saved_stage_trials=_load_user_splice_seed_trials(stage_outputs),
                                stage_provenance_callback=record_stage_provenance,
                                stage_seed_callback=record_stage_seed,
                                saved_stage_candidates=_load_user_splice_checkpoints(
                                    stage_outputs, output_path, replay_output_path, level_identifier=run_level_label),
                                saved_stage_frontiers=_load_user_splice_frontiers(
                                    level, joined_stages, stage_outputs, level_identifier=run_level_label),
                                reference_frames=reference_frames,
                                reporting_input_frames=replay.frames,
                                best_callback=phase_best_callback,
                                stage_best_callback=save_stage_best,
                                frontier_callback=save_frontier,
                                progress=lambda message: _print_user_splice_progress(
                                    message, color=common_config.color,
                                    level_identifier=(source.level_id or common_config.input_path.stem)),
                            )
                            phase_attempts += merged.attempts
                            phase_evaluations += merged.evaluations
                            phase_improvements += merged.improvements

                        if args.auto_splice_merge_bests or repair_at_end or retime_gains:
                            if args.auto_splice_skip_startup_merge:
                                print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                                      '[auto:user-splice:merge:startup] skipped '
                                      '(--skip-startup-merge); saved checkpoint seeds remain available',
                                      flush=True)
                            else:
                                merge_all_saved_stages('startup')
                        # A round is one complete pass across both routes, not
                        # all rounds of the prefix before either branch starts.
                        # Saved stage and branch checkpoints are reloaded by each
                        # phase so the next outer round inherits earlier gains.
                        stagnant_route_rounds = 0
                        for outer_round in range(completed_passes, splice_config.rounds):
                            # A resumed campaign uses the absolute outer-round index:
                            # only round zero obeys the manual restart boundary.
                            round_start = (0 if args.auto_splice_start_first_round_only and outer_round > 0
                                           else start_index)
                            before_rejoin = (tuple(stages[round_start:stop_index + 1])
                                             if stop_index < rejoin_index or round_start >= rejoin_index
                                             else ())
                            shared_prefix = stages[round_start:prefix_count]
                            primary_branch = stages[max(round_start, prefix_count):rejoin_index]
                            shared_suffix = stages[rejoin_index + 1:stop_index + 1]
                            if round_start != start_index:
                                print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:round-start] "
                                      f"round {outer_round+1}: starting again from "
                                      f"{stages[round_start].name!r}", flush=True)
                            gains_before_round = phase_improvements
                            print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                                  f"full route round {outer_round+1}/{splice_config.rounds}: " +
                                  ("primary route through " + repr(before_rejoin[-1].name)
                                   if before_rejoin else
                                   "shared prefix -> primary branch -> alternate branch -> "
                                   "both rejoins -> shared suffix"), flush=True)
                            if before_rejoin:
                                run_route_phase('through-stop', before_rejoin, initial_input)
                                # Even with a truncated stage search, a full
                                # outer round is completed and committed here.
                                stagnant_route_rounds = (stagnant_route_rounds + 1
                                                         if phase_improvements == gains_before_round
                                                         else 0)
                                if not (splice_config.stagnation_rounds and
                                        stagnant_route_rounds >= splice_config.stagnation_rounds):
                                    polish_between_route_rounds(outer_round)
                                persist_outer_round(outer_round + 1)
                                if (splice_config.stagnation_rounds and stagnant_route_rounds >=
                                        splice_config.stagnation_rounds):
                                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                                          f"stopping after {stagnant_route_rounds} stagnant "
                                          "complete route round(s)", flush=True)
                                    break
                                continue
                            shared_seed = initial_input
                            if shared_prefix:
                                _, prefix_results = run_route_phase(
                                    'shared-prefix', shared_prefix, shared_seed)
                                shared_seed = (prefix_results.get(shared_prefix[-1].name)
                                               or saved_stage_seed(shared_prefix[-1].name)
                                               or initial_input)
                            elif prefix_count:
                                shared_seed = (saved_stage_seed(stages[prefix_count - 1].name)
                                               or initial_input)
                            main_seed = shared_seed
                            # A configured libTAS editor branch supplies the
                            # alternate trajectory independently from the primary
                            # shared-prefix search; never splice inputs9 onto a
                            # physically incompatible primary prefix here.
                            alt_seed = (alt_branch_frames if alt_branch_frames is not None
                                        else shared_seed)
                            _, main_results = run_route_phase(
                                'primary-branch', primary_branch, main_seed,
                                extra_seeds=(initial_input,), from_saved_final=False)
                            if primary_branch:
                                main_seed = (main_results.get(primary_branch[-1].name)
                                             or saved_stage_seed(primary_branch[-1].name)
                                             or main_seed)
                            alternate_origin = alt_seed
                            _, other_results = run_route_phase(
                                'alternate-branch', other_branch, alt_seed,
                                extra_seeds=((alt_seed,) if alt_branch_frames is not None
                                             else (initial_input,)),
                                from_saved_final=False)
                            if other_branch:
                                last_alt = other_branch[-1]
                                alt_seed = (other_results.get(last_alt.name)
                                            or saved_stage_seed(last_alt.name)
                                            or alternate_origin)
                                if known_primary_prefix(last_alt, alt_seed, alternate_origin,
                                                        (main_seed, initial_input)):
                                    # Historical generic stage bests/frontiers
                                    # may have been contaminated before route
                                    # isolation was fixed. Keep their overall
                                    # scores but select an independent branch
                                    # continuation instead of propagating them.
                                    archive = _load_user_splice_frontiers(
                                        level, (last_alt,), stage_outputs,
                                        level_identifier=run_level_label).get(last_alt.name, ())
                                    candidates = _load_user_splice_checkpoints(
                                        stage_outputs, output_path, replay_output_path,
                                        level_identifier=run_level_label).get(last_alt.name, ())
                                    alt_seed = (best_independent_alternate(
                                        last_alt, (*archive, *candidates, alternate_origin),
                                        alternate_origin, (main_seed, initial_input))
                                        or alternate_origin)
                                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                                          f"[auto:user-splice:route] {last_alt.name!r}: "
                                          "rejected primary-route prefix as alternate seed", flush=True)

                            rejoin_candidates = {}
                            frontier_additions = []
                            for branch_label, branch_seed in (('primary', main_seed),
                                                              ('alternate', alt_seed)):
                                branch_frontier = []
                                def capture_rejoin(_name, candidates):
                                    for candidate in candidates:
                                        candidate = tuple(editable_frames(candidate))
                                        branch_frontier.append(candidate)
                                        frontier_additions.append(candidate)
                                _, join_results = run_route_phase(
                                    branch_label + '-rejoin', (shared_rejoin,), branch_seed,
                                    checkpoints={}, frontiers={}, from_saved_final=False,
                                    checkpoint_writer=lambda _name, _frames: None,
                                    frontier_writer=capture_rejoin)
                                candidate = join_results.get(rejoin_name)
                                if (branch_label == 'alternate' and
                                        known_primary_prefix(shared_rejoin, candidate, branch_seed,
                                                             (main_seed, rejoin_candidates.get('primary')))):
                                    candidate = best_independent_alternate(
                                        shared_rejoin, (*branch_frontier, branch_seed), branch_seed,
                                        (main_seed, rejoin_candidates.get('primary')))
                                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                                          f"[auto:user-splice:route] {rejoin_name!r}: "
                                          "rejected primary-route prefix as alternate seam result", flush=True)
                                if candidate is not None and stage_rank(shared_rejoin, candidate) is not None:
                                    rejoin_candidates[branch_label] = candidate
                                    frontier_additions.append(candidate)
                            # Recover the best saved replay for each *route* before
                            # ranking this run. A good alternative must not vanish
                            # merely because it was not rediscovered today.
                            main_path, main_text = stage_outputs[rejoin_name]
                            other_main = main_path.with_name(
                                f"{main_path.stem}_other_route{main_path.suffix}")
                            other_text = (main_text.with_name(
                                f"{main_text.stem}_other_route{main_text.suffix}")
                                if main_text is not None else None)
                            main_meta = main_path.with_suffix('.route.json')
                            other_meta = other_main.with_suffix('.other_route.json')
                            # A stable branch-named checkpoint is necessary to
                            # inspect the alternate route even when it loses
                            # the overall seam comparison (or an older saved
                            # checkpoint beats both branches).
                            alt_main = main_path.with_name(
                                f"{main_path.stem}_alt_route{main_path.suffix}")
                            alt_text = (main_text.with_name(
                                f"{main_text.stem}_alt_route{main_text.suffix}")
                                if main_text is not None else None)
                            alt_meta = alt_main.with_suffix('.alt_route.json')
                            checkpoint_identity = _user_splice_frontier_identity(
                                level, shared_rejoin)
                            # Seam goals alone cannot identify a route. Bind a
                            # route label to both divergent route definitions
                            # and the exact movie that the coordinator saved.
                            branch_stages = {
                                'primary': stages[prefix_count:rejoin_index],
                                'alternate': other_branch,
                            }
                            route_identity = {
                                name: [_user_splice_frontier_identity(level, item)
                                       for item in branch]
                                for name, branch in branch_stages.items()
                            }
                            route_identity['alternate_input_branch'] = args.auto_splice_alt_branch
                            route_references = {
                                'primary': (main_seed, rejoin_candidates.get('primary')),
                                'alternate': (alt_seed, rejoin_candidates.get('alternate')),
                            }
                            protected = (input_path, output_path, replay_output_path,
                                         args.config, args.splice_config, source.levels_file_path,
                                         *alias_outputs.values(),
                                         *(path for pair in stage_outputs.values()
                                           for path in pair if path is not None))
                            for destination in (other_main, other_text, other_meta, main_meta,
                                                alt_main, alt_text, alt_meta):
                                if destination is not None and any(
                                        path is not None and _paths_alias(destination, path)
                                        for path in protected):
                                    raise ValueError(
                                        f"other-route checkpoint {destination} aliases a protected file")

                            def write_route_metadata(path, meta_path, route):
                                _atomic_write_text(meta_path, json.dumps({
                                    'version': 2, 'route': route,
                                    'identity': checkpoint_identity,
                                    'route_identity': route_identity,
                                    'movie_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                                }, sort_keys=True) + '\n')

                            def legacy_route_verified(route, frames):
                                # Old sidecars labelled the result of a join
                                # search, not its actual replay provenance.
                                # Before trusting one, require independent
                                # evidence from this round's branch prefixes.
                                # An unchanged divergent prefix is sufficient;
                                # the historical seam itself may be faster.
                                from nv14_user_splice import _replay_control_prefix
                                other = 'primary' if route == 'alternate' else 'alternate'
                                witnesses = (*reversed(branch_stages[route]), shared_rejoin)
                                for witness in witnesses:
                                    evaluator = EndpointEvaluator(stage_world(witness), witness.goal)
                                    for reference in route_references[route]:
                                        if reference is None:
                                            continue
                                        evaluation = evaluator.evaluate(_materialise_splice_tail(
                                            reference, witness.goal.target_frame))
                                        if not evaluation.feasible:
                                            continue
                                        through = evaluation.frame + witness.goal.survive_after_goal
                                        if witness.goal.velocity_frames is not None:
                                            through = max(through, witness.goal.velocity_frames[1])
                                        prefix = _replay_control_prefix(reference, through)
                                        if (_replay_control_prefix(frames, through) == prefix and
                                                not any(_replay_control_prefix(foreign, through) == prefix
                                                        for foreign in route_references[other]
                                                        if foreign is not None)):
                                            return True
                                return False

                            def load_route_movie(path):
                                if path.suffix.lower() == '.ltm':
                                    frames = LtmMovie.load(path).replay_frames
                                else:
                                    text = path.read_text(encoding='utf-8').strip()
                                    try:
                                        frames = decode_complex_replay(text).frames
                                    except (ValueError, TypeError):
                                        frames = decode_complex_replay(
                                            parse_combined_level_replay(text).replay_string).frames
                                return tuple(editable_frames(frames))

                            def read_routed_checkpoint(path, meta_path):
                                if not path.is_file() or not meta_path.is_file():
                                    return None, None
                                try:
                                    record = json.loads(meta_path.read_text(encoding='utf-8'))
                                    if (not isinstance(record, dict) or
                                            record.get('identity') != checkpoint_identity or
                                            record.get('route') not in ('primary', 'alternate')):
                                        return None, None
                                    version = record.get('version')
                                    if version == 2:
                                        if (record.get('route_identity') != route_identity or
                                                record.get('movie_sha256') != hashlib.sha256(
                                                    path.read_bytes()).hexdigest()):
                                            return None, None
                                    elif version != 1:
                                        return None, None
                                    frames = load_route_movie(path)
                                    if stage_rank(shared_rejoin, frames) is None:
                                        return None, None
                                    route = record['route']
                                    if version == 1:
                                        if not legacy_route_verified(route, frames):
                                            print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                                                  f"[auto:user-splice:route] ignoring unverified legacy "
                                                  f"{route} label at {path}; its branch prefix "
                                                  "could not be confirmed", flush=True)
                                            return None, None
                                        write_route_metadata(path, meta_path, route)
                                    return route, frames
                                except (OSError, UnicodeError, ValueError, TypeError, LtmError):
                                    pass
                                return None, None

                            def backup_unverified_route(*paths):
                                # A legacy record can be perfectly readable and
                                # still describe the wrong branch. Preserve its
                                # files before a verified branch replaces it.
                                for path in paths:
                                    if path is None or not path.is_file():
                                        continue
                                    backup = path.with_name(path.name + '.unverified-route.bak')
                                    if not backup.exists() and not any(
                                            item is not None and _paths_alias(backup, item)
                                            for item in (*protected, other_main, other_text,
                                                         other_meta, main_meta, alt_main, alt_text, alt_meta)):
                                        _atomic_write_binary(backup, path.read_bytes())
                                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                                              "[auto:user-splice:route] preserved unverified route "
                                              f"file at {backup}", flush=True)

                            def recover_route_best(route, old_frames):
                                # Retain the durable record on score ties and
                                # floating-point noise, as for global records.
                                current = rejoin_candidates.get(route)
                                current_rank = stage_rank(shared_rejoin, current)
                                old_rank = stage_rank(shared_rejoin, old_frames)
                                if (current_rank is None or
                                        not record_improves(current_rank, old_rank)):
                                    rejoin_candidates[route] = old_frames

                            # Recover both legacy route-labelled files before
                            # choosing the independently best replay per route.
                            for path, meta in ((main_path, main_meta),
                                               (other_main, other_meta)):
                                old_route, old_frames = read_routed_checkpoint(path, meta)
                                if old_route is not None:
                                    recover_route_best(old_route, old_frames)

                            old_alt_route, old_alt_frames = read_routed_checkpoint(
                                alt_main, alt_meta)
                            if old_alt_route == 'alternate':
                                recover_route_best('alternate', old_alt_frames)
                            alternate_winner = rejoin_candidates.get('alternate')
                            if (alternate_winner is not None and
                                    (old_alt_route != 'alternate' or
                                     old_alt_frames != alternate_winner)):
                                # Never let the current primary (or global stage
                                # best) displace this independently ranked alt.
                                if old_alt_route != 'alternate':
                                    backup_unverified_route(alt_main, alt_text, alt_meta)
                                _protect_unreadable_splice_output(alt_main, level_identifier=run_level_label)
                                _protect_unreadable_splice_output(alt_text, level_identifier=run_level_label)
                                alt_replay = encode_splice_replay(
                                    alternate_winner)
                                if source.ltm_movie is not None and alt_text is not None:
                                    _write_result(source, alt_main, None, alt_replay)
                                    # A libTAS write can preserve neutral
                                    # post-roll; its TXT must match the movie.
                                    loaded_alt = LtmMovie.load(alt_main)
                                    _atomic_write_text(alt_text,
                                        encode_complex_replay(loaded_alt.replay_frames) + '\n')
                                else:
                                    _write_result(source, alt_main, alt_text, alt_replay)
                                write_route_metadata(alt_main, alt_meta, 'alternate')
                                print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                                      f"{rejoin_name!r}: saved alternate route's "
                                      f"independent seam best at {alt_main}", flush=True)
                            elif old_alt_route == 'alternate' and alt_text is not None:
                                # A retained historical movie may have a missing
                                # or stale companion. The movie is authoritative.
                                packed = encode_complex_replay(old_alt_frames) + '\n'
                                if (not alt_text.is_file() or
                                        alt_text.read_bytes() != packed.encode('utf-8')):
                                    _atomic_write_text(alt_text, packed)

                            ranked_routes = sorted(rejoin_candidates.items(),
                                                   key=lambda item: stage_rank(shared_rejoin, item[1]))
                            if ranked_routes:
                                preferred_route, preferred = ranked_routes[0]
                                old_saved = saved_stage_seed(rejoin_name)
                                old_rank = stage_rank(shared_rejoin, old_saved)
                                new_rank = stage_rank(shared_rejoin, preferred)
                                if record_improves(new_rank, old_rank):
                                    # The last phase was the alternate rejoin.
                                    # Restore post-goal inputs from the route
                                    # that actually won, not that last phase.
                                    checkpoint_suffix_source[0] = (
                                        tuple(editable_frames(alt_branch_frames))
                                        if preferred_route == 'alternate' and alt_branch_frames is not None
                                        else original_checkpoint_inputs)
                                    save_stage_best(rejoin_name, preferred)
                                    write_route_metadata(main_path, main_meta, preferred_route)
                                elif old_saved == preferred and main_path.is_file():
                                    # saved_stage_seed can read the TXT/alias
                                    # rather than main_path. Do not label an
                                    # unrelated movie with that replay's route.
                                    try:
                                        stored_main = load_route_movie(main_path)
                                    except (OSError, UnicodeError, ValueError, TypeError, LtmError):
                                        stored_main = None
                                    if stored_main == preferred:
                                        write_route_metadata(main_path, main_meta, preferred_route)
                                if (len(ranked_routes) > 1 and
                                        ranked_routes[1][1] != preferred):
                                    slower_route, slower = ranked_routes[1]
                                    # One named stage has one overall checkpoint;
                                    # the lower-ranked *branch* gets a separate LTM
                                    # and companion TXT for future merge/searches.
                                    old_route, old_other = read_routed_checkpoint(
                                        other_main, other_meta)
                                    if (old_route != slower_route or old_other != slower):
                                        if old_route is None:
                                            backup_unverified_route(other_main, other_text, other_meta)
                                        _protect_unreadable_splice_output(other_main, level_identifier=run_level_label)
                                        _protect_unreadable_splice_output(other_text, level_identifier=run_level_label)
                                        slower_replay = encode_splice_replay(slower)
                                        if source.ltm_movie is not None and other_text is not None:
                                            _write_result(source, other_main, None, slower_replay)
                                            # Reflect the exact replay the LTM stores,
                                            # including its implicit neutral post-roll.
                                            loaded = LtmMovie.load(other_main)
                                            _atomic_write_text(other_text,
                                                encode_complex_replay(loaded.replay_frames) + '\n')
                                        else:
                                            _write_result(source, other_main, other_text, slower_replay)
                                        write_route_metadata(other_main, other_meta, slower_route)
                                    frontier_additions.append(tuple(editable_frames(slower)))
                                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] {rejoin_name!r}: "
                                          f"retained {slower_route} branch at {other_main} "
                                          '(other route, independently reusable)', flush=True)
                                persisted = _load_user_splice_frontiers(
                                    level, (shared_rejoin,), stage_outputs, level_identifier=run_level_label).get(rejoin_name, ())
                                # Never allow a large primary frontier to evict
                                # the lower-ranked route when the archive reaches
                                # its 64-replay cap. Both branch winners are first.
                                combined_archive = list(dict.fromkeys((
                                    *(frames for _, frames in ranked_routes),
                                    *frontier_additions, *persisted)))
                                if combined_archive:
                                    save_frontier(rejoin_name, tuple(combined_archive[:64]))
                                continuation = preferred
                                if shared_suffix:
                                    run_route_phase('shared-suffix', shared_suffix, continuation,
                                                    extra_seeds=tuple(value for _, value in ranked_routes[1:]),
                                                    repair_at_finish=False)
                            else:
                                # No branch reached the reconvergence objective.
                                # Do not discard both prefixes or invent a saved
                                # seam checkpoint; try the shared suffix from both.
                                print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] {rejoin_name!r}: "
                                      'neither branch reached the seam goal; '
                                      'preserving both as shared-suffix search seeds', flush=True)
                                if shared_suffix:
                                    run_route_phase('shared-suffix', shared_suffix, main_seed,
                                                    extra_seeds=(alt_seed,),
                                                    repair_at_finish=False)
                            # Commit only after every phase in the round has
                            # finished. An interruption retries the incomplete
                            # round instead of silently skipping later stages.
                            stagnant_route_rounds = (stagnant_route_rounds + 1
                                                     if phase_improvements == gains_before_round
                                                     else 0)
                            stopping_route = (splice_config.stagnation_rounds and
                                              stagnant_route_rounds >= splice_config.stagnation_rounds)
                            if not stopping_route:
                                polish_between_route_rounds(outer_round)
                            persist_outer_round(outer_round + 1)
                            if stopping_route:
                                print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] "
                                      f"stopping after {stagnant_route_rounds} stagnant "
                                      "complete route round(s)", flush=True)
                                break
                        if args.auto_splice_merge_bests or repair_at_end or retime_gains:
                            merge_all_saved_stages('final', repair=repair_at_end)
                        # The final full-run pass must see the final merge winner,
                        # not just the last route phase's stage-local best.
                        if _inter_round_multisplicer_auto_enabled(args):
                            _run_inter_round_multisplicer_auto(
                                level, (completed_best[0], saved_final_frames, replay.frames),
                                args=args, source=source, output_path=output_path,
                                replay_output_path=replay_output_path,
                                level_identifier=run_level_label,
                                color=common_config.color,
                                round_number=splice_config.rounds, final_pass=True,
                                stages=all_stages,
                                stage_promotion=promote_global_auto_splices,
                                route_inputs=route_inputs)
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice] {phase_attempts} stage searches; "
                              f"{phase_evaluations} evaluations; "
                              f"{phase_improvements} verified improvements")
                        return

                # Non-interleaved alternate routes still share one completed
                # output. A branch-local route contract must not let a slower
                # phase overwrite another explicitly allowed route's record.
                shared_completed = [recovered]

                def retain_shared_completion(frames):
                    key = _route_completion_key(level, frames, completion_control_refs)
                    old_key = _route_completion_key(level, shared_completed[0],
                                                    completion_control_refs)
                    if key is not None and record_improves(key, old_key):
                        shared_completed[0] = tuple(editable_frames(frames))

                def save_shared_final(frames):
                    body = tuple(editable_frames(frames))
                    key = _route_completion_key(level, body, completion_control_refs)
                    old_key = _route_completion_key(level, shared_completed[0],
                                                    completion_control_refs)
                    if key is None:
                        # Keep the checkpoint policy for genuinely partial
                        # inputs, but never replace a verified completion.
                        physical = evaluate_replay_with_sentinel(level, body)
                        if (completion_control_refs or old_key is not None or
                                physical.finish_tick is not None):
                            return
                    elif not record_improves(key, old_key):
                        print("[auto:user-splice:route] branch-local completion does not "
                              "improve the shared full-run record; shared output retained",
                              flush=True)
                        return
                    _write_result(source, output_path, replay_output_path,
                                  encode_named_final_replay(body))
                    shared_completed[0] = body

                def polish_between_splice_rounds(completed_round, frames):
                    polished = _run_inter_round_multisplicer_auto(
                        level, (frames, saved_final_frames, replay.frames,
                                shared_completed[0] if alternate_stages else None),
                        args=args, source=source, output_path=output_path,
                        replay_output_path=replay_output_path,
                        level_identifier=run_level_label,
                        color=common_config.color, round_number=completed_round,
                        stages=all_stages, stage_promotion=promote_global_auto_splices,
                        route_inputs=route_inputs)
                    if alternate_stages:
                        retain_shared_completion(polished)
                    return polished

                result = optimise_user_splices(
                    level, summary_frames, stages, splice_config,
                    merge_workers=(args.workers or _automatic_jump_worker_count()),
                    completion_policy=args.auto_completion_policy,
                                registered_comparison_frames=registered_frames,
                    use_current_run=args.auto_splice_use_current_run,
                    single_input_seed=bool(getattr(args, "_single_hybrid_mode", False)),
                    show_backend_progress=bool(args.auto_splice_single or args._both_mode),
                    start_at=(None if summary_only else args.auto_splice_start),
                    start_first_round_only=(not summary_only and args.auto_splice_start_first_round_only),
                    stop_at=(None if summary_only else args.auto_splice_stop),
                    from_best=(None if summary_only else args.auto_splice_from_best),
                    start_from_stage_bests=args.auto_splice_each_best,
                    reference_frames=reference_frames,
                    merge_stage_bests=args.auto_splice_merge_bests or merge_only or repair_at_end or retime_gains,
                    final_merge_requires_gain=bool(args._both_mode or args.auto_splice_single),
                    skip_startup_merge=args.auto_splice_skip_startup_merge,
                    merge_only=merge_only,
                    merge_verbose=args.auto_splice_merge_verbose,
                    merge_repair_only=repair_only,
                    merge_repair_at_end=repair_at_end,
                    merge_repair_pairs=args.auto_splice_merge_repair_pairs,
                    merge_repair_window=args.auto_splice_merge_repair_window,
                    merge_repair_targets=args.auto_splice_merge_repair_targets,
                    merge_repair_seams=args.auto_splice_merge_repair_seams,
                                merge_repair_sweep_iterations=args.auto_splice_merge_repair_sweep_iterations,
                    merge_repair_from=args.auto_splice_merge_repair_from,
                    merge_repair_to=args.auto_splice_merge_repair_to,
                    merge_repair_at_frame=args.auto_splice_merge_repair_at_frame,
                    merge_retime_gains=retime_gains,
                    summary_only=args.auto_ls_splice,
                    best_callback=(save_shared_final if alternate_stages else
                                   lambda frames: _write_result(
                                       source, output_path, replay_output_path,
                                       encode_named_final_replay(frames))),
                    stage_best_callback=save_stage_best,
                    session_best_callback=(save_hybrid_session_best
                                           if hybrid_session_outputs else None),
                    saved_stage_provenance=_load_user_splice_provenance(stage_outputs),
                    saved_stage_trials=_load_user_splice_seed_trials(stage_outputs),
                    stage_provenance_callback=record_stage_provenance,
                    stage_seed_callback=record_stage_seed,
                    saved_stage_candidates=saved_stage_candidates,
                    reporting_stage_bodies=reporting_stage_bodies,
                    saved_stage_frontiers=saved_stage_frontiers,
                    saved_final_frames=(None if args.auto_ls_splice else saved_final_frames),
                    reporting_input_frames=replay.frames,
                    reporting_distance_input_frames=recorded_summary_frames,
                    reporting_distance_full_run_frames=recorded_full_run_frames,
                    frontier_callback=save_frontier,
                    resume_state=resume_state,
                    save_resume_state=(None if args.auto_ls_splice or merge_only else persist_resume_state),
                    backend_checkpoint_path=backend_round_path,
                    resume_outer_round=(0 if args.auto_ls_splice else completed_passes),
                    save_outer_round=(None if args.auto_ls_splice or merge_only else persist_outer_round),
                    between_rounds=(polish_between_splice_rounds
                        if _inter_round_multisplicer_auto_enabled(args) else None),
                    progress=lambda message: _print_user_splice_progress(
                        message, color=common_config.color,
                        level_identifier=(source.level_id or common_config.input_path.stem)),
                )
                if alternate_stages:
                    primary_names = [stage.name for stage in stages]
                    alternate_names = [stage.name for stage in alternate_stages]
                    shared_prefix = 0
                    for left, right in zip(primary_names, alternate_names):
                        if left != right:
                            break
                        shared_prefix += 1
                    primary_tail = set(primary_names[shared_prefix:])
                    rejoin_name = next((name for name in alternate_names[shared_prefix:]
                                        if name in primary_tail), None)
                    if rejoin_name is None:
                        alternate_branch = alternate_stages[shared_prefix:]
                    else:
                        rejoin_index = alternate_names.index(rejoin_name, shared_prefix)
                        alternate_branch = alternate_stages[shared_prefix:rejoin_index]
                    # --start-at-splice refers to the primary route. If the
                    # start is already at/past the rejoin, the branch lies
                    # entirely before the requested starting point.
                    skipped_before_start = False
                    if (not summary_only and args.auto_splice_start is not None and
                            rejoin_name is not None and
                            primary_names.index(args.auto_splice_start) >=
                            primary_names.index(rejoin_name)):
                        alternate_branch = ()
                        skipped_before_start = True
                    if alternate_branch:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] alternate branch: " +
                              " -> ".join(stage.name for stage in alternate_branch) +
                              (f" (shared prefix through {alternate_names[shared_prefix - 1]!r}; "
                               f"rejoin at {rejoin_name!r})"
                               if shared_prefix and rejoin_name is not None else
                               f" (rejoin at {rejoin_name!r})" if rejoin_name is not None else
                               f" (shared prefix through {alternate_names[shared_prefix - 1]!r})"
                               if shared_prefix else ""),
                              flush=True)
                    elif skipped_before_start:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] alternate branch skipped: "
                              f"--start-at-splice {args.auto_splice_start!r} is at/after "
                              f"rejoin {rejoin_name!r}", flush=True)
                    else:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice:route] alternate branch has no unique stages; "
                              "shared prefix and rejoin are already covered by the primary route",
                              flush=True)
                    # The primary route may have saved fresh checkpoints.
                    # Re-load them for the alternate route, and compare against
                    # the primary's independently verified completed best.
                    # A read-only summary must list the entire configured
                    # alternate route, including shared prefix, divergent
                    # stages, reconvergence, and suffix. The search remains
                    # restricted to the divergent stages as before.
                    alt_report_stages = (alternate_stages if args.auto_ls_splice
                                         else alternate_branch)
                    if args.auto_ls_splice:
                        print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} "
                              "[auto:user-splice:summary:route] alternate: " +
                              " -> ".join(stage.name for stage in alt_report_stages),
                              flush=True)
                    alt_reporting_bodies = {} if summary_only else None
                    alt_candidates = _load_user_splice_checkpoints(
                        stage_outputs, output_path, replay_output_path, level_identifier=run_level_label,
                        reporting_bodies=alt_reporting_bodies)
                    alt_frontiers = ({} if args.auto_ls_splice else
                                     _load_user_splice_frontiers(
                                         level, alternate_branch, stage_outputs, level_identifier=run_level_label))
                    retain_shared_completion(result.frames)
                    alt_best = shared_completed[0]
                    # Distinct backend checkpoint names prevent an alternate
                    # route from loading an interrupted *primary* backend.
                    def alt_backend_path(name, backend):
                        return str(stage_outputs[name][0].with_suffix(
                            f".alt.{backend}.round.json"))
                    if alt_report_stages:
                        alt_result = optimise_user_splices(
                            level, (alt_branch_frames if alt_branch_frames is not None
                                    else summary_frames), alt_report_stages, splice_config,
                            merge_workers=(args.workers or _automatic_jump_worker_count()),
                            completion_policy=args.auto_completion_policy,
                                registered_comparison_frames=registered_frames,
                            use_current_run=args.auto_splice_use_current_run,
                            start_from_stage_bests=args.auto_splice_each_best,
                            reference_frames=reference_frames,
                            merge_stage_bests=args.auto_splice_merge_bests or merge_only or repair_at_end or retime_gains,
                            skip_startup_merge=args.auto_splice_skip_startup_merge,
                            merge_only=merge_only,
                            merge_verbose=args.auto_splice_merge_verbose,
                            merge_repair_only=repair_only,
                            merge_repair_at_end=repair_at_end,
                            merge_repair_pairs=args.auto_splice_merge_repair_pairs,
                            merge_repair_window=args.auto_splice_merge_repair_window,
                            merge_repair_targets=args.auto_splice_merge_repair_targets,
                            merge_repair_seams=args.auto_splice_merge_repair_seams,
                                merge_repair_sweep_iterations=args.auto_splice_merge_repair_sweep_iterations,
                            merge_repair_from=args.auto_splice_merge_repair_from,
                            merge_repair_to=args.auto_splice_merge_repair_to,
                            merge_repair_at_frame=args.auto_splice_merge_repair_at_frame,
                            merge_retime_gains=retime_gains,
                            summary_only=args.auto_ls_splice,
                            best_callback=save_shared_final,
                            stage_best_callback=save_stage_best,
                            saved_stage_provenance=_load_user_splice_provenance(stage_outputs),
                            saved_stage_trials=_load_user_splice_seed_trials(stage_outputs),
                            stage_provenance_callback=record_stage_provenance,
                            stage_seed_callback=record_stage_seed,
                            saved_stage_candidates=alt_candidates,
                            reporting_stage_bodies=alt_reporting_bodies,
                            saved_stage_frontiers=alt_frontiers,
                            saved_final_frames=(None if args.auto_ls_splice else alt_best),
                            completion_route_references=completion_control_refs,
                            reporting_input_frames=replay.frames,
                            reporting_distance_input_frames=recorded_summary_frames,
                            reporting_distance_full_run_frames=recorded_full_run_frames,
                            frontier_callback=save_frontier,
                            backend_checkpoint_path=alt_backend_path,
                            progress=lambda message: _print_user_splice_progress(
                                message + (" [alternate route]" if args.auto_ls_splice
                                           and ":summary" in message else ""),
                                color=common_config.color,
                                level_identifier=(source.level_id or common_config.input_path.stem)),
                        )
                    else:
                        alt_result = type(result)(result.frames, 0, 0, 0)
                    # Each route owns its stage objectives and frontier order.
                    # Never promote an incomplete alternate replay over a
                    # verified primary completed result.
                    retain_shared_completion(alt_result.frames)
                    chosen_frames = (shared_completed[0] if _route_completion_key(
                        level, shared_completed[0], completion_control_refs) is not None
                        else result.frames)
                    result = type(result)(
                        chosen_frames,
                        result.improvements + alt_result.improvements,
                        result.attempts + alt_result.attempts,
                        result.evaluations + alt_result.evaluations,
                    )
                if args.auto_ls_splice or merge_only:
                    return
                # optimise_user_splices has already completed its final merge;
                # any separate alternate-route search/merge above is also done.
                # The helper reloads saved output to prefer a merge winner
                # over the final stage search's possibly stale return value.
                if _inter_round_multisplicer_auto_enabled(args):
                    _run_inter_round_multisplicer_auto(
                        level, (result.frames, saved_final_frames, replay.frames),
                        args=args, source=source, output_path=output_path,
                        replay_output_path=replay_output_path,
                        level_identifier=run_level_label, color=common_config.color,
                        round_number=splice_config.rounds, final_pass=True,
                        stages=all_stages,
                        stage_promotion=promote_global_auto_splices,
                        route_inputs=route_inputs)
                if args._both_mode:
                    # The TAS launcher may request an invocation-private
                    # outcome for its optional post-search propagation pass.
                    from nv14_standalone_checkpoint import report_propagation_gain
                    report_propagation_gain(result.propagation_gain, disabled=vvfast_search)
                if not result.improvements:
                    # The final global Auto pass may have published a new
                    # completed winner even when splice search found nothing.
                    # Do not claim that the old output was retained.
                    detail = ("no splice-search improvement; see final-auto results above"
                              if _inter_round_multisplicer_auto_enabled(args) else
                              "no verified improvement; existing output retained")
                    print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice] {detail}")
                print(f"[{time.strftime('%H:%M:%S')}] {run_level_label} [auto:user-splice] {result.attempts} stage searches; "
                      f"{result.evaluations} evaluations; {result.improvements} improvements")
                return
            splice_config = RandomSpliceConfig(
                points=args.auto_splice_points,
                mode=args.auto_splice_mode,
                physics_interactions=args.auto_splice_interactions,
                physics_skip_probability=args.auto_splice_skip_probability,
                frames_per_point=args.auto_splice_frames_per_point,
                distance=args.auto_splice_distance,
                radius=args.auto_splice_radius, lookback=args.auto_splice_lookback,
                iterations=args.auto_splice_iterations,
                search_backend=args.auto_splice_search,
                endpoint_max_retime=args.max_retime,
                endpoint_mutation_span=args.auto_mutation_span,
                endpoint_route_mutations=args.auto_mutations,
                endpoint_repair_steps=args.auto_endpoint_repair_steps,
                endpoint_repair_lookback=args.auto_endpoint_repair_lookback,
                endpoint_auto_mutation_share=args.auto_endpoint_auto_mutation_share,
                endpoint_progressive_refinement=args.auto_progressive_refinement,
                endpoint_refinement_share=args.auto_refinement_share,
                endpoint_adaptive_refinement=args.auto_adaptive_refinement,
                endpoint_refinement_cycle=args.auto_refinement_cycle,
                endpoint_refinement_polish=args.auto_refinement_polish,
                endpoint_refinement_chain_steps=args.auto_refinement_chain_steps,
                endpoint_shared_refinement_proposals=args.auto_shared_refinement_proposals,
                endpoint_performance_stats=args.auto_performance_stats,
                repair_iterations=args.auto_splice_repair_iterations,
                splice_rounds=args.auto_splice_rounds,
                splice_stagnation_rounds=args.auto_splice_stagnation_rounds,
                splice_auto_stagnation_rounds=args.auto_splice_auto_stagnation_rounds,
                splice_local_stagnation_rounds=args.auto_splice_local_stagnation_rounds,
                hybrid_local_rounds=args.auto_splice_hybrid_local_rounds,
                hybrid_auto_iterations=args.auto_splice_hybrid_auto_iterations,
                hybrid_cycles=args.auto_splice_hybrid_cycles,
                hybrid_stagnation_cycles=args.auto_splice_hybrid_stagnation_cycles,
                splice_speed=args.auto_splice_speed,
                splice_round_speeds=args.auto_splice_round_speeds,
                waypoint_stage_lookback=args.auto_splice_waypoint_lookback,
                live_save_best=args.auto_splice_live_save_best,
                repair_rounds=args.auto_splice_repair_rounds,
                repair_anchors=args.auto_splice_repair_anchors,
                beam=args.beam, workers=max(1, args.workers), rounds=args.auto_runs,
                stagnation_rounds=args.auto_stagnation_runs,
                max_repair_searches=args.auto_splice_repair_searches,
                frontier=args.auto_splice_frontier,
                exit_lookback=args.auto_splice_exit_lookback,
                seed=(int.from_bytes(os.urandom(8), "big") if args.seed == "random"
                      else 0 if args.seed is None else int(args.seed)),
            )
            # Speedrun publishes only canonically completed improvements.
            # Endpoint mode instead publishes only independently verified goal
            # improvements (optionally requiring full completion).
            result = optimise_random_splices(
                level, replay.frames, splice_config,
                best_callback=lambda frames: _write_result(
                    source, output_path, replay_output_path,
                    encode_splice_replay(frames)),
                progress=lambda message: (
                    _print_baseline_line(message, color=common_config.color)
                    if message.startswith((
                        "[auto:random-splice:baseline]",
                        "[auto:random-splice:goal:baseline]",
                    ))
                    else _print_best_line(message, color=common_config.color)
                    if message.startswith((
                        "[auto:random-splice:goal] improved ",
                        "[auto:random-splice] speedrun improved:",
                        "[auto:random-splice] exit proximity improved:",
                    ))
                    else print(message, flush=True)
                ),
                target_goal=target_goal, range_start=target_start,
                range_end=target_end, completion_policy=args.auto_completion_policy,
            )
            if not result.improvements:
                # Do not overwrite previous files without a verified improvement.
                if target_goal is None:
                    print("[auto:random-splice] no shorter or closer switch-safe completed replay found")
                else:
                    print("[auto:random-splice:goal] no verified target improvement found; no output written")
            else:
                _write_result(source, output_path, replay_output_path,
                              encode_splice_replay(result.frames))
            print(f"[auto:random-splice] {result.attempts} searches tried; "
                  f"{result.improvements} improvements; {len(result.frames)} frames"
                  + (f"; target {target_goal.objective} at frame {target_goal.target_frame}"
                     if target_goal is not None else ""))
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        except KeyboardInterrupt:
            # Best improvements were atomically published through the callback.
            # Use the conventional interrupt exit status rather than claiming
            # normal campaign completion (and never start another anchor).
            print("\n[auto:random-splice] interrupted; last verified best retained", flush=True)
            raise SystemExit(130) from None
        return

    if args.mode == "auto" and args.auto_objective not in AUTO_OBJECTIVES:
        # Endpoint Auto uses Local's *exact* evaluator, but its own structural
        # mutation beam. Incomplete routes cannot enter Auto's completed-route
        # repair/splice campaign, so reject options that belong to that engine.
        unsupported = []
        if args.auto_checkpoint is not None or args.auto_resume:
            unsupported.append("--auto-checkpoint/--auto-resume")
        if args.auto_parents:
            unsupported.append("--auto-parent")
        if args.auto_runs == 0:
            unsupported.append("--auto-runs 0 (endpoint Auto needs a finite round count)")
        if args.auto_max_extra_ticks is not None or args.auto_require_reference_gold:
            unsupported.append("highscore-only settings")
        if args.auto_postroll != 1:
            unsupported.append("--auto-postroll other than 1")
        if unsupported:
            raise SystemExit("endpoint Auto does not support " + ", ".join(unsupported))
        try:
            frame = (len(replay.frames) - 1 if args.auto_target_frame is None
                     else args.auto_target_frame)
            if not 0 <= frame < len(replay.frames):
                raise ValueError("auto target-frame must lie inside the replay")
            start, end = parse_auto_frame_range(args.frame_range, target_frame=frame)
            if end is not None and end > frame:
                raise ValueError("auto endpoint range must not extend beyond target-frame")
            if args.auto_objective == "min-distance":
                if (args.auto_target_object is None) == (args.auto_target_point is None):
                    raise ValueError("min-distance requires exactly one of target-object or target-point")
                target = (resolve_target_object(level, args.auto_target_object)
                          if args.auto_target_object is not None else target_from_point(args.auto_target_point))
            else:
                if args.auto_target_point is not None or (args.auto_target_object is not None
                        and args.auto_objective not in ("earliest-interaction", "earliest-detection")):
                    raise ValueError("target-point/object requires min-distance, earliest-interaction, or earliest-detection")
                target = None
            if args.auto_objective in ("earliest-interaction", "earliest-detection") and args.auto_target_object is None:
                raise ValueError(f"{args.auto_objective} requires target-object")
            if args.auto_arrival_start is not None and args.auto_objective not in EARLIEST_OBJECTIVES:
                raise ValueError("arrival-start requires earliest-arrival, earliest-interaction, or earliest-detection")
            if args.auto_require_jumps and args.auto_require_jump_region is not None:
                raise ValueError("require-jumps cannot be combined with require-jump-region")
            if args.auto_require_jump_frames is not None and args.auto_require_jump_region is None:
                raise ValueError("require-jump-frames requires require-jump-region")
            interaction_target = (resolve_detection_target(level, args.auto_target_object)
                                  if args.auto_objective == "earliest-detection" else
                                  resolve_interaction_target(level, args.auto_target_object)
                                  if args.auto_objective == "earliest-interaction" else None)
            required = tuple(resolve_interaction_requirement(level, name)
                             for name in args.auto_require_interaction)
            if args.auto_require_reference_interactions:
                from nv14_replay import simulate_through_frame
                reference_state = simulate_through_frame(level, replay.frames, frame)
                required = merge_interaction_requirements(required,
                    reference_interaction_requirements(level, reference_state))
            avoided = tuple(resolve_interaction_avoidance(level, name)
                            for name in args.auto_avoid_interaction)
            goal = EndpointGoal(
                target_frame=frame, objective=args.auto_objective, target=target,
                target_region=args.auto_target_region,
                target_circle=args.auto_target_circle,
                velocity_frames=args.auto_velocity_frames,
                arrival_start=(start if args.auto_arrival_start is None else args.auto_arrival_start)
                if args.auto_objective in EARLIEST_OBJECTIVES else 0,
                secondary_objective=args.auto_secondary_objective,
                interaction_target=interaction_target,
                x_window=args.auto_x_window, y_window=args.auto_y_window,
                vx_window=args.auto_vx_window, vy_window=args.auto_vy_window,
                required_interactions=required, avoided_interactions=avoided,
                required_jumps=tuple(args.auto_require_jumps),
                require_region=args.auto_require_region,
                require_region_frames=args.auto_require_region_frames,
                **_drone_goal_kwargs(level, args.auto_require_drone_detection,
                                     args.auto_require_drone_detection_frames),
                required_floorguard_detections=_resolve_floorguard_detection(level, args.auto_require_floorguard_detection),
                require_floorguard_detection_frames=args.auto_require_floorguard_detection_frames,
                forbidden_drone_detections=_resolve_drone_detection(level, args.auto_no_drone_detection, option="no-drone-detection"),
                no_drone_detection_frames=args.auto_no_drone_detection_frames,
                survive_after_goal=getattr(args, "auto_survive_after_goal", 0),
                require_jump_region=args.auto_require_jump_region,
                require_jump_frames=(args.auto_require_jump_frames or (start, frame))
                if args.auto_require_jump_region is not None else None,
            )
            endpoint_budget = resolve_auto_endpoint_iterations(
                full_run_iterations=args.iterations,
                endpoint_iterations=args.auto_endpoint_iterations,
                endpoint_iterations_per_frame=args.auto_endpoint_iterations_per_frame,
                range_start=start,
                range_end=frame if end is None else end,
            )
            endpoint_config = AutoEndpointConfig(
                iterations=endpoint_budget, beam_width=args.beam,
                max_retime=args.max_retime,
                seed=(int.from_bytes(os.urandom(8), "big") if args.seed == "random"
                      else 0 if args.seed is None else int(args.seed)),
                range_start=start, range_end=end,
                mutation_span=args.auto_mutation_span,
                route_mutations=args.auto_mutations,
                completion_policy=args.auto_completion_policy,
                repair_steps=args.auto_endpoint_repair_steps,
                repair_lookback=args.auto_endpoint_repair_lookback,
                auto_mutation_share=args.auto_endpoint_auto_mutation_share,
                progressive_refinement=args.auto_progressive_refinement,
                refinement_share=args.auto_refinement_share,
                adaptive_refinement=args.auto_adaptive_refinement,
                refinement_cycle=args.auto_refinement_cycle,
                refinement_polish=args.auto_refinement_polish,
                refinement_chain_steps=args.auto_refinement_chain_steps,
                shared_refinement_proposals=args.auto_shared_refinement_proposals,
                performance_stats=args.auto_performance_stats,
            )
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc

        endpoint_start = time.monotonic()
        endpoint_checkpoints = 0

        def endpoint_elapsed() -> str:
            seconds = max(0, int(time.monotonic() - endpoint_start))
            hours, remainder = divmod(seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

        def endpoint_status(phase: str, message: str, *, new_best: bool = False,
                            input_only: bool = False, baseline: bool = False) -> None:
            line = (f"[{time.strftime('%H:%M:%S')}] [auto:{phase}] "
                    f"{message}; elapsed {endpoint_elapsed()}")
            if new_best:
                _print_best_line(line, color=common_config.color)
            elif input_only:
                _print_temporary_line(line, color=common_config.color)
            elif baseline:
                _print_baseline_line(line, color=common_config.color)
            else:
                print(line, flush=True)

        endpoint_status(
            "parallel", f"endpoint objective {goal.objective}; "
            f"editable frames {endpoint_config.range_start}:"
            f"{frame if endpoint_config.range_end is None else endpoint_config.range_end}; "
            f"iterations per worker {endpoint_config.iterations}; seed {endpoint_config.seed}; "
            f"workers {max(1, args.workers)}; rounds {args.auto_runs}; "
            f"Auto mutation share {endpoint_config.auto_mutation_share:.0%}; "
            f"progressive refinement {'on' if endpoint_config.progressive_refinement else 'off'}; "
            f"initial Local share {endpoint_config.refinement_share:.0%}; "
            f"one-frame polishing {'on' if endpoint_config.progressive_refinement and endpoint_config.refinement_polish else 'off'}; "
            f"Local repair chain {endpoint_config.refinement_chain_steps if endpoint_config.progressive_refinement else 0} slots",
        )

        endpoint_best_color = _auto_saved_best_color_reference(
            source, level, output_path, replay_output_path,
            objective=args.auto_objective, endpoint_goal=goal,
            goal_paths=getattr(args, "_goal_config_paths", ()),
        )

        def endpoint_output(candidate):
            # A standalone endpoint checkpoint should be an edit of the input
            # only through its verified goal. Full-run Auto is handled in a
            # separate path; completion-policy=complete still needs to finish.
            candidate_frames = tuple(editable_frames(candidate.frames))
            expected = candidate.evaluation
            restored = (_preserve_endpoint_post_goal_inputs(
                replay.frames, candidate_frames, goal, expected.frame)
                if endpoint_config.completion_policy == "checkpoint"
                else candidate_frames)
            replay_text = encode_complex_replay(restored)
            packed = tuple(editable_frames(decode_complex_replay(replay_text).frames))
            result = verify_endpoint(level, packed, goal, expected=expected)
            if endpoint_config.completion_policy == "complete":
                completed = evaluate_replay_with_sentinel(level, packed)
                if not completed.valid or completed.finish_tick != len(packed):
                    raise ValueError("packed endpoint replay does not complete on its neutral sentinel")
            cleaned, result = _clean_verified_endpoint_output(
                level, packed, goal, result,
                editable_ranges=((endpoint_config.range_start,
                    goal.target_frame if endpoint_config.range_end is None
                    else endpoint_config.range_end),))
            return encode_complex_replay(cleaned), cleaned, result

        def save_endpoint_best(candidate):
            nonlocal endpoint_checkpoints
            # Never export a post-arrival mutation. A constraint that requires
            # the removed changes makes this a nonpublishable checkpoint.
            try:
                replay_text, _, e = endpoint_output(candidate)
            except ValueError as exc:
                endpoint_status("checkpoint", f"skipped candidate: {exc}")
                return
            _write_result(source, output_path, replay_output_path, replay_text)
            endpoint_checkpoints += 1

            gap = endpoint_exit_edge_distance(level, goal, e)
            distance_text = (f" (distance to exit {gap:.2f})"
                             if gap is not None else "")
            absolute = endpoint_best_color.new_absolute_best(e.objective_key)
            endpoint_status(
                "checkpoint", f"saved best #{endpoint_checkpoints}: "
                f"frame {e.frame}{distance_text}; score {e.score:.12g}; "
                f"position ({e.x:.12g}, {e.y:.12g}); "
                f"velocity ({e.vx:.12g}, {e.vy:.12g})" +
                (f"; secondary {goal.secondary_objective}={e.secondary_value:.15g}"
                 if goal.secondary_objective is not None else "") +
                ("; new absolute best" if absolute else "; improves input only"),
                new_best=absolute, input_only=not absolute,
            )

        def show_endpoint_progress(message: str) -> None:
            if message.startswith("baseline:"):
                endpoint_status("baseline", message[len("baseline:"):].strip(), baseline=True)
            elif "starting " in message or " finished; " in message:
                endpoint_status("parallel", message)
            elif "proposals (" in message or "distinct evaluations;" in message:
                endpoint_status("beam", message)
            else:
                endpoint_status("parallel", message)

        try:
            baseline, winner, count = optimise_auto_endpoint_campaign(
                level, replay.frames, goal, endpoint_config,
                workers=max(1, args.workers), runs=args.auto_runs,
                best_callback=save_endpoint_best,
                progress=show_endpoint_progress,
            )
            if winner is None:
                raise ValueError("no feasible endpoint found; no output was written")
            replay_text, packed, verified = endpoint_output(winner)
            if not verified.feasible:
                raise ValueError("packed replay does not satisfy endpoint goal")
            _write_result(source, output_path, replay_output_path, replay_text)
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        final_gap = endpoint_exit_edge_distance(level, goal, verified)
        final_distance = (f" (distance to exit {final_gap:.2f})"
                          if final_gap is not None else "")
        endpoint_status(
            "parallel", f"endpoint search complete: {count:,} distinct evaluations; "
            f"baseline score {baseline.evaluation.score:.12g}; "
            f"final score {verified.score:.12g}; frame {verified.frame}{final_distance}; "
            f"{endpoint_checkpoints} verified improvement(s)" +
            (f"; secondary {goal.secondary_objective}={verified.secondary_value:.15g}"
             if goal.secondary_objective is not None and verified.feasible else ""),
        )
        return

    if args.mode == "auto":
        if args.auto_postroll != 1:
            raise SystemExit(
                "Auto uses exactly one neutral sentinel; --auto-postroll must be 1"
            )
        effective_auto_extra_ticks = (
            args.auto_max_extra_ticks
            if args.auto_max_extra_ticks is not None
            else GOLD_BONUS_TICKS
            if args.auto_objective == AUTO_OBJECTIVE_HIGHSCORE
            else 0
        )
        if effective_auto_extra_ticks < 0:
            raise SystemExit("--auto-max-extra-ticks must be non-negative")
        try:
            auto_range_start, auto_range_end = parse_auto_frame_range(
                args.frame_range,
                target_frame=(
                    len(replay.frames) - 1 + effective_auto_extra_ticks
                ),
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        position_tolerance = args.auto_position_tolerance
        velocity_tolerance = args.auto_velocity_tolerance
        if args.auto_match_tolerance is not None:
            if (
                not math.isfinite(args.auto_match_tolerance)
                or args.auto_match_tolerance < 0
            ):
                raise SystemExit(
                    "--auto-match-tolerance must be finite and non-negative"
                )
            position_tolerance = math.sqrt(args.auto_match_tolerance)
            velocity_tolerance = position_tolerance / 2.0
        if args.seed == "random":
            resume_seed: int | None = None
            if (
                args.auto_resume
                and args.auto_checkpoint is not None
                and args.auto_checkpoint.exists()
            ):
                try:
                    checkpoint_payload = read_auto_checkpoint(
                        args.auto_checkpoint
                    )
                except AutoCheckpointError as exc:
                    raise SystemExit(str(exc)) from exc
                checkpoint_state = checkpoint_payload.get("state")
                if not isinstance(checkpoint_state, Mapping) or type(
                    checkpoint_state.get("base_seed")
                ) is not int:
                    raise SystemExit(
                        "Auto checkpoint does not contain a valid base seed"
                    )
                resume_seed = checkpoint_state["base_seed"]
            if resume_seed is None:
                auto_seed = int.from_bytes(os.urandom(8), "big")
                print(f"[auto:seed] random seed {auto_seed}", flush=True)
            else:
                auto_seed = resume_seed
                print(
                    f"[auto:seed] restored checkpoint seed {auto_seed}",
                    flush=True,
                )
        else:
            auto_seed = 0 if args.seed is None else args.seed
        try:
            auto_config = AutoConfig(
                iterations=args.iterations,
                beam_width=args.beam,
                max_retime=args.max_retime,
                seed=auto_seed,
                repair_window=args.auto_repair_window,
                repair_lookback=args.auto_repair_lookback,
                repair_lookahead=args.auto_lookahead,
                max_alignment=args.auto_max_alignment,
                deterministic_phase=args.auto_deterministic,
                repair_local_limit=args.auto_repair_local_steps,
                repair_beam_width=args.auto_repair_beam_width,
                repair_cache_entries=args.auto_repair_cache_entries,
                repair_adaptive_windows=args.auto_adaptive_repair_windows,
                repair_search_order=args.auto_repair_search_order,
                frame_ahead_repair_multiplier=(
                    args.auto_frame_ahead_repair_multiplier
                ),
                repair_campaign_local_limit=args.auto_campaign_local_steps,
                beam_repair_revisit_limit=(
                    args.auto_beam_repair_revisit_limit
                ),
                splice_repair_revisit_limit=(
                    args.auto_splice_repair_revisit_limit
                ),
                splice_plans_per_pair=args.auto_splice_plans_per_pair,
                auxiliary_beam_seeds=args.auto_auxiliary_beam_seeds,
                range_start=auto_range_start,
                range_end=auto_range_end,
                cheap_pulse_limit=args.auto_cheap_pulses,
                all_input_repair=args.auto_all_input_repair,
                alignment_position_tolerance=position_tolerance,
                alignment_velocity_tolerance=velocity_tolerance,
                objective=args.auto_objective,
                require_reference_gold=args.auto_require_reference_gold,
                max_extra_ticks=args.auto_max_extra_ticks,
            )

            def show_auto_progress(update: AutoProgress) -> None:
                if update.phase == "baseline" and update.best_finish_tick is None:
                    text = f"[auto:baseline] {update.message}"
                elif update.phase == "baseline":
                    distance = (
                        f" (distance to exit {update.best_exit_edge_distance:.2f})"
                        if update.best_exit_edge_distance is not None
                        else ""
                    )
                    score = (
                        f"; score {update.best_objective_value}; "
                        f"gold {update.best_gold_count} "
                        f"(+{update.best_gold_bonus_ticks} ticks)"
                        if update.objective == AUTO_OBJECTIVE_HIGHSCORE
                        else ""
                    )
                    message = update.message
                    prefix = f"source verified at finish tick {update.best_finish_tick}"
                    if message.startswith(prefix):
                        message = f"{prefix}{distance}{message[len(prefix):]}"
                    text = (
                        f"[auto:baseline] {message}{score}; "
                        f"budget {update.budget} evaluations"
                    )
                else:
                    if update.objective == AUTO_OBJECTIVE_HIGHSCORE:
                        best = (
                            f"best score {update.best_objective_value} "
                            f"(finish {update.best_finish_tick}, "
                            f"gold {update.best_gold_count}, "
                            f"bonus {update.best_gold_bonus_ticks}); "
                            if update.best_finish_tick is not None
                            else ""
                        )
                    else:
                        best = (
                            f"best {update.best_finish_tick}; "
                            if update.best_finish_tick is not None
                            else ""
                        )
                    if update.repair_index:
                        campaign = (
                            f"campaign {update.campaign_index}; "
                            if update.campaign_index
                            else ""
                        )
                        repair = (
                            f"repair {update.repair_index}; {campaign}"
                            f"{update.local_simulations:,} local steps; "
                        )
                    else:
                        repair = ""
                    text = (
                        f"[auto:{update.phase}] "
                        f"{update.macro_evaluations}/{update.budget} evaluations; "
                        f"{best}{repair}{update.message}"
                    )
                if update.phase == "baseline":
                    _print_baseline_line(text, color=common_config.color)
                else:
                    print(text, flush=True)

            auto_stdout_start = time.monotonic()

            def auto_elapsed() -> str:
                seconds = max(0, int(time.monotonic() - auto_stdout_start))
                hours, remainder = divmod(seconds, 3600)
                minutes, seconds = divmod(remainder, 60)
                return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

            def auto_system_time() -> str:
                return time.strftime("%H:%M:%S")

            def show_auto_status(message: str) -> None:
                print(
                    f"[{auto_system_time()}] {message}; elapsed {auto_elapsed()}",
                    flush=True,
                )

            full_run_best_color = _auto_saved_best_color_reference(
                source, level, output_path, replay_output_path,
                objective=auto_config.objective,
            )
            checkpoint_count = 0

            def clean_auto_output(frames):
                # Explicit Auto ranges protect existing inputs as well as
                # search mutations. A pulse crossing a boundary stays intact.
                end = len(frames) - 1 if auto_config.range_end is None else auto_config.range_end
                return clean_ineffective_air_jumps(
                    level, frames, completed_run=True,
                    editable_ranges=((auto_config.range_start, end),))

            def save_auto_best(candidate: AutoCandidate) -> None:
                nonlocal checkpoint_count
                checkpoint_frames = clean_auto_output(candidate.frames)
                checkpoint_replay = encode_complex_replay(checkpoint_frames)
                packed_frames = editable_frames(
                    decode_complex_replay(checkpoint_replay).frames
                )
                try:
                    packed_verification = verify_trimmed_replay(
                        level,
                        packed_frames,
                        expected_finish_tick=candidate.finish_tick,
                        expected_gold_mask=candidate.evaluation.final_gold_mask,
                        expected_gold_bonus_ticks=candidate.evaluation.gold_bonus_ticks,
                    )
                except ValueError as exc:
                    raise RuntimeError(
                        f"best-run checkpoint verification failed: {exc}"
                    ) from exc
                _write_result(
                    source,
                    output_path,
                    replay_output_path,
                    checkpoint_replay,
                )
                checkpoint_count += 1
                edge_distance = pre_finish_exit_edge_distance(
                    level, packed_verification
                )
                distance = (
                    f" (distance to exit {edge_distance:.2f})"
                    if edge_distance is not None
                    else ""
                )
                # Compare the exact verified, serialized checkpoint with
                # saved records, not the pre-serialization worker evaluation.
                saved_key = auto_candidate_outcome_key(
                    AutoCandidate((*packed_frames, InputFrame()),
                                  packed_verification, "verified checkpoint"),
                    auto_config.objective,
                )
                absolute = full_run_best_color.new_absolute_best(saved_key)
                report_best = _print_best_line if absolute else _print_temporary_line
                if absolute:
                    status_suffix = "; new absolute best"
                elif not full_run_best_color.comparable:
                    status_suffix = "; absolute best unknown (saved reference unverifiable)"
                else:
                    status_suffix = "; improves input only"
                if auto_config.objective == AUTO_OBJECTIVE_HIGHSCORE:
                    report_best(
                        f"[{auto_system_time()}] "
                        f"[auto:checkpoint] saved best #{checkpoint_count}: "
                        f"score {candidate.evaluation.highscore_value}; "
                        f"finish {candidate.finish_tick}{distance}; "
                        f"gold {candidate.evaluation.gold_count}; "
                        f"elapsed {auto_elapsed()}{status_suffix}",
                        color=common_config.color,
                    )
                else:
                    report_best(
                        f"[{auto_system_time()}] "
                        f"[auto:checkpoint] saved best #{checkpoint_count}: "
                        f"finish {candidate.finish_tick}{distance}; "
                        f"elapsed {auto_elapsed()}{status_suffix}",
                        color=common_config.color,
                    )

            auto_campaign = optimise_autonomous_campaign(
                level,
                replay.frames,
                auto_config,
                parent_frames=auto_parent_frames,
                workers=args.workers,
                runs=args.auto_runs,
                stagnation_runs=args.auto_stagnation_runs,
                progress=show_auto_progress,
                best_callback=save_auto_best,
                status=show_auto_status,
                search=optimise_autonomous,
                checkpoint_path=args.auto_checkpoint,
                resume=args.auto_resume,
                level_identifier=(source.level_id or combined.name or None),
            )
            auto_result = auto_campaign.result
        except (RuntimeError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc

        optimised_frames = clean_auto_output(auto_result.frames)
        replay_string = encode_complex_replay(optimised_frames)

        # Verify the actual serialized representation, including canonicalized
        # jump-trigger bits, rather than trusting only the in-memory proposal.
        packed_frames = editable_frames(
            decode_complex_replay(replay_string).frames
        )
        try:
            packed_verification = verify_trimmed_replay(
                level,
                packed_frames,
                expected_finish_tick=auto_result.finish_tick,
                expected_gold_mask=auto_result.gold_mask,
                expected_gold_bonus_ticks=auto_result.gold_bonus_ticks,
            )
        except ValueError as exc:
            raise SystemExit(
                f"final packed replay verification failed: {exc}; no output was written"
            ) from exc
        if not packed_verification.valid:
            raise SystemExit(
                "final packed replay was not a live completed route; "
                "no output was written"
            )

        _write_result(source, output_path, replay_output_path, replay_string)

        changed = changed_frame_indices(source_frames, optimised_frames)
        saved = auto_result.baseline_finish_tick - auto_result.finish_tick
        stats = auto_result.stats
        print()
        print(f"auto objective: {auto_result.objective}")
        if auto_result.objective == AUTO_OBJECTIVE_HIGHSCORE:
            raw_change = auto_result.finish_tick - auto_result.baseline_finish_tick
            raw_change_text = (
                f"{raw_change} ticks slower"
                if raw_change > 0
                else f"{-raw_change} ticks faster"
                if raw_change < 0
                else "same raw time"
            )
            _print_baseline_line(
                f"auto baseline: finish {auto_result.baseline_finish_tick}; "
                f"gold {auto_result.baseline_gold_count}; "
                f"gold bonus {auto_result.baseline_gold_bonus_ticks}; "
                f"highscore value {auto_result.baseline_objective_value}",
                color=common_config.color,
            )
            print(
                f"auto optimised: finish {auto_result.finish_tick} "
                f"({raw_change_text}); gold {auto_result.gold_count}; "
                f"gold bonus {auto_result.gold_bonus_ticks}; "
                f"highscore value {auto_result.objective_value}; "
                f"improvement {auto_result.objective_value - auto_result.baseline_objective_value}"
            )

            def format_gold_indices(mask: int) -> str:
                return ", ".join(
                    f"gold:{index}"
                    for index in range(mask.bit_length())
                    if mask & (1 << index)
                ) or "none"

            print(
                "missing reference gold: "
                + format_gold_indices(
                    auto_result.baseline_gold_mask & ~auto_result.gold_mask
                )
            )
            print(
                "additional gold: "
                + format_gold_indices(
                    auto_result.gold_mask & ~auto_result.baseline_gold_mask
                )
            )
        else:
            _print_baseline_line(
                f"auto baseline finish tick: {auto_result.baseline_finish_tick} "
                f"({auto_result.baseline_finish_tick} serialized inputs)",
                color=common_config.color,
            )
            print(
                f"auto optimised finish tick: {auto_result.finish_tick} "
                f"({auto_result.finish_tick} serialized inputs; saved {saved})"
            )
        if auto_result.best.mutations:
            print("winning mutation chain:")
            for mutation in auto_result.best.mutations:
                print(f"  - {mutation}")
        else:
            print("winning mutation chain: source replay retained")
        gold_repair_stats = (
            f"gold repairs={stats.successful_gold_repairs}/"
            f"{stats.gold_repair_attempts}, "
            if auto_result.objective == AUTO_OBJECTIVE_HIGHSCORE
            else ""
        )
        route_control_repair_stats = (
            f"route-control repairs={stats.successful_route_control_repairs}/"
            f"{stats.route_control_repair_attempts}, "
        )
        if auto_campaign.requested_runs == 0:
            evaluation_budget = (
                f"{stats.macro_evaluations} across completed searches"
            )
        else:
            maximum_evaluations = (
                auto_config.iterations
                * auto_campaign.worker_count
                * auto_campaign.requested_runs
            )
            evaluation_budget = (
                f"{stats.macro_evaluations}/{maximum_evaluations}"
            )
        print(
            "parallel campaign: "
            f"workers={auto_campaign.worker_count}, "
            f"rounds={auto_campaign.completed_runs}"
            + (
                "/indefinite"
                if auto_campaign.requested_runs == 0
                else f"/{auto_campaign.requested_runs}"
            )
            + f", completed searches={auto_campaign.completed_searches}, "
            f"iterations per search={auto_config.iterations}"
        )
        print(
            "search statistics: "
            f"macro candidates={stats.macro_candidates}, "
            f"evaluations={evaluation_budget}, "
            f"suffix retimes={stats.raw_retimes}, boundary retimes={stats.boundary_retimes}, "
            f"suffix splices={stats.suffix_splices}, jump mutations={stats.jump_mutations}, "
            f"horizontal pulses={stats.pulse_mutations}, "
            f"direction mutations={stats.direction_mutations}, "
            f"repairs={stats.successful_repairs}/{stats.repair_attempts} "
            f"(jump lookback attempts={stats.jump_repair_attempts}, "
            f"all-input fallbacks={stats.all_input_repairs}), "
            f"structured repairs={stats.structured_repair_attempts}, "
            f"beam repairs={stats.beam_quick_repair_attempts} quick/"
            f"{stats.beam_strategic_repair_attempts} strategic, "
            f"campaigns={stats.repair_campaigns} "
            f"({stats.repair_campaign_attempts} attempts), "
            f"repair frontiers={stats.repair_frontiers_queued} queued/"
            f"{stats.repair_frontiers_dropped} dropped, "
            f"{route_control_repair_stats}"
            f"{gold_repair_stats}"
            f"reference epochs={stats.reference_epochs}, "
            f"local branches={stats.local_branches}, "
            f"local simulations={stats.local_simulations}, "
            f"deduplicated={stats.deduplicated}"
        )
        print("verification diagnostics:")
        for diagnostic in auto_result.diagnostics:
            print(f"  - {diagnostic}")
        print(f"changed frames ({len(changed)}): " + ", ".join(map(str, changed)))
        print(f"wrote {output_path}")
        if replay_output_path is not None:
            print(f"wrote {replay_output_path}")
        if auto_campaign.interrupted:
            print(
                "auto search interrupted cleanly; wrote the best verified "
                "result produced before shutdown"
            )
            raise SystemExit(130)
        return

    local_goal_paths = (_local_saved_goal_paths(
        args, common_config.config_path, input_path)
        if args.mode == "local" else ())
    if local_config is not None and local_config.search == "population":
        _run_local_population(
            source, level, replay.frames, local_config,
            input_path=input_path, output_path=output_path,
            replay_output_path=replay_output_path,
            config_path=common_config.config_path,
            color=common_config.color,
            goal_paths=local_goal_paths,
        )
        return

    mode_config = local_config if args.mode == "local" else jump_pattern_config
    if mode_config is None:
        raise SystemExit(f"no typed configuration was built for mode {args.mode!r}")
    target_frame = mode_config.target_frame
    if target_frame is None:
        raise SystemExit(
            "--target-frame is required for local and jump-pattern unless "
            "--list-objects is used"
        )
    frame_range_spec = mode_config.frame_range
    objective_name = mode_config.objective
    target_object_selector = mode_config.target_object
    target_point_value = mode_config.target_point
    x_window = mode_config.x_window
    y_window = mode_config.y_window
    vx_window = mode_config.vx_window if isinstance(mode_config, LocalConfig) else None
    vy_window = mode_config.vy_window if isinstance(mode_config, LocalConfig) else None
    python_resimulate = mode_config.python_resimulate

    if isinstance(mode_config, LocalConfig):
        local_inputs = mode_config.local_inputs
        physics_prune = mode_config.physics_prune
        jump_start_mutation = mode_config.jump_start_mutation
        jump_length_mutation = mode_config.jump_length_mutation
        immutable_jumps = mode_config.immutable_jumps
        window_order = mode_config.window_order
        require_interaction_selectors = mode_config.require_interaction
        avoid_interaction_selectors = mode_config.avoid_interaction
        require_reference_interactions = mode_config.require_reference_interactions
        window_size = mode_config.window_size
        passes = mode_config.passes
        minimum_improvement = mode_config.minimum_improvement
        local_window_shape = mode_config.window_shape
        window_span = mode_config.window_span
        windows_per_pass = mode_config.windows_per_pass
        restarts = mode_config.restarts
        local_workers = mode_config.workers
    else:
        local_inputs = "all"
        physics_prune = False
        jump_start_mutation = 0
        jump_length_mutation = 0
        immutable_jumps = ()
        window_order = "forward"
        require_interaction_selectors = ()
        avoid_interaction_selectors = ()
        require_reference_interactions = False
        window_size = 0
        passes = 0
        minimum_improvement = 0.0
        local_window_shape = "contiguous"
        window_span = None
        windows_per_pass = None
        restarts = 1
        local_workers = 0

    mode_seed = local_config.seed if local_config is not None else None
    if mode_seed == "random":
        raise SystemExit("--seed random is only supported with the auto subcommand")

    if target_frame < 0 or target_frame >= replay.tick_count:
        raise SystemExit(
            f"target frame must be between 0 and {replay.tick_count - 1}"
        )
    try:
        if args.mode == "local":
            frame_ranges = parse_frame_ranges(
                frame_range_spec or f"0:{target_frame}",
                target_frame=target_frame,
            )
            range_start = frame_ranges[0][0]
            range_end = frame_ranges[-1][1]
        else:
            range_start, range_end = parse_frame_range(
                frame_range_spec or f"0:{target_frame}",
                target_frame=target_frame,
            )
            frame_ranges = ((range_start, range_end),)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    objective_target: TargetSelection | None = None
    if objective_name == "min-distance":
        if (target_object_selector is None) == (target_point_value is None):
            raise SystemExit(
                "--objective min-distance requires exactly one of "
                "--target-object or --target-point"
            )
        try:
            objective_target = (
                resolve_target_object(level, target_object_selector)
                if target_object_selector is not None
                else target_from_point(target_point_value)
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    elif target_object_selector is not None or target_point_value is not None:
        raise SystemExit(
            "--target-object/--target-point require --objective min-distance"
        )

    objective = objective_function(objective_name, objective_target)

    if args.mode != "local" and (
        require_interaction_selectors
        or require_reference_interactions
        or avoid_interaction_selectors
    ):
        raise SystemExit(
            "--require-interaction, --require-reference-interactions, and "
            "--avoid-interaction require the local subcommand"
        )
    try:
        required_interactions = tuple(
            resolve_interaction_requirement(level, selector)
            for selector in require_interaction_selectors
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        avoided_interactions = tuple(
            resolve_interaction_avoidance(level, selector)
            for selector in avoid_interaction_selectors
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    original_editable = source_frames
    baseline = evaluate(
        level,
        original_editable,
        target_frame,
        objective,
        x_window=x_window,
        y_window=y_window,
        vx_window=vx_window,
        vy_window=vy_window,
    )
    retimed_seed_eval = (
        evaluate(
            level,
            replay.frames,
            target_frame,
            objective,
            x_window=x_window,
            y_window=y_window,
            vx_window=vx_window,
            vy_window=vy_window,
        )
        if applied_retimes
        else None
    )
    reference_required_interactions: tuple[InteractionRequirement, ...] = ()
    if args.mode == "local" and require_reference_interactions:
        reference_state = (
            retimed_seed_eval.state
            if retimed_seed_eval is not None
            else baseline.state
        )
        reference_required_interactions = reference_interaction_requirements(
            level, reference_state
        )
    effective_required_interactions = merge_interaction_requirements(
        required_interactions,
        reference_required_interactions,
    )
    effective_avoided_interactions = merge_interaction_avoidances(
        avoided_interactions
    )

    jump_mutation_enabled = (
        jump_start_mutation != 0 or jump_length_mutation != 0
    )
    if jump_start_mutation < 0 or jump_length_mutation < 0:
        raise SystemExit("--jump-start-mutation and --jump-length-mutation must be non-negative")
    if jump_mutation_enabled and (
        args.mode != "local" or local_inputs != "direction"
    ):
        raise SystemExit(
            "jump mutation requires the local subcommand with "
            "--local-inputs direction"
        )
    if jump_mutation_enabled and window_order not in ("random", "mixed"):
        raise SystemExit(
            "jump mutation requires --window-order random or mixed"
        )
    if immutable_jumps and not jump_mutation_enabled:
        raise SystemExit(
            "--immutable-jumps requires --jump-start-mutation or "
            "--jump-length-mutation"
        )

    if physics_prune and (
        args.mode != "local" or local_inputs != "direction"
    ):
        raise SystemExit(
            "--physics-prune requires the local subcommand with "
            "--local-inputs direction"
        )

    fixed_jump_frames = (
        jump_pattern_config.fixed_jump_frames
        if jump_pattern_config is not None
        else ()
    )
    if fixed_jump_frames and args.mode != "jump-pattern":
        raise SystemExit(
            "--fixed-jump-frames requires the jump-pattern subcommand"
        )

    bp = baseline.state.player
    _print_baseline_line(
        f"baseline frame {target_frame}: "
        f"x={bp.pos.x:.15f}, y={bp.pos.y:.15f}; score={baseline.score:.15g}",
        color=common_config.color,
    )

    jump_results: list[JumpSearchResult] | None = None
    local_checkpoint_written = False
    local_saved_best_color = None
    if args.mode == "local":
        # Local windows maximises Evaluation.score; the shared checkpoint
        # comparator expects ascending keys. Re-evaluate historical outputs
        # with this run's fixed-frame goal, not completed-run timing.
        def fixed_local_rank(saved_frames: tuple[InputFrame, ...]) -> tuple | None:
            # Local materialises a neutral tail if the input is shorter than
            # the fixed goal frame; apply the same rule to historical records.
            saved_frames = saved_frames + (InputFrame(),) * max(
                0, target_frame + 1 - len(saved_frames))
            if effective_required_interactions or effective_avoided_interactions:
                candidate = evaluate(
                    level, saved_frames, target_frame, objective,
                    x_window=x_window, y_window=y_window,
                    vx_window=vx_window, vy_window=vy_window,
                    required_interactions=effective_required_interactions,
                    avoided_interactions=effective_avoided_interactions,
                )
            else:
                # Match the independently verified native Local checkpoint
                # score, especially for strict float comparisons at ties.
                candidate = evaluate_fixed_replay_native(
                    level, saved_frames, target_frame, objective,
                    x_window=x_window, y_window=y_window,
                    vx_window=vx_window, vy_window=vy_window,
                )
            if (not candidate.feasible or candidate.missing_interactions
                    or candidate.violated_interactions):
                return None
            if local_inputs == "direction":
                if (jump_press_frames(saved_frames, target_frame) -
                        successful_jump_frames(level, saved_frames, target_frame)):
                    return None
            return (-candidate.score,)

        local_saved_best_color = _auto_saved_best_color_reference(
            source, level, output_path, replay_output_path,
            objective=objective_name, fixed_frame_rank=fixed_local_rank,
            goal_paths=local_goal_paths,
            display_context="local",
        )
    if args.mode == "jump-pattern":
        assert jump_pattern_config is not None
        jump_min, jump_max = jump_pattern_config.jumps
        length_min, length_max = jump_pattern_config.jump_length
        jump_results = optimise_jump_patterns(
            level,
            replay.frames,
            target_frame=target_frame,
            range_start=range_start,
            range_end=range_end,
            objective_name=objective_name,
            objective_target=objective_target,
            jump_count_min=jump_min,
            jump_count_max=jump_max,
            jump_length_min=length_min,
            jump_length_max=length_max,
            minimum_gap=jump_pattern_config.minimum_gap,
            top_results=jump_pattern_config.top_results,
            fixed_jump_frames=fixed_jump_frames,
            x_window=x_window,
            y_window=y_window,
            workers=jump_pattern_config.workers,
            python_resimulate=python_resimulate,
        )
        if not jump_results:
            raise SystemExit(
                "no feasible jump pattern with the requested successful-jump "
                "count/length/fixed-frame constraints was found; no output was written"
            )
        best = jump_results[0]
        optimised_frames = apply_jump_pattern(
            replay.frames,
            range_start=range_start,
            range_end=range_end,
            pulses=best.pulses,
        )
        # The retained result already carries the native terminal view or the
        # opt-in Python-resimulated state. Packed-output verification below is
        # the only additional full replay pass.
        final_eval = best.evaluation
    else:
        def checkpoint_local_best(run: LocalSearchRunResult) -> bool:
            nonlocal local_checkpoint_written
            # A completed worker trajectory is only a proposal. Verify the
            # exact serialized replay from frame zero before it can replace a
            # previously valid checkpoint on disk.
            try:
                checkpoint_replay, _packed_frames, _packed_evaluation = (
                    _verify_packed_replay_for_output(
                        level,
                        run.frames,
                        target_frame=target_frame,
                        objective=objective,
                        expected_evaluation=run.evaluation,
                        x_window=x_window,
                        y_window=y_window,
                        vx_window=vx_window,
                        vy_window=vy_window,
                        required_interactions=effective_required_interactions,
                        avoided_interactions=effective_avoided_interactions,
                        expected_missing_jump_frames=(
                            run.missing_required_jump_frames
                        ),
                        require_successful_jump_presses=(
                            local_inputs == "direction"
                        ),
                        python_resimulate=python_resimulate,
                    )
                )
            except ValueError:
                return False
            _write_result(
                source,
                output_path,
                replay_output_path,
                checkpoint_replay,
            )
            local_checkpoint_written = True
            e = _packed_evaluation
            p = e.state.player
            absolute = local_saved_best_color.new_absolute_best((-e.score,))
            report = _print_best_line if absolute else _print_temporary_line
            report(
                f"[local:best] verified checkpoint at frame {target_frame}; "
                f"score {e.score:.15g}; "
                f"position ({p.pos.x:.12g}, {p.pos.y:.12g})"
                + ("; new absolute best" if absolute else "; improves input only"),
                color=common_config.color,
            )
            return True

        try:
            optimised_frames, final_eval = optimise_local_windows(
                level,
                replay.frames,
                target_frame=target_frame,
                range_start=range_start,
                range_end=range_end,
                frame_ranges=frame_ranges,
                objective_name=objective_name,
                objective_target=objective_target,
                window_size=window_size,
                local_beam_width=mode_config.local_beam_width,
                local_search_cache_entries=mode_config.local_search_cache_entries,
                local_adaptive_windows=mode_config.local_adaptive_windows,
                local_search_ticks=mode_config.local_search_ticks,
                passes=passes,
                minimum_improvement=minimum_improvement,
                x_window=x_window,
                y_window=y_window,
                vx_window=vx_window,
                vy_window=vy_window,
                local_inputs=local_inputs,
                physics_prune=physics_prune,
                window_order=window_order,
                window_shape=local_window_shape,
                window_span=window_span,
                windows_per_pass=windows_per_pass,
                restarts=restarts,
                seed=mode_seed,
                jump_start_mutation=jump_start_mutation,
                jump_length_mutation=jump_length_mutation,
                immutable_jumps=immutable_jumps,
                required_interactions=required_interactions,
                avoided_interactions=avoided_interactions,
                require_reference_interactions=require_reference_interactions,
                workers=local_workers,
                best_run_callback=checkpoint_local_best,
                python_resimulate=python_resimulate,
            )
        except (RuntimeError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc

    try:
        replay_string, packed_frames, packed_eval = (
            _verify_packed_replay_for_output(
                level,
                optimised_frames,
                target_frame=target_frame,
                objective=objective,
                expected_evaluation=final_eval,
                x_window=x_window,
                y_window=y_window,
                vx_window=vx_window,
                vy_window=vy_window,
                required_interactions=(
                    effective_required_interactions
                    if args.mode == "local"
                    else ()
                ),
                avoided_interactions=(
                    effective_avoided_interactions
                    if args.mode == "local"
                    else ()
                ),
                require_successful_jump_presses=(
                    args.mode == "local" and local_inputs == "direction"
                ),
                python_resimulate=python_resimulate,
            )
        )
    except ValueError as exc:
        output_status = (
            "the most recent verified local checkpoint remains on disk"
            if args.mode == "local" and local_checkpoint_written
            else "no output was written"
        )
        raise SystemExit(
            f"final packed replay verification failed: {exc}; {output_status}"
        ) from exc
    optimised_frames = packed_frames
    final_eval = packed_eval

    _write_result(source, output_path, replay_output_path, replay_string)

    changed = changed_frame_indices(original_editable, optimised_frames)
    fp = final_eval.state.player
    print()
    if jump_results is not None:
        print("ranked jump patterns (start+hold):")
        for rank, result in enumerate(jump_results, start=1):
            p = result.evaluation.state.player
            pulse_text = ", ".join(str(pulse) for pulse in result.pulses)
            line = (
                f"  {rank:>2}. score={result.score:.17g}; "
                f"position=({p.pos.x:.15g}, {p.pos.y:.15g}); "
                f"jumps={pulse_text}"
            )
            if rank == 1 and result.evaluation.score < baseline.score:
                _print_best_line(line, color=common_config.color)
            else:
                print(line)
        print()
    if retimed_seed_eval is not None:
        rp = retimed_seed_eval.state.player
        print(
            f"retimed seed frame {target_frame}: "
            f"x={rp.pos.x:.15f}, y={rp.pos.y:.15f}"
        )
    print(
        f"optimised frame {target_frame}: "
        f"x={fp.pos.x:.15f}, y={fp.pos.y:.15f}"
    )
    if objective_target is not None:
        baseline_target, baseline_d2 = objective_target.closest(baseline.state)
        final_target, final_d2 = objective_target.closest(final_eval.state)
        print(
            f"distance target: {objective_target.selector}; "
            f"baseline nearest={baseline_target.label}, "
            f"distance={math.sqrt(baseline_d2):.15f}; "
            f"optimised nearest={final_target.label}, "
            f"distance={math.sqrt(final_d2):.15f}"
        )
    if effective_required_interactions:
        print(
            "required interactions satisfied: "
            + format_interaction_requirements(effective_required_interactions)
        )
    if effective_avoided_interactions:
        print(
            "forbidden interactions avoided: "
            + format_interaction_avoidances(effective_avoided_interactions)
        )
    print(f"changed frames ({len(changed)}): " + ", ".join(map(str, changed)))
    print(f"wrote {output_path}")
    if replay_output_path is not None:
        print(f"wrote {replay_output_path}")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        main()
    except KeyboardInterrupt:
        print(_interrupt_message())
        raise SystemExit(130) from None
