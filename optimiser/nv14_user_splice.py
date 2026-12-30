"""Ordered, user-defined multi-splicing using existing Local/Auto endpoint search.

Unlike stochastic waypoints, every stage is an explicitly named Local goal file.
Partial branches may pass between stages. Each splice is an independent search
objective, not a required waypoint for later stages. Completed results must be
canonically verified and preserve pre-existing route controls.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
import itertools
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, TimeoutError as FutureTimeout
import hashlib
import json
import math
import random
import time

from nv14_score import record_improves
from nv14_auto import (AutoEvaluation, evaluate_replay_with_sentinel,
                       pre_finish_exit_edge_distance_text)
from nv14_endpoint import EndpointGoal, EndpointEvaluator, EndpointEvaluation
from nv14_engine import InputFrame, Level, StaticColliderKind, parse_level_string
from nv14_random_splice import (RandomSpliceConfig, _control_preserved,
                                _local_search, _completed_rank)
from nv14_auto import verify_trimmed_replay
from nv14_replay import editable_frames, decode_complex_replay, encode_complex_replay
from nv14_splice_merge import (verified_suffix_grafts, repair_suffix_grafts,
                               gain_aware_suffix_retimes)
from nv14_splice_backend import (_search_stage as search_splice_stage, splice_config_for_round)
from nv14_local import _LocalExecutorScope


# A merge has hundreds of independent physics verifications, but mutations to
# checkpoint/frontier ranking belong to the coordinator.  Install the (large)
# level once per worker rather than serialising it for every seam attempt.
_MERGE_WORKER_LEVEL: Level | None = None


def _init_merge_worker(level: Level) -> None:
    global _MERGE_WORKER_LEVEL
    _MERGE_WORKER_LEVEL = level


def _verified_merge_join(
    level: Level, prefix: tuple[InputFrame, ...], suffix: tuple[InputFrame, ...],
    centres: tuple[int, ...], lookback: int, completion_required: bool,
    min_prefix_frame: int,
) -> tuple[tuple[InputFrame, ...], ...]:
    """Verify a join's seam centres without touching shared campaign state."""
    seen: set[tuple[InputFrame, ...]] = set()
    result: list[tuple[InputFrame, ...]] = []
    for centre in centres:
        for graft in verified_suffix_grafts(
                level, prefix, suffix, seam_frame=centre,
                lookback=lookback, completion_required=completion_required,
                min_prefix_frame=min_prefix_frame):
            if graft not in seen:
                seen.add(graft)
                result.append(graft)
    return tuple(result)


def _verified_merge_join_worker(
    prefix: tuple[InputFrame, ...], suffix: tuple[InputFrame, ...],
    centres: tuple[int, ...], lookback: int, completion_required: bool,
    min_prefix_frame: int,
) -> tuple[tuple[InputFrame, ...], ...]:
    if _MERGE_WORKER_LEVEL is None:
        raise RuntimeError("merge worker has not been initialised")
    return _verified_merge_join(_MERGE_WORKER_LEVEL, prefix, suffix, centres,
                                lookback, completion_required, min_prefix_frame)


@dataclass(frozen=True)
class UserSpliceStage:
    name: str
    goal: EndpointGoal
    start: int
    end: int
    config_overrides: Mapping[str, object] = field(default_factory=dict)
    simulate_enemies: bool | None = None
    dead_end: bool = False  # Reporting only; never exclude this stage as a seed.


@dataclass(frozen=True)
class UserSpliceResult:
    frames: tuple[InputFrame, ...]
    improvements: int
    attempts: int
    evaluations: int
    # True only for a newly feasible/improved durable stage record or a
    # verified improved completion; a session-only checkpoint is not enough.
    propagation_gain: bool = False


def _search_stage(level: Level, branch: tuple[InputFrame, ...],
                  stage: UserSpliceStage, config: RandomSpliceConfig,
                  rng: random.Random, *, backend_progress: bool = False, **kwargs):
    """Named-stage adapter, optionally showing the normal backend progress.

    The shared stage scheduler traditionally reports only phase/stage totals;
    its Auto and Local engines also produce detailed per-round progress. Show
    those messages for an explicitly selected *single* stage, but keep the
    existing compact multi-splicer output for a full route.
    """
    backend_search = _local_search
    if backend_progress and kwargs.get("progress") is not None:
        report = kwargs["progress"]

        def backend_search(*args, **search_kwargs):
            search_kwargs.setdefault("progress", report)
            return _local_search(*args, **search_kwargs)

    return search_splice_stage(level, branch, stage, config, rng,
                               local_search=backend_search,
                               evaluator_factory=EndpointEvaluator, **kwargs)


def _unique_search_seeds(
    level: Level, branches: Sequence[tuple[InputFrame, ...]], start: int,
) -> list[tuple[InputFrame, ...]]:
    """Search a physical start state and its future input suffix only once.

    Whole-replay equality misses e.g. a saved completed run whose earlier
    button presses differ but whose position, velocity, object state and held
    input history are *exactly* the same at this splice's editable start.
    Compare the complete deterministic simulation state (not rounded x/y)
    and every remaining input: different suffixes can produce different full
    completions and must remain independent search seeds.
    """
    from nv14_replay import simulate_through_frame

    seen: set[tuple] = set()
    unique: list[tuple[InputFrame, ...]] = []
    for frames in branches:
        frames = tuple(frames)
        # A too-short branch is handled by the backend's ordinary preflight;
        # do not silently discard it or compare at a nonexistent frame.
        if start > len(frames):
            unique.append(frames)
            continue
        state = simulate_through_frame(level, frames, start - 1)
        signature = (state.state_key(), frames[start:])
        if signature not in seen:
            seen.add(signature)
            unique.append(frames)
    return unique


def _stage_sources(recent: Sequence[tuple[InputFrame, ...]],
                   two_back: Sequence[tuple[InputFrame, ...]],
                   frontier: int) -> list[tuple[InputFrame, ...]]:
    """Keep the strongest candidates from n-1 AND n-2 as stage n seeds.

    Both lists are already sorted by *their own* stage objective, so the
    n-2 candidates are not spuriously ranked by the n-1 objective. Reserve at
    least one slot for each distinct source, even with frontier=1. Seeds need
    not be feasible at n-1; later checkpoints are checked against their own
    goal, while completed results are independently verified.
    """
    limit = max(2, frontier) if two_back else max(1, frontier)
    if not two_back:
        return list(dict.fromkeys(recent))[:limit]
    recent_quota = (limit + 1) // 2
    back_quota = limit - recent_quota
    result: list[tuple[InputFrame, ...]] = []
    for source, slots in ((recent, recent_quota), (two_back, back_quota)):
        taken = 0
        for candidate in source:
            if candidate not in result:
                result.append(candidate)
                taken += 1
            if taken >= slots:
                break
    # If one source was smaller or overlapped completely, fill the remaining
    # capacity from its partner, without losing the best n-1 or n-2 candidate.
    for candidate in (*recent, *two_back):
        if len(result) >= limit:
            break
        if candidate not in result:
            result.append(candidate)
    return result


def _stage_sources_history(history: Sequence[Sequence[tuple[InputFrame, ...]]],
                           frontier: int) -> list[tuple[InputFrame, ...]]:
    """Add older-stage seeds without displacing the existing n-1/n-2 seeds.

    Keep the exact previous two-frontier selection, then append one distinct
    candidate from each additional stage in recency order. The extra searches
    have additional compute cost, but cannot remove an existing search path.
    """
    sources = [source for source in history if source]
    if not sources:
        return []
    if len(sources) == 1:
        return list(dict.fromkeys(sources[0]))[:max(1, frontier)]
    selected = _stage_sources(sources[0], sources[1], frontier)
    seen = set(selected)
    for source in sources[2:]:
        for candidate in source:
            if candidate not in seen:
                selected.append(candidate)
                seen.add(candidate)
                break
    return selected


def _diverse_saved_archive(
    pool: Mapping[tuple[InputFrame, ...], tuple],
    evaluator: EndpointEvaluator, limit: int,
    preserve: Sequence[tuple[InputFrame, ...]] = (),
) -> list[tuple[InputFrame, ...]]:
    """Preserve quality *and* distinct physical endpoint niches on disk.

    A modest elite quota stays ranked by the actual stage objective. Other
    slots first cover position/velocity niches, with remaining capacity filled
    by the strongest candidates. This affects persistence only, not beam size.
    """
    ordered = sorted(pool, key=pool.__getitem__)
    if len(ordered) <= limit:
        return ordered
    elites = min(len(ordered), max(1, limit // 4))
    selected = list(ordered[:elites])
    seen = set(selected)
    niches: set[tuple[int, int, int, int]] = set()
    def niche(candidate: tuple[InputFrame, ...]) -> tuple[int, int, int, int]:
        sample = evaluator.evaluate(candidate)
        return (round(sample.x / 4), round(sample.y / 4),
                round(sample.vx * 4), round(sample.vy * 4))
    for candidate in selected:
        niches.add(niche(candidate))
    for candidate in ordered[elites:]:
        if len(selected) >= limit:
            break
        category = niche(candidate)
        if category not in niches:
            selected.append(candidate)
            seen.add(candidate)
            niches.add(category)
    for candidate in ordered:
        if len(selected) >= limit:
            break
        if candidate not in seen:
            selected.append(candidate)
            seen.add(candidate)
    # Retain one independently useful interval-fast replay when its score at
    # the current helper is lower-ranked. It remains a complete, replayable
    # frontier member rather than a detached input segment with no state.
    if limit > 1:
        for candidate in preserve[:1]:
            if candidate in pool and candidate not in seen:
                selected[-1] = candidate
                seen.add(candidate)
    # Present the archive in stage-score order, preserving old ranking rules
    # when it is used to recover an active frontier.
    return sorted(selected, key=pool.__getitem__)




def _adapt_named_stage_range(
    stage: UserSpliceStage, earlier: Sequence[EndpointEvaluation | None],
    current: EndpointEvaluation | None, *, lookback: int, warn_frames: int,
    measured_section: int | None = None,
) -> tuple[UserSpliceStage, tuple[str, ...]]:
    """In-memory extension of a stale named splice range; never edit TOML.

    Only use *verified feasible* checkpoint times. n-1 is preferred; if it
    hasn't been reached, n-2 is a fallback. Never shrink a configured range:
    even when arrivals move earlier, the old interval remains searchable.
    """
    predecessor = next((item for item in earlier if item is not None and item.feasible), None)
    start = stage.start
    if predecessor is not None:
        start = min(start, max(0, predecessor.frame - lookback))
    end = stage.end
    if current is not None and current.feasible:
        # New gains can move the *current* arrival before the configured
        # window as well: preserve its timing instead of searching too late.
        start = min(start, current.frame)
        end = max(end, min(stage.goal.target_frame, current.frame))
    warnings: list[str] = []
    if (start, end) != (stage.start, stage.end):
        warnings.append(
            f"{stage.name!r}: configured range {stage.start}:{stage.end} "
            f"does not cover the live route; using {start}:{end} for this search only; "
            "edit the splice file when convenient")
    window_length = end - start + 1
    if window_length > warn_frames:
        warnings.append(f"{stage.name!r}: editable section {window_length} frames "
                        f"exceeds warning threshold {warn_frames}")
    # Never subtract arrival times from unrelated saved checkpoints and call
    # the difference a section. Only a two-goal evaluation on *one replay*
    # establishes a physical traversal length.
    if measured_section is not None and measured_section > warn_frames:
        warnings.append(f"{stage.name!r}: measured section {measured_section} frames "
                        f"exceeds warning threshold {warn_frames}")
    return replace(stage, start=start, end=end), tuple(warnings)

def _materialise_splice_tail(frames: Sequence[InputFrame], target_frame: int
                             ) -> tuple[InputFrame, ...]:
    """Materialise the neutral inputs implicit past a recorded replay's end.

    This is a search-only workspace. A canonically completed source retains
    its original length, and verified outputs are trimmed to their finish tick.
    """
    body = tuple(frames)
    return body + (InputFrame(),) * max(0, target_frame + 1 - len(body))


def _replay_control_prefix(frames: Sequence[InputFrame], goal_frame: int
                           ) -> tuple[InputFrame, ...]:
    """The serialized inputs through an *actual* reached goal (inclusive).

    Search replays may have a shorter canonical tail; use the existing implicit
    neutral-input convention, and ignore cached jump-trigger bits. No physics
    simulation is needed to compare a checkpoint with another saved route.
    """
    padded = _materialise_splice_tail(frames, goal_frame)
    return tuple(editable_frames(padded[:goal_frame + 1]))


def _checkpoint_prefix_id(frames: Sequence[InputFrame], goal_frame: int) -> str:
    """Stable identity of the reached checkpoint, not of its mutable suffix."""
    prefix = _replay_control_prefix(frames, goal_frame)
    return hashlib.sha256(encode_complex_replay(prefix).encode("utf-8")).hexdigest()


def _checkpoint_gain_survives(reference: EndpointEvaluation | None,
                              source: EndpointEvaluation,
                              descendant: EndpointEvaluation | None) -> bool:
    """Retain *frame* gains regardless of a later pixel tie-break loss.

    If the saved source has no frame lead, its meaningful improvement is in
    the goal's objective rank instead. Neither case requires identical inputs.
    """
    if descendant is None or not descendant.feasible:
        return False
    if reference is not None and reference.feasible and source.frame < reference.frame:
        return descendant.frame <= source.frame
    return descendant.objective_key <= source.objective_key


def _spliced_gain_against_input(reference: EndpointEvaluation | None,
                                candidate: EndpointEvaluation | None) -> str:
    """Concise actual goal-frame gain; never pretend fixed-frame goals save time."""
    if candidate is None or not candidate.feasible:
        return "goal missed"
    if reference is None or not reference.feasible:
        return "goal reached"
    delta = reference.frame - candidate.frame
    result = f"{delta:+d}f"
    if delta == 0 and candidate.objective_key < reference.objective_key:
        result += " (better goal score)"
    return result




class _SpliceScoringEndpoint:
    """Score short saved checkpoints using their implicit neutral input tail.

    A named goal's target frame is an *inclusive input index*: target 776
    needs 777 input slots, even when a verified completion was trimmed to
    exactly 776 frames. Keep EndpointEvaluator's strict length validation for
    all non-splice callers; only the named-splice coordinator understands this
    search-workspace convention. Do not change the checkpoint/movie itself.
    """

    def __init__(self, evaluator: EndpointEvaluator, target_frame: int):
        self._evaluator = evaluator
        self._target_frame = target_frame

    def evaluate(self, frames: Sequence[InputFrame]) -> EndpointEvaluation:
        if len(frames) <= self._target_frame:
            frames = _materialise_splice_tail(frames, self._target_frame)
        return self._evaluator.evaluate(frames)

    def __getattr__(self, name: str):
        return getattr(self._evaluator, name)


def _replace_section_inputs(
    base: Sequence[InputFrame], archive: Sequence[InputFrame],
    base_from: int, base_to: int, archive_from: int, archive_to: int,
) -> tuple[InputFrame, ...]:
    """Transplant an archived section between *reached* zero-based frame ticks.

    Endpoint frame N is the input tick that first reached the goal. Preserve
    that tick, then copy input indices N+1 through the later goal's arrival
    tick inclusive. Using the numeric splice labels or target deadlines as
    slice offsets would copy the wrong inputs when arrival is early.

    This is only a proposed search seed: the graft need not reach the later
    goal. The normal stage search gets a chance to repair it before any
    candidate can be accepted or saved.
    """
    if not (0 <= base_from <= base_to < len(base) and
            0 <= archive_from <= archive_to < len(archive)):
        raise ValueError("invalid physical section boundaries for archived splice")
    return (tuple(base[:base_from + 1]) +
            tuple(archive[archive_from + 1:archive_to + 1]) +
            tuple(base[base_to + 1:]))


def _realign_next_section_seed(
    improved: Sequence[InputFrame], reference: Sequence[InputFrame],
    *, improved_arrival: int, reference_arrival: int,
    next_target: int, next_start: int,
    source_endpoint: EndpointEvaluator, next_endpoint: EndpointEvaluator,
    next_level: Level,
) -> tuple[int, tuple[InputFrame, ...]] | None:
    """Offer one verified, bounded inter-splice timing-shift seed.

    Preserve the new checkpoint *through its actual arrival tick*. Copy only
    the old continuation up to the next splice's deadline, never its later
    sections. Neutral input fills the shortened tail. Offsets are attempted
    in deterministic order (exact frame gain first, then +/-1 and +/-2).
    This is a search seed, not a published splice/complete best.
    """
    from nv14_replay import simulate_through_frame

    if (reference_arrival <= improved_arrival or
            improved_arrival >= next_target or reference_arrival >= next_target):
        return None
    # Borrow only the next *actual* section, if that checkpoint is reached;
    # otherwise borrow at most through its deadline. Never shift later stages.
    old_next = next_endpoint.evaluate(
        _materialise_splice_tail(reference, next_target))
    if old_next.feasible and old_next.frame <= reference_arrival:
        return None  # No physical interval between these two goals.
    section_end = old_next.frame if old_next.feasible else next_target
    reference_section = _materialise_splice_tail(reference, section_end)[:section_end + 1]
    for offset, raw in gain_aware_suffix_retimes(
            improved, reference_section,
            prefix_arrival=improved_arrival,
            reference_arrival=reference_arrival):
        proposed = _materialise_splice_tail(raw, next_target)
        if proposed == _materialise_splice_tail(improved, next_target)[:next_target + 1]:
            continue  # Only trailing neutralization changed, not this section.
        reached = source_endpoint.evaluate(proposed)
        if not reached.feasible or reached.frame != improved_arrival:
            continue
        # An immutable prefix that dies before the next editable interval
        # cannot be repaired by mutations confined to that interval.
        if next_start > 0:
            state = simulate_through_frame(
                next_level, proposed, min(next_start - 1, next_target))
            if state.player.dead or state.level_complete:
                continue
        return offset, proposed
    return None


def _stage_improvement_text(goal: EndpointGoal,
                            previous: EndpointEvaluation | None,
                            current: EndpointEvaluation, *,
                            level: Level | None = None) -> str:
    """Human-readable *physical* results, never internal sorting keys.

    A ranking key like (832.0, -90.067) encodes a minimisation order: its
    negative component is NOT a negative player position.  Format actual
    frames, coordinates and secondary values instead.
    """
    def coords(value: EndpointEvaluation) -> str:
        return f"({value.x:.9g}, {value.y:.9g})"

    def metric(value: EndpointEvaluation) -> float | None:
        if goal.objective in ("min-x", "max-x"):
            return value.x
        if goal.objective in ("min-y", "max-y"):
            return value.y
        if goal.objective in ("min-vx", "max-vx"):
            return value.vx
        if goal.objective in ("min-vy", "max-vy"):
            return value.vy
        if goal.objective == "min-distance":
            return math.sqrt(max(0.0, -value.score))
        return None

    if previous is None:
        result = f"frame {current.frame}; position {coords(current)}"
    else:
        frame_text = (f"frame {current.frame}"
                      if previous.frame == current.frame else
                      f"frame {previous.frame} -> {current.frame}")
        result = (f"{frame_text}; position {coords(previous)} -> "
                  f"{coords(current)}")
    if not goal.is_earliest:
        label = "distance" if goal.objective == "min-distance" else goal.objective
        new = metric(current)
        old = metric(previous) if previous is not None else None
        if new is not None:
            result += (f"; {label} {new:.9g}" if old is None else
                       f"; {label} {old:.9g} -> {new:.9g}")
    if goal.secondary_objective is not None:
        label = goal.secondary_objective
        result += (f"; {label} {current.secondary_value:.9g}"
                   if previous is None else
                   f"; {label} {previous.secondary_value:.9g} -> "
                   f"{current.secondary_value:.9g}")
    elif goal.exit_distance_tiebreak and current.pre_finish_exit_distance is not None:
        gap = (pre_finish_exit_edge_distance_text(level, current, precision=9)
               if level is not None else "unavailable")
        old_gap = (pre_finish_exit_edge_distance_text(level, previous, precision=9)
                   if level is not None and previous is not None else None)
        result += (f"; exit proximity {gap}" if old_gap is None else
                   f"; exit proximity {old_gap} -> {gap}")
    return result


def _replay_distance_to_door(level: Level, frames: Sequence[InputFrame]) -> float | None:
    """Raw-input gap before completion, or at the last input if incomplete.

    An LTM or packed replay can include the completion tick and trailing
    padding. Measure the position immediately before the first exit hit, and
    use the actual completed door (not an unrelated nearer exit). Only probe
    the neutral sentinel to identify a hit; do not measure its post-step state.
    """
    doors = {entry.state_index: entry for entry in level.static_world.by_ref.values()
             if entry.kind == StaticColliderKind.EXIT_DOOR}
    if not frames or not doors:
        return None
    state = level.initial_state()
    for frame in itertools.chain(frames, (InputFrame(),)):
        player = state.player
        x, y, radius = player.pos.x, player.pos.y, player.r
        state.step(frame, level.tiles)
        if state.static_state.level_complete:
            door = doors.get(state.static_state.completed_exit_index)
            if door is None:
                return None
            gap = math.hypot(x - door.x, y - door.y) - radius - door.r
            return gap if math.isfinite(gap) else None
    # The last pre-step point was the end of the actual recorded body.
    gaps = [math.hypot(x - door.x, y - door.y) - radius - door.r
            for door in doors.values()]
    return min(gaps) if all(math.isfinite(gap) for gap in gaps) else None


def _scored_exit_gap_text(evaluation: EndpointEvaluation | None) -> str:
    """Render the already verified min-exit-distance (not a raw-body replay)."""
    if (evaluation is None or not evaluation.feasible or
            evaluation.pre_finish_exit_distance is None or
            not math.isfinite(evaluation.secondary_value)):
        return "unavailable"
    return f"{evaluation.secondary_value} px"


def _stage_summary_text(goal: EndpointGoal, evaluation: EndpointEvaluation, *,
                        level: Level | None = None) -> str:
    """Show coordinate objectives once in summaries, without duplicate positions.

    Temporary improvement logs still retain the full physical position; the
    per-round propagation summary only needs the objective being compared.
    """
    objective = goal.objective
    if objective in ("min-x", "max-x", "min-y", "max-y",
                     "min-vx", "max-vx", "min-vy", "max-vy"):
        coordinate = (evaluation.vx if objective.endswith("vx") else
                      evaluation.vy if objective.endswith("vy") else
                      evaluation.x if objective.endswith("-x") else evaluation.y)
        result = f"frame {evaluation.frame}; {objective} {coordinate:.9g}"
        if goal.secondary_objective is not None:
            result += f"; {goal.secondary_objective} {evaluation.secondary_value:.9g}"
        elif (goal.exit_distance_tiebreak and
              evaluation.pre_finish_exit_distance is not None):
            gap = (pre_finish_exit_edge_distance_text(level, evaluation, precision=9)
                   if level is not None else "unavailable")
            result += f"; exit proximity {gap}"
        return result
    # Earliest-arrival / earliest-interaction goals can rank tied frames by
    # a coordinate *secondary* objective.  In that case the primary objective
    # is not min-x/min-y, but displaying the whole position still repeats the
    # coordinate printed as the secondary value.  The evaluator already
    # provides this value in physical (non-negated) units.
    if goal.secondary_objective in ("min-x", "max-x", "min-y", "max-y"):
        return (f"frame {evaluation.frame}; {goal.secondary_objective} "
                f"{evaluation.secondary_value:.9g}")
    return _stage_improvement_text(goal, None, evaluation, level=level)


def _stage_savings_text(goal: EndpointGoal,
                        candidate: EndpointEvaluation,
                        reference: EndpointEvaluation | None,
                        label: str) -> str:
    """Compare physical frames and goal-directed pixel distance, not ranking keys.

    A positive difference is a saving. Purely frame-based objectives have no
    scored pixel metric, so their x/y displacement is labelled as positional.
    """
    if reference is None:
        return f"vs {label}: unavailable (no feasible checkpoint)"
    frames_saved = reference.frame - candidate.frame
    objective = goal.objective
    pixel_saving = None
    pixel_label = objective
    if objective in ("min-x", "max-x", "min-y", "max-y"):
        axis = "x" if objective.endswith("-x") else "y"
        before, after = getattr(reference, axis), getattr(candidate, axis)
        pixel_saving = before - after if objective.startswith("min-") else after - before
    elif objective in ("min-vx", "max-vx", "min-vy", "max-vy"):
        component = "vx" if objective.endswith("vx") else "vy"
        before, after = getattr(reference, component), getattr(candidate, component)
        delta = before - after if objective.startswith("min-") else after - before
        return (f"vs {label}: {frames_saved:+d} frames saved, "
                f"{delta:+.6g} velocity gained ({objective})")
    elif objective == "min-distance":
        # min-distance scores are NEGATIVE SQUARED distances.
        pixel_saving = (math.sqrt(max(0.0, -reference.score)) -
                        math.sqrt(max(0.0, -candidate.score)))
    elif goal.secondary_objective in ("min-x", "max-x", "min-y", "max-y",
                                       "min-exit-distance"):
        pixel_label = goal.secondary_objective
        before, after = reference.secondary_value, candidate.secondary_value
        pixel_saving = (before - after if pixel_label.startswith("min-")
                        else after - before)
    result = f"vs {label}: {frames_saved:+d} frames saved"
    if pixel_saving is not None and math.isfinite(pixel_saving):
        return result + f", {pixel_saving:+.6g} px saved ({pixel_label})"
    if all(math.isfinite(v) for v in (reference.x, reference.y, candidate.x, candidate.y)):
        return (result + f", position dx {candidate.x-reference.x:+.6g} px, "
                f"dy {candidate.y-reference.y:+.6g} px (not scored)")
    return result


def optimise_user_splices(
    level: Level, source_frames: Sequence[InputFrame],
    stages: Sequence[UserSpliceStage], config: RandomSpliceConfig,
    *, best_callback: Callable[[tuple[InputFrame, ...]], None] | None = None,
    stage_best_callback: Callable[[str, tuple[InputFrame, ...]], None] | None = None,
    saved_stage_provenance: Mapping[str, Mapping[str, object]] | None = None,
    saved_stage_trials: Mapping[str, Mapping[str, object]] | None = None,
    stage_provenance_callback: Callable[[str, dict[str, object]], None] | None = None,
    stage_seed_callback: Callable[[str, str | None, str | None], None] | None = None,
    session_best_callback: Callable[[str, tuple[InputFrame, ...]], None] | None = None,
    stage_result_callback: Callable[[str, tuple[InputFrame, ...] | None], None] | None = None,
    initial_seeds: Sequence[Sequence[InputFrame]] = (),
    seed_from_saved_final: bool = True,
    use_current_run: bool = True,
    single_input_seed: bool = False,
    progress: Callable[[str], None] | None = None,
    show_backend_progress: bool = False,
    completion_policy: str = "complete",
    start_at: str | None = None, stop_at: str | None = None,
    start_first_round_only: bool = False,
    from_best: str | None = None,
    start_from_stage_bests: bool = False,
    reference_frames: Sequence[InputFrame] | None = None,
    merge_stage_bests: bool = False,
    final_merge_requires_gain: bool = False,
    skip_startup_merge: bool = False,
    merge_workers: int | None = None,
    merge_only: bool = False,
    merge_verbose: bool = False,
    merge_repair_only: bool = False,
    merge_repair_at_end: bool = False,
    merge_repair_pairs: int = 48,
    merge_repair_window: int = 48,
    merge_repair_targets: int = 2,
    merge_repair_seams: int = 3,
    merge_repair_sweep_iterations: int = 2000,
    merge_repair_from: str | None = None,
    merge_repair_to: str | None = None,
    merge_repair_at_frame: int | None = None,
    merge_retime_gains: bool = False,
    saved_stage_candidates: Mapping[str, Sequence[Sequence[InputFrame]]] | None = None,
    saved_stage_frontiers: Mapping[str, Sequence[Sequence[InputFrame]]] | None = None,
    saved_final_frames: Sequence[InputFrame] | None = None,
    completion_route_references: Sequence[AutoEvaluation] = (),
    reporting_input_frames: Sequence[InputFrame] | None = None,
    reporting_stage_bodies: Mapping[str, Mapping[tuple[InputFrame, ...],
                                                 tuple[InputFrame, ...]]] | None = None,
    reporting_distance_input_frames: Sequence[InputFrame] | None = None,
    reporting_distance_full_run_frames: Sequence[InputFrame] | None = None,
    registered_comparison_frames: Sequence[InputFrame] | None = None,
    frontier_callback: Callable[[str, tuple[tuple[InputFrame, ...], ...]], None] | None = None,
    summary_only: bool = False,
    resume_state: Mapping[str, object] | None = None,
    save_resume_state: Callable[[dict[str, object] | None], None] | None = None,
    backend_checkpoint_path: Callable[[str, str], str] | None = None,
    resume_outer_round: int = 0,
    save_outer_round: Callable[[int | None], None] | None = None,
    between_rounds: Callable[[int, tuple[InputFrame, ...] | None],
                             Sequence[InputFrame] | None] | None = None,
) -> UserSpliceResult:
    """Optimise named goals in order, retaining diverse feasible continuations.

    Use identical endpoint evaluation and Local/Hybrid search as random splicing.
    Only independently verified full-run results reach best_callback. Optional
    stage_best_callback receives each stage's independently feasible intermediate replay
    (which need not finish the level), only after a genuine improvement.
    An existing completed final result is never replaced by an incomplete route.
    """
    if not stages:
        raise ValueError("user splice requires at least one named goal")
    vvfast = config.splice_speed == "vvfast" and not (summary_only or merge_only)
    if vvfast:
        if from_best is not None or reference_frames is not None or initial_seeds:
            raise ValueError("vvfast uses only the supplied input replay")
        # A speed preset for the whole traversal, not just for its backends.
        # Archives remain score/publication references, never search seeds.
        config = replace(config, rounds=1, stagnation_rounds=0,
                         splice_round_speeds=(), splice_rounds=1,
                         splice_stagnation_rounds=0,
                         splice_auto_stagnation_rounds=0,
                         splice_local_stagnation_rounds=0)
        use_current_run = True
        seed_from_saved_final = start_from_stage_bests = False
        merge_stage_bests = merge_repair_at_end = merge_retime_gains = False
        between_rounds = None
        # Always begin a fresh input-only pass. A normal multi-seed campaign
        # checkpoint cannot establish the chain of carried vvfast inputs.
        resume_state = save_resume_state = save_outer_round = None
        resume_outer_round = 0
        if progress:
            progress("[auto:vvfast] one forward pass; one cycle per splice; "
                     "input-only; automatic merge and Global Auto disabled")
    if type(skip_startup_merge) is not bool:
        raise ValueError("skip_startup_merge must be a boolean")
    if merge_workers is not None and (type(merge_workers) is not int or merge_workers < 1):
        raise ValueError("merge_workers must be a positive integer")
    merge_worker_count = config.workers if merge_workers is None else merge_workers
    if type(use_current_run) is not bool:
        raise ValueError("use_current_run must be a boolean")
    if type(single_input_seed) is not bool:
        raise ValueError("single_input_seed must be a boolean")
    if type(start_first_round_only) is not bool:
        raise ValueError("start_first_round_only must be a boolean")
    if start_first_round_only and (start_at is None or from_best is not None or single_input_seed):
        raise ValueError("start_first_round_only requires start_at without from_best or single-input hybrid")
    if single_input_seed and (len(stages) != 1 or from_best is not None or
                              initial_seeds or not use_current_run):
        raise ValueError("single-input hybrid requires one stage and the current "
                         "input replay, without other seed sources")
    if completion_policy not in ("checkpoint", "complete"):
        raise ValueError("invalid user splice completion policy")
    if merge_only and skip_startup_merge:
        raise ValueError("skip_startup_merge cannot be combined with merge-only")
    if merge_only and (not merge_stage_bests or summary_only or from_best is not None):
        raise ValueError("merge-only requires merge_stage_bests, without summary-only or from-best")
    if merge_repair_only and not merge_only:
        raise ValueError("merge-repair-only requires merge-only")
    if merge_repair_at_end and not merge_stage_bests:
        raise ValueError("merge-repair-at-end requires merge-bests")
    if merge_repair_from is not None and (not isinstance(merge_repair_from, str) or
                                          not merge_repair_from.strip()):
        raise ValueError("merge_repair_from must be a nonempty stage name or 'current'")
    if merge_repair_to is not None and (not isinstance(merge_repair_to, str) or
                                        not merge_repair_to.strip()):
        raise ValueError("merge_repair_to must be a nonempty stage name or 'completed'")
    if type(merge_retime_gains) is not bool:
        raise ValueError("merge_retime_gains must be a boolean")
    if merge_retime_gains and not merge_stage_bests:
        raise ValueError("merge_retime_gains requires saved-stage merging")
    if merge_repair_at_frame is not None and (
            type(merge_repair_at_frame) is not int or merge_repair_at_frame < 2):
        raise ValueError("merge_repair_at_frame must be an integer >= 2")
    for name, value, minimum in (("merge_repair_pairs", merge_repair_pairs, 1),
                                 ("merge_repair_window", merge_repair_window, 2),
                                 ("merge_repair_targets", merge_repair_targets, 1),
                                 ("merge_repair_seams", merge_repair_seams, 1),
                                 ("merge_repair_sweep_iterations", merge_repair_sweep_iterations, 1)):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    # Named goals are independent helpers, not route requirements.
    def stage_index(requested: str | None, default: int, label: str) -> int:
        if requested is None:
            return default
        matches = [i for i, stage in enumerate(stages)
                   if stage.name == requested or
                   (stage.name.rsplit(".", 1)[0] == requested and
                    stage.name.endswith((".txt", ".toml")))]
        if len(matches) != 1:
            raise ValueError(f"{label} splice {requested!r} is not a unique name "
                             f"in splice-files: {[s.name for s in stages]}")
        return matches[0]
    from_best_index = (stage_index(from_best, -1, "saved best")
                       if from_best is not None else None)
    if from_best_index == len(stages) - 1 and start_at is None:
        raise ValueError(f"saved best splice {from_best!r} has no later stage to propagate; "
                         "use --splice-start to explicitly search a stage")
    # By default, propagate an existing splice best to the *following* stage.
    # An explicit --splice-start may instead retry the source stage itself.
    first_stage = stage_index(start_at, from_best_index + 1 if from_best_index is not None else 0, "start")
    last_stage = stage_index(stop_at, len(stages) - 1, "stop")
    if first_stage > last_stage:
        raise ValueError("splice start must not be after splice stop")
    source = tuple(editable_frames(source_frames))
    # --ls-splice uses saved final frames as its working replay; preserve the
    # CLI input replay independently so the reporting baseline stays correct.
    reporting_input = (tuple(editable_frames(reporting_input_frames))
                       if reporting_input_frames is not None else source)
    registered_comparison = (tuple(editable_frames(registered_comparison_frames))
                             if registered_comparison_frames is not None else None)
    reference = (tuple(editable_frames(reference_frames))
                 if reference_frames is not None else None)
    if reference is not None:
        reference_eval = evaluate_replay_with_sentinel(level, reference)
        if not reference_eval.valid or reference_eval.finish_tick != len(reference):
            raise ValueError("splice reference must be a verified completed replay")
    # Check canonical completion *before* materialising any neutral search
    # inputs. Otherwise a completed source looks incomplete merely because
    # the last named target-frame is later than its real finish tick.
    source_eval = evaluate_replay_with_sentinel(level, source)
    source_complete = bool(source_eval.valid and
                           (source_eval.finish_tick == len(source) or
                            (vvfast and source_eval.finish_tick is not None)))
    if vvfast and source_complete:
        # A supplied movie may contain controls after its physical finish.
        # Keep them for section editing, but require a canonical finished
        # prefix for the ordinary full-run route-control safeguard.
        try:
            verify_trimmed_replay(level, source[:source_eval.finish_tick])
        except ValueError:
            source_complete = False
    current = _materialise_splice_tail(source, max(s.goal.target_frame for s in stages))
    # A completed saved final output must never be displaced by an incomplete
    # checkpoint, even when the new input is incomplete and policy=checkpoint.
    # A stale/incomplete saved file is a reusable hint at most, not a veto
    # on a new campaign. Canonical completion is independently verified below.
    # The merge-only command never publishes a stage checkpoint as the final
    # replay, even when the source uses completion-policy=checkpoint.
    require_complete = (completion_policy == "complete" or source_complete or merge_only)
    if completion_policy == "complete" and not source_complete:
        raise ValueError("user splice requires a canonically completed source for completion-policy=complete")
    for stage in stages:
        if not (0 <= stage.start <= stage.end <= stage.goal.target_frame < len(current)):
            raise ValueError(f"invalid range/target-frame for splice {stage.name!r}")
    rng = random.Random(config.seed)
    # Cache the two possible physics worlds. Stage search uses the world
    # selected by that named splice; published checkpoint scoring uses the
    # full-run world regardless of stage-local enemy settings.
    worlds = {level.simulate_enemies: level}
    for stage in stages:
        enabled = level.simulate_enemies if stage.simulate_enemies is None else stage.simulate_enemies
        if enabled not in worlds:
            if level.source_level_string is None:
                raise ValueError("per-stage simulate-enemies requires original level source")
            worlds[enabled] = parse_level_string(
                level.source_level_string, simulate_enemies=enabled)
    stage_levels = tuple(worlds[level.simulate_enemies if s.simulate_enemies is None
                                else s.simulate_enemies] for s in stages)
    # Stage backends may turn enemies off to search their editable window, but
    # the saved movie is a *whole replay*, starting at input frame zero.  An
    # enemy in an earlier window can kill it before a later enemy-free stage.
    # Never rank, archive, save, or merge a checkpoint in a different physics
    # world from the one used to verify the final run.  In particular, do not
    # treat an enemy-free endpoint score as a full-run gain.
    #
    # Backend proposals still use stage_levels below; only the coordinator's
    # acceptance/scoring endpoints must use the authoritative full-run level.
    original_endpoints = tuple(
        _SpliceScoringEndpoint(EndpointEvaluator(level, stage.goal),
                               stage.goal.target_frame)
        for stage in stages)
    reporting_workspace = _materialise_splice_tail(
        reporting_input, max(s.goal.target_frame for s in stages))
    # A named goal is checked independently (earlier helper goals are not
    # binding), but every saved checkpoint must reach *its own* goal in the
    # final-run physics world.  Only the proposal search may use stage-local
    # enemy settings; this gate also protects archives and merge seeds.
    def stage_feasible(frames, index: int) -> bool:
        return original_endpoints[index].evaluate(frames).feasible

    # Reporting must not add simulation work to headless searches.
    input_stage_evals = (tuple(
        endpoint.evaluate(reporting_workspace)
        if stage_feasible(reporting_workspace, i) else None
        for i, endpoint in enumerate(original_endpoints)
    ) if progress is not None else (None,) * len(stages))

    registered_workspace = (
        _materialise_splice_tail(registered_comparison,
                                 max(s.goal.target_frame for s in stages))
        if registered_comparison is not None else None)
    registered_stage_evals = (tuple(
        endpoint.evaluate(registered_workspace)
        if stage_feasible(registered_workspace, i) else None
        for i, endpoint in enumerate(original_endpoints)
    ) if registered_workspace is not None else (None,) * len(stages))

    def preserves_completion_controls(checked):
        # Phase inputs can be partial checkpoint movies. In an interleaved
        # route campaign also keep the original completed route contract,
        # rather than dropping it when a later phase starts incomplete.
        return ((not source_complete or _control_preserved(source_eval, checked))
                and (not completion_route_references or any(
                    _control_preserved(reference, checked)
                    for reference in completion_route_references)))

    def final_rank(frames):
        # The named goals are search hints, NOT finish requirements. Once a
        # completed replay is required, rank it by actual completion time and
        # exit proximity, independently of every named endpoint objective.
        # Checkpoint-policy campaigns without a completed baseline still use
        # the final named goal to rank their provisional (incomplete) outputs.
        if not require_complete and not stage_feasible(frames, len(stages) - 1):
            return None
        evaluated = evaluate_replay_with_sentinel(level, frames)
        # A stage searched without enemies may reach its endpoint but die in
        # the physical world when replayed. Never publish a fatal death as
        # a final best, even in checkpoint completion policy. A valid exit
        # on the very same tick is a completion, not a failed replay.
        if level.simulate_enemies and evaluated.fatal_death_tick is not None:
            return None
        if require_complete:
            if not evaluated.valid or evaluated.finish_tick is None:
                return None
            # The native simulator may report a faster completion than the
            # input sentinel. Re-encode and independently reverify the trimmed
            # replay before publishing a shorter completed route.
            length = evaluated.finish_tick
            try:
                completed = verify_trimmed_replay(level, frames[:length])
            except ValueError:
                return None
            if not preserves_completion_controls(completed):
                return None
            return (_completed_rank(completed, length),), tuple(frames[:length])
        return (original_endpoints[-1].evaluate(frames).objective_key,), tuple(frames)

    def reported_completion_frame(frames, rank) -> str:
        """Describe actual physics completion, never the checkpoint body length.

        Complete-policy ranks already carry a canonically verified finish tick.
        A checkpoint-policy rank is an endpoint score, not a finish tick: its
        saved replay can extend past the exit or never finish at all. Re-emulate
        only published gains when reporting is enabled, not rejected candidates.
        """
        if require_complete:
            return str(int(rank[0][0]))
        physical = evaluate_replay_with_sentinel(level, frames)
        if physical.valid and physical.finish_tick is not None:
            return str(physical.finish_tick)
        return "not reached" if physical.finish_tick is None else "not verified"

    @lru_cache(maxsize=32)
    def canonical_stage_input(
        frames: tuple[InputFrame, ...], index: int,
    ) -> tuple[InputFrame, ...]:
        """Clean only inputs at/before this stage's *reached* goal tick.

        Saved stage movies and frontiers carry a continuation for subsequent
        splices. Physics-equivalent Shift presses AFTER the goal are still the
        user's inputs, not disposable search noise. This applies to the
        in-memory seeds as well as the output writer.
        """
        if not any(frame.jump for frame in frames):
            return frames
        scored = original_endpoints[index].evaluate(frames)
        if not scored.feasible:
            return frames
        from nv14_replay import (clean_ineffective_air_jumps,
                                 identical_replay_physics)
        canonical = clean_ineffective_air_jumps(
            level, frames, editable_ranges=((0, scored.frame),),
            terminal_goal_frame=scored.frame,
        )
        if canonical != frames and all(
            world is level or identical_replay_physics(world, frames, canonical)
            for world in stage_levels
        ):
            return canonical
        return frames

    def stage_export(frames: tuple[InputFrame, ...], index: int) -> tuple[InputFrame, ...]:
        """Keep trial replays playable and trim only verified early finishes.

        The search workspace may extend past a completed replay's sentinel.
        Its neutral tail is not part of the movie and should not appear in
        the companion plain-text replay checkpoint either.
        """
        # A stage checkpoint is also the next search's seed. The exact-trace
        # gate prevents output-only cleanup from being reintroduced later.
        frames = canonical_stage_input(frames, index)
        if single_input_seed or vvfast:
            # Standalone Hybrid and vvfast are section editors, not full-run exporters.
            # A checkpoint must retain the original replay after its goal,
            # even if the player happened to finish the level early.
            return tuple(frames)
        checked = evaluate_replay_with_sentinel(level, frames)
        if checked.valid and checked.finish_tick is not None:
            trimmed = tuple(frames[:checked.finish_tick])
            try:
                verify_trimmed_replay(level, trimmed)
            except ValueError:
                pass
            else:
                return trimmed
        return frames

    baseline = final_rank(current)
    best_rank = baseline[0] if baseline is not None else None
    best_output = baseline[1] if baseline is not None else source
    saved_rank = None
    saved_final = None
    if saved_final_frames is not None:
        saved_final = tuple(editable_frames(saved_final_frames))
        # Never let an older input replay overwrite a faster verified final
        # result. Independently verify the archived movie in real physics.
        physical = evaluate_replay_with_sentinel(level, saved_final)
        saved_complete = physical.valid and physical.finish_tick is not None
        if saved_complete:
            if not require_complete:
                # The source may be an incomplete but very strong checkpoint.
                # Do not compare its stage score against completed replays.
                require_complete = True
                rescored = final_rank(current)
                best_rank = rescored[0] if rescored is not None else None
                best_output = rescored[1] if rescored is not None else source
            require_complete = True  # do not replace a completed movie with a partial one
            # Trim recorder padding, but apply the very same route-control
            # safeguard to historical records as to newly discovered winners.
            saved_final = saved_final[:physical.finish_tick]
            saved_rank = final_rank(saved_final)
            if saved_rank is not None:
                if best_rank is None or not record_improves(best_rank, saved_rank[0]):
                    best_rank, best_output = saved_rank
                if progress:
                    progress("[auto:user-splice:resume] verified compatible saved final "
                             "replay; retained as the score baseline")
            else:
                if progress:
                    progress("[auto:user-splice:resume] saved completed replay fails "
                             "canonical completion or source route-control verification; "
                             "excluded from active record and seeds")
                saved_final = None
        else:
            if progress:
                progress("[auto:user-splice:resume] saved final is not a verified "
                         "completion; treating it as an obsolete search artifact, "
                         "not a barrier to a new run")
            saved_final = None
    # Standalone Hybrid's 'end' checkpoint is another durable record, not
    # merely a score from this invocation. The main WIP can have been replaced
    # by a standalone search, or an earlier LTM reload can have lost its tail.
    # Only independently completed end checkpoints can protect full-run rank.
    recovered_end = False
    if single_input_seed and stages[0].name == "end" and not summary_only:
        for archived in (saved_stage_candidates or {}).get("end", ()):
            body = tuple(editable_frames(archived))
            physical = evaluate_replay_with_sentinel(level, body)
            if not physical.valid or physical.finish_tick is None:
                continue
            body = body[:physical.finish_tick]
            try:
                checked = verify_trimmed_replay(level, body)
            except ValueError:
                continue
            if not preserves_completion_controls(checked):
                if progress:
                    progress("[auto:user-splice:resume] saved 'end' completion fails "
                             "source route-control verification; excluded from recovery")
                continue
            rank = (_completed_rank(checked, len(body)),)
            if not record_improves(rank, saved_rank[0] if saved_rank is not None else None):
                continue
            saved_rank, saved_final = (rank, body), body
            recovered_end = True
        if recovered_end:
            if not require_complete:
                require_complete = True
                baseline = final_rank(current)
                best_rank = baseline[0] if baseline is not None else None
                best_output = baseline[1] if baseline is not None else source
            if best_rank is None or not record_improves(best_rank, saved_rank[0]):
                best_rank, best_output = saved_rank
                # Repair the full-run output so a later stage-only gain cannot
                # erase the last durable copy of this historical completion.
                if best_callback:
                    best_callback(best_output)
                if progress:
                    progress(f"[auto:user-splice:resume] restored verified saved 'end' "
                             f"completion ({len(best_output)} frames) as the full-run "
                             "record; not a new improvement")
    improvements = attempts = evaluations = stagnant = 0
    # A manually edited completed input is authoritative when it is faster
    # than the older output on disk. Previously it became the in-memory best
    # without being persisted, leaving the saved final file stale on reruns.
    # Summary-only is read-only. Merge-only may publish a verified, faster
    # manually edited input, but never creates search checkpoints or sidecars.
    if (not summary_only and source_complete and
            (saved_final_frames is not None or recovered_end) and baseline is not None and
            (saved_rank is None or record_improves(baseline[0], saved_rank[0]))):
        if best_callback:
            best_callback(baseline[1])
        improvements += 1
        if progress:
            previous = (f"{len(saved_final)} -> {len(baseline[1])} frames"
                        if saved_rank is not None else
                        f"replacing unverified saved output with {len(baseline[1])}-frame completion")
            progress("[auto:user-splice] improved verified final replay "
                     f"(current input); {previous}; saved manually edited replay")

    def accept_merged_completion(prefix, seam, label):
        """Publish a reference suffix only after final replay verification."""
        nonlocal best_output, best_rank, improvements, current
        if reference is None:
            return
        for joined in verified_suffix_grafts(
                level, prefix, reference, seam_frame=seam,
                lookback=config.lookback):
            padded = _materialise_splice_tail(joined, len(current)-1)
            scored = final_rank(padded)
            if scored is None or not record_improves(scored[0], best_rank):
                continue
            best_rank, best_output = scored
            current = padded
            improvements += 1
            if best_callback:
                best_callback(best_output)
            if not merge_only:
                promote_completed_checkpoints(best_output, origin="verified merge")
            if progress:
                completion = reported_completion_frame(best_output, best_rank)
                detail = (f"complete at frame {completion}" if require_complete else
                          f"checkpoint-ranked save; game completion frame: {completion}")
                progress(f"[auto:user-splice:merge] {label}: verified reference "
                         f"suffix propagated; {detail}; saved")

    stage_best: list[tuple | None] = []
    stage_best_evaluation: list[EndpointEvaluation | None] = []
    for i, endpoint in enumerate(original_endpoints):
        # The baseline is a real stage reference, not a reported improvement.
        feasible = stage_feasible(current, i)
        evaluation = endpoint.evaluate(current) if feasible else None
        stage_best.append(evaluation.objective_key if evaluation is not None else None)
        stage_best_evaluation.append(evaluation)
    # Standalone Hybrid reports the best found in *this invocation* separately
    # from historical saved checkpoints. A useful improvement over inputs can
    # be weaker than the existing absolute best and must still be visible.
    session_stage_evaluations = list(stage_best_evaluation)
    # The completed-output LTM can have a better score for this named goal
    # than the stage LTM. Use both records for *color only*: publication of a
    # stage checkpoint still follows its own, independently verified ranking.
    completed_stage_evaluations: list[EndpointEvaluation | None] = [None] * len(stages)
    if single_input_seed and saved_rank is not None and saved_final is not None:
        saved_workspace = _materialise_splice_tail(saved_final, len(current) - 1)
        for stage_i, endpoint in enumerate(original_endpoints):
            candidate = endpoint.evaluate(saved_workspace)
            if candidate.feasible:
                completed_stage_evaluations[stage_i] = candidate
    restored_stage_frames: list[tuple[InputFrame, ...] | None] = [None] * len(stages)
    stage_checkpoints: list[tuple[InputFrame, ...] | None] = [None] * len(stages)
    stage_checkpoint_evals: list[EndpointEvaluation | None] = [None] * len(stages)
    # The scoring workspace can contain synthetic neutral inputs. Retain the
    # original recorded body separately for the read-only distance report.
    stage_report_bodies: dict[int, tuple[InputFrame, ...]] = {}
    stage_checkpoint_origin = ["saved" for _ in stages]
    # Explicit, persistent seed provenance. Each ancestor is tied to the
    # *version* of the source checkpoint that was searched, not simply its
    # splice name. Never erase ancestry if a descendant subsequently loses a
    # goal: descent and preservation of the gain are separate properties.
    stage_checkpoint_lineage: list[dict[str, str]] = [{} for _ in stages]
    stage_checkpoint_sources: list[str] = ["saved (untracked)" for _ in stages]
    seed_ancestry: dict[tuple[InputFrame, ...], dict[str, str]] = {}
    stage_seed_trials: list[dict[str, str]] = [{} for _ in stages]
    stage_trials_observed = [False for _ in stages]
    for i, stage in enumerate(stages):
        saved_trials = (saved_stage_trials or {}).get(stage.name, {})
        if isinstance(saved_trials, Mapping):
            stage_trials_observed[i] = bool(saved_trials.get("observed", False))
            sources = saved_trials.get("sources", {})
            if isinstance(sources, Mapping):
                stage_seed_trials[i] = {
                    str(key): value for key, value in sources.items()
                    if isinstance(key, str) and isinstance(value, str)}

    def seed_lineage(branch: tuple[InputFrame, ...], index: int
                     ) -> dict[str, str]:
        """Preserve known ancestry even if a later search changes those inputs."""
        normalized = tuple(editable_frames(branch))
        cached = seed_ancestry.get(normalized)
        if cached is not None:
            return dict(cached)
        for previous in range(index - 1, -1, -1):
            checkpoint = stage_checkpoints[previous]
            score = stage_checkpoint_evals[previous]
            if checkpoint is None or score is None:
                continue
            padded = _materialise_splice_tail(checkpoint, len(branch) - 1)
            if tuple(editable_frames(padded)) != normalized:
                continue
            ancestry = dict(stage_checkpoint_lineage[previous])
            ancestry[stages[previous].name] = _checkpoint_prefix_id(checkpoint, score.frame)
            return ancestry
        return {}

    def publish_stage_provenance(index: int) -> None:
        if stage_provenance_callback is not None:
            stage_provenance_callback(stages[index].name, {
                "source": stage_checkpoint_sources[index],
                "ancestors": dict(stage_checkpoint_lineage[index]),
            })

    def note_stage_seed(index: int, ancestry: Mapping[str, str]) -> None:
        if stage_seed_callback is None:
            return
        if not stage_trials_observed[index]:
            stage_trials_observed[index] = True
            stage_seed_callback(stages[index].name, None, None)
        for name, prefix_id in ancestry.items():
            if stage_seed_trials[index].get(name) == prefix_id:
                continue
            stage_seed_trials[index][name] = prefix_id
            stage_seed_callback(stages[index].name, name, prefix_id)

    # A completed archived movie must not bypass the route safeguard by
    # re-entering through a stage file/frontier instead of saved_final_frames.
    # Incomplete helper checkpoints are still independent search hints.
    archive_route_cache = {}

    def archived_route_eligible(frames):
        if summary_only or (not source_complete and not completion_route_references):
            return True
        body = tuple(editable_frames(frames))
        if body not in archive_route_cache:
            checked = evaluate_replay_with_sentinel(level, body)
            eligible = (not checked.valid or checked.finish_tick is None or
                        preserves_completion_controls(checked))
            archive_route_cache[body] = eligible
        return archive_route_cache[body]

    for i, stage in enumerate(stages):
        for archived in (saved_stage_candidates or {}).get(stage.name, ()):
            if not archived_route_eligible(archived):
                if progress:
                    progress(f"[auto:user-splice:resume] {stage.name!r}: ignored "
                             "completed checkpoint failing source route controls")
                continue
            # Saved movies may have been trimmed to an earlier finish.  Apply
            # the same implicit-neutral-tail convention as the active replay.
            replay = _materialise_splice_tail(archived, len(current) - 1)
            if not stage_feasible(replay, i):
                if progress:
                    progress(f"[auto:user-splice:resume] {stage.name!r}: "
                             "ignored checkpoint failing its own goal")
                continue
            score = original_endpoints[i].evaluate(replay)
            # Keep the best validated on-disk candidate independently of the
            # current source, which can already be better than the file.
            if (stage_checkpoint_evals[i] is None or
                    score.objective_key < stage_checkpoint_evals[i].objective_key):
                stage_checkpoints[i] = replay
                stage_checkpoint_evals[i] = score
                if (summary_only and stage.name == "end" and
                        stage.goal.secondary_objective != "min-exit-distance"):
                    body = tuple(archived)
                    stage_report_bodies[i] = (reporting_stage_bodies or {}).get(
                        stage.name, {}).get(body, body)
                if archived is (saved_stage_candidates or {}).get(stage.name, (None,))[0]:
                    record = (saved_stage_provenance or {}).get(stage.name, {})
                    parents = record.get("ancestors", {}) if isinstance(record, Mapping) else {}
                    stage_checkpoint_lineage[i] = {
                        str(name): value for name, value in parents.items()
                        if isinstance(name, str) and isinstance(value, str)
                    } if isinstance(parents, Mapping) else {}
                    stage_checkpoint_sources[i] = str(record.get("source", "saved (untracked)"))
                else:
                    stage_checkpoint_lineage[i] = {}
                    stage_checkpoint_sources[i] = "saved alternative (untracked)"
            if stage_best[i] is None or score.objective_key < stage_best[i]:
                stage_best[i] = score.objective_key
                stage_best_evaluation[i] = score
                restored_stage_frames[i] = replay

    def stage_record_keys():
        return tuple(score.objective_key if score is not None else None
                     for score in stage_checkpoint_evals)

    def has_propagation_gain(previous_keys, previous_improvements=0):
        # The independently validated named archive, rather than the current
        # input/session score or a rewritten frontier, is the reference.
        return (any(candidate is not None and record_improves(candidate, previous)
                    for candidate, previous in zip(stage_record_keys(), previous_keys))
                or (require_complete and improvements > previous_improvements))

    archived_stage_keys = stage_record_keys()

    def section_duration(index: int, frames: tuple[InputFrame, ...]) -> int | None:
        """Measure an actual within-replay checkpoint interval when meaningful.

        Spatial-only helper endpoints refer to fixed frames, so their fixed
        difference is NOT evidence of a faster physical section. At least
        one endpoint must measure an actual earliest arrival/interaction, and
        BOTH checkpoints must be independently feasible in this same replay.
        """
        if index < 1:
            return None
        previous, stage = stages[index-1], stages[index]
        if not (previous.goal.is_earliest or stage.goal.is_earliest):
            return None
        workspace = _materialise_splice_tail(frames,
                                             max(previous.goal.target_frame, stage.goal.target_frame))
        prior = original_endpoints[index-1].evaluate(workspace)
        current_score = original_endpoints[index].evaluate(workspace)
        if not prior.feasible or not current_score.feasible or prior.frame > current_score.frame:
            return None
        return current_score.frame - prior.frame

    def select_archive(index: int, pool: Mapping[tuple[InputFrame, ...], tuple]
                       ) -> list[tuple[InputFrame, ...]]:
        durations = [(duration, pool[frames], frames)
                     for frames in pool
                     if (duration := section_duration(index, frames)) is not None]
        fastest = min(durations, key=lambda row: (row[0], row[1]))[2] if durations else None
        return _diverse_saved_archive(pool, original_endpoints[index],
                                      config.save_frontier,
                                      preserve=(() if fastest is None else (fastest,)))

    # Restore top stage populations separately from the single best LTM/TXT.
    # The old one-best checkpoints are also valid fallbacks for archives that
    # predate this feature. Re-check all entries under each stage's physics.
    archived_frontiers: list[list[tuple[InputFrame, ...]]] = []
    for i, stage in enumerate(stages):
        pool: dict[tuple[InputFrame, ...], tuple] = {}
        for raw in (*((saved_stage_frontiers or {}).get(stage.name, ())),
                    *((saved_stage_candidates or {}).get(stage.name, ()))):
            if not archived_route_eligible(raw):
                continue
            replay = _materialise_splice_tail(raw, len(current) - 1)
            if stage_feasible(replay, i):
                pool[replay] = original_endpoints[i].evaluate(replay).objective_key
        ranked = sorted(pool, key=pool.__getitem__)
        archived_frontiers.append(select_archive(i, pool))
        if progress and ranked and not summary_only:
            progress(f"[auto:user-splice:resume] {stage.name!r}: "
                     f"restored {len(archived_frontiers[-1])} validated archive candidate(s); "
                     f"up to {config.frontier} actively searched per source")

    def fastest_archived_section(
        index: int,
    ) -> tuple[int, tuple[InputFrame, ...], int, int] | None:
        """Find the fastest *measured* archive, not a pre-validated graft.

        The archived replay establishes the physical section boundaries.
        Select it before the ordinary seeds, but do not transplant it until
        those seeds have finished: the destination must be the stage's newest
        best result, not a stale n-1/n-2 frontier.
        """
        if index == 0:
            return None
        needed_tick = max(stages[index - 1].goal.target_frame,
                          stages[index].goal.target_frame)
        timed = []
        for archived in archived_frontiers[index]:
            duration = section_duration(index, archived)
            if duration is None:
                continue
            workspace = _materialise_splice_tail(archived, needed_tick)
            timed.append((duration,
                          original_endpoints[index].evaluate(workspace).objective_key,
                          workspace))
        if not timed:
            return None
        duration, _rank, archive = min(timed, key=lambda row: (row[0], row[1]))
        return (duration, archive,
                original_endpoints[index - 1].evaluate(archive).frame,
                original_endpoints[index].evaluate(archive).frame)

    def transplant_fastest_archived_section(
        index: int, base: tuple[InputFrame, ...],
        archived_section: tuple[int, tuple[InputFrame, ...], int, int],
    ) -> tuple[tuple[InputFrame, ...], str] | None:
        """Try the donor inputs on a current route; feasibility is NOT needed.

        Only the preceding goal must be reached by the base, to locate the
        actual start of the section. A base that has not reached the current
        goal yet can use its target deadline as the end of the replaceable
        interval. The result is a search seed, never a published checkpoint.
        """
        duration, archive, archived_from, archived_to = archived_section
        needed_tick = max(stages[index - 1].goal.target_frame,
                          stages[index].goal.target_frame)
        base = _materialise_splice_tail(base, needed_tick)
        prior = original_endpoints[index - 1].evaluate(base)
        if not prior.feasible:
            return None
        destination = original_endpoints[index].evaluate(base)
        base_end = (destination.frame if destination.feasible and
                    destination.frame > prior.frame else
                    stages[index].goal.target_frame)
        if base_end <= prior.frame:
            return None
        candidate = _replace_section_inputs(
            base, archive, prior.frame, base_end, archived_from, archived_to)
        candidate = _materialise_splice_tail(candidate, stages[index].goal.target_frame)
        if candidate == base:
            return None
        return candidate, (f"fastest archived section ({duration} frames); "
                           f"transplanted inputs "
                           f"{archived_from + 1}:{archived_to + 1} -> "
                           f"{prior.frame + 1}:{prior.frame + duration + 1}; "
                           "unverified graft, searching for a feasible result")

    def publish_frontier(i: int, candidates: Sequence[tuple[InputFrame, ...]]) -> None:
        if frontier_callback is None or summary_only:
            return
        pool: dict[tuple[InputFrame, ...], tuple] = {}
        for candidate in (*archived_frontiers[i], *candidates):
            if stage_feasible(candidate, i):
                pool[candidate] = original_endpoints[i].evaluate(candidate).objective_key
        selected = select_archive(i, pool)
        # Keep the in-memory frontier canonical too: the next stage can reuse
        # it without generating another population of ineffective Shift holds.
        selected = list(dict.fromkeys(canonical_stage_input(x, i) for x in selected))
        if selected != archived_frontiers[i]:
            frontier_callback(stages[i].name, tuple(selected))
            archived_frontiers[i] = selected

    def promote_completed_checkpoints(
        replay: tuple[InputFrame, ...], *, from_index: int = 0,
        origin: str = "verified completion",
    ) -> int:
        """Persist real downstream gains from a verified completed replay.

        The completed-run best and named-stage bests have independent rankings.
        Previously a new completion at an earlier stage updated only the final
        output. The following stage then compared against its stale in-memory
        stage score, potentially saving a *slower* checkpoint over a faster
        completed run. Promote only goals actually reached no later than the
        completion tick, and never overwrite a stronger named checkpoint.
        """
        checked = evaluate_replay_with_sentinel(level, replay)
        if not checked.valid or checked.finish_tick != len(replay):
            return 0
        workspace = _materialise_splice_tail(
            replay, max(stage.goal.target_frame for stage in stages))
        # The replay has an independently verified finish tick, so the
        # stage file can contain its original, already-trimmed movie.
        exported = tuple(replay)
        promoted = 0
        for i in range(from_index, len(stages)):
            candidate = original_endpoints[i].evaluate(workspace)
            # A fixed-frame goal evaluated in the frozen post-finish state is
            # not a checkpoint the player genuinely visited. First-arrival
            # goals reached on the completion tick remain eligible.
            if not candidate.feasible or candidate.frame > checked.finish_tick:
                continue
            previous = stage_checkpoint_evals[i]
            if previous is not None and not record_improves(candidate.objective_key, previous.objective_key):
                continue
            stage_checkpoints[i] = exported
            stage_checkpoint_evals[i] = candidate
            stage_checkpoint_origin[i] = origin
            stage_checkpoint_lineage[i] = {}
            stage_checkpoint_sources[i] = origin
            if record_improves(candidate.objective_key, stage_best[i]):
                stage_best[i] = candidate.objective_key
                stage_best_evaluation[i] = candidate
            promoted += 1
            if stage_best_callback is not None:
                stage_best_callback(stages[i].name, exported)
            publish_stage_provenance(i)
            publish_frontier(i, [workspace])
            if progress:
                progress(f"[auto:user-splice:propagated] verified completed "
                         f"replay -> {stages[i].name!r}: saved downstream "
                         f"stage best; "
                         f"{_stage_improvement_text(stages[i].goal, previous, candidate, level=level)}")
        return promoted

    # An in-flight backend phase is separate from the saved stage bests.
    # It can resume the last *completed backend round*, even if previous
    # stage passes were interrupted. Reject ambiguous incompatible snapshots.
    active_phase = None
    if resume_state is not None and not (summary_only or merge_only):
        try:
            wanted = {
                "version": 1,
                "level_sha256": hashlib.sha256(level.source_level_string.encode()).hexdigest(),
                "source_sha256": hashlib.sha256(encode_complex_replay(source).encode()).hexdigest(),
                "stages": [stage.name for stage in stages],
                "stage_settings": [repr(stage) for stage in stages],
                "config": repr(config),
                "from_best": from_best,
                "start_from_stage_bests": start_from_stage_bests,
                "use_current_run": use_current_run,
                "single_input_seed": single_input_seed,
                **({"seed_from_saved_final": False} if not seed_from_saved_final else {}),
                "reference_sha256": hashlib.sha256(encode_complex_replay(reference).encode()).hexdigest() if reference is not None else None,
                "merge_stage_bests": merge_stage_bests,
                "start_at": start_at, "stop_at": stop_at,
                **({"start_first_round_only": True} if start_first_round_only else {}),
            }
            if any(resume_state.get(k) != value for k, value in wanted.items()):
                if progress:
                    progress("[auto:user-splice:resume] incompatible in-flight search "
                             "checkpoint skipped (configuration or source changed)")
            else:
                active_phase = resume_state
                if progress:
                    progress(f"[auto:user-splice:resume] restoring outer round "
                             f"{int(active_phase['round_no']) + 1}, splice "
                             f"{active_phase['stage']!r}, backend "
                             f"{active_phase['phase']['backend']} from last completed round")
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            active_phase = None
            if progress:
                progress(f"[auto:user-splice:resume] invalid in-flight checkpoint "
                         f"skipped: {exc}")

    # Summary-only mode reports on disk checkpoints without changing them.
    # There must be no baseline checkpoint writes or Auto/Local searches.
    # Choose only a previously saved, validated best for explicit propagation.
    # Do this before writing initial source checkpoints, so --splice-from-best
    # never silently falls back to an unsaved current-run baseline.
    def reported_savings(i: int, candidate: EndpointEvaluation,
                         frames: tuple[InputFrame, ...] | None = None) -> str:
        """Separate local *section* time from cumulative checkpoint progress.

        A fixed-frame spatial helper can improve its x/y without saving time.
        Nor can improvements in different axes be summed as pixel savings.
        """
        best_workspace = _materialise_splice_tail(best_output, len(current) - 1)
        best_eval = (original_endpoints[i].evaluate(best_workspace)
                     if best_rank is not None and stage_feasible(best_workspace, i)
                     else None)
        baseline = input_stage_evals[i]
        replay = frames if frames is not None else stage_checkpoints[i]
        if i == 0 and baseline is not None and stages[i].goal.is_earliest:
            individual = f"{baseline.frame - candidate.frame:+d} frames from start"
        elif replay is not None and i > 0:
            before = section_duration(i, reporting_input)
            after = section_duration(i, replay)
            if before is not None and after is not None:
                individual = (f"{before - after:+d} section frames "
                              f"({before} -> {after}; {stages[i-1].name} to {stages[i].name})")
            else:
                individual = ("section timing unavailable; "
                              "objective gain is shown vs input below")
        else:
            individual = ("objective gain is shown vs input below; "
                          "section timing unavailable")
        if baseline is None:
            cumulative = "unavailable (input did not meet this helper)"
        elif stages[i].goal.is_earliest:
            cumulative = f"{baseline.frame - candidate.frame:+d} frames at this checkpoint vs input"
        else:
            cumulative = ("not measurable as saved time (fixed-frame spatial goal); "
                          "see pixel comparison below")
        return ('; individual splice gain: ' + individual +
                '; cumulative gain through this splice: ' + cumulative +
                '; ' + _stage_savings_text(stages[i].goal, candidate,
                                            baseline, 'input run') +
                '; ' + _stage_savings_text(stages[i].goal, candidate,
                                            best_eval, 'best run') +
                ('; ' + _stage_savings_text(stages[i].goal, candidate,
                                             registered_stage_evals[i], 'registered run')
                 if registered_comparison is not None else ''))

    # Preserve the exact CLI input as the first ordinary search seed for every
    # named stage.  A previously saved completed best is a score baseline and
    # useful alternative, but must not silently displace a manually edited run.
    input_seed = _materialise_splice_tail(source, len(current) - 1)
    vvfast_seed = input_seed
    propagation_seed = current
    if (not single_input_seed and seed_from_saved_final and from_best_index is None and
            saved_final_frames is not None and best_output != source):
        # Use the previously verified best completed replay for normal search,
        # not only as a score threshold. Explicit --splice-from-best still wins.
        propagation_seed = _materialise_splice_tail(best_output, len(current) - 1)
    if from_best_index is not None:
        propagation_seed = stage_checkpoints[from_best_index]
        if propagation_seed is None:
            raise ValueError(f"no valid saved checkpoint for splice {from_best!r}; "
                             "a saved stage LTM/TXT must exist and satisfy "
                             "that splice's own goal")
        if progress:
            evaluation = stage_checkpoint_evals[from_best_index]
            progress(f"[auto:user-splice:from-best] {from_best!r}: "
                     f"starting at stage {stages[first_stage].name!r} from saved "
                     f"checkpoint; {_stage_improvement_text(stages[from_best_index].goal, None, evaluation, level=level)}")
    # Create the initial stage checkpoints as well as subsequent new bests.
    # Compare against validated on-disk checkpoints first: an existing better
    # movie must never be overwritten by a weaker starting replay.
    if not (summary_only or merge_only):
        for i, stage in enumerate(stages):
            baseline_evaluation = original_endpoints[i].evaluate(current) if stage_feasible(current, i) else None
            archived_evaluation = stage_checkpoint_evals[i]
            if (baseline_evaluation is not None and
                    (archived_evaluation is None or
                     record_improves(baseline_evaluation.objective_key, archived_evaluation.objective_key))):
                exported = stage_export(current, i)
                stage_checkpoints[i] = exported
                stage_checkpoint_evals[i] = baseline_evaluation
                stage_checkpoint_origin[i] = "baseline"
                stage_checkpoint_lineage[i] = {}
                stage_checkpoint_sources[i] = "baseline"
                if stage_best_callback is not None:
                    stage_best_callback(stage.name, exported)
                publish_stage_provenance(i)
                if progress:
                    progress(f"[auto:user-splice:initial] {stage.name!r}: "
                             "saved starting stage result; "
                             f"{_stage_improvement_text(stage.goal, None, baseline_evaluation, level=level)}"
                             f"{reported_savings(i, baseline_evaluation)}")
    if progress and not (summary_only or merge_only):
        for i, replay in enumerate(restored_stage_frames):
            if replay is not None:
                progress(f"[auto:user-splice:resume] {stages[i].name!r}: "
                         "restored a strictly better historical checkpoint; "
                         f"{_stage_improvement_text(stages[i].goal, None, stage_best_evaluation[i], level=level)}"
                         f"{reported_savings(i, stage_best_evaluation[i])}")
    # A previously saved completed best is also an authoritative source for
    # downstream stage checkpoints. Do this before the next search starts,
    # including after a restart from a slower input replay.
    # An isolated route phase still compares completions against the shared
    # historical record. But promoting that record here would add it to this
    # phase's stage checkpoints/frontier (and hence its search seeds), even
    # when seed_from_saved_final=False. In particular, a faster primary
    # replay would then masquerade as the alternate rejoin winner. Only
    # completions actually discovered from the phase's seeds may be promoted
    # during an isolated search.
    if (seed_from_saved_final and not (summary_only or merge_only) and
            require_complete and best_rank is not None):
        promote_completed_checkpoints(best_output)

    if progress and not (summary_only or merge_only):
        for i, stage in enumerate(stages):
            progress(f"[auto:user-splice:physics] {stage.name!r}: "
                     f"search simulate-enemies={str(stage_levels[i].simulate_enemies).lower()} "
                     f"(Auto/Local); checkpoint and merge verification "
                     f"simulate-enemies={str(level.simulate_enemies).lower()} "
                     "(full-run physics)")
        if len(current) > len(source):
            progress(f"[auto:user-splice] appended {len(current) - len(source)} "
                     f"neutral search frame(s) through frame {len(current) - 1}; "
                     "completed outputs remain trimmed")
        text = (f"completion at frame {source_eval.finish_tick}" if source_complete
                else "incomplete source")
        progress(f"[auto:user-splice:baseline] {text}; {len(stages)} named goals; "
                 f"{'full completion' if require_complete else 'endpoint checkpoint'} required")
        if config.search_backend == "both":
            allocation = (f"endpoint Auto {config.iterations // 2} -> "
                          f"Local {(config.iterations + 1) // 2} (seeded from Auto best)")
        elif config.search_backend in ("hybrid", "hybrid-restart", "hybrid-local-control"):
            # Show the effective preset ceiling, not the raw hybrid-cycles
            # value (vfast forces one full cycle even when the TOML says 8).
            effective = splice_config_for_round(config, 0)
            first = ("Auto" if config.search_backend in ("hybrid", "hybrid-restart")
                     else "Local (restart control)")
            auto_iterations = (config.hybrid_auto_iterations
                               if config.hybrid_auto_iterations is not None
                               else config.iterations)
            stop = (f"stop after {effective.hybrid_stagnation_cycles} stagnant cycle(s)"
                    if effective.hybrid_stagnation_cycles else "no stagnation early stop")
            allocation = (f"{first} 1 round ({auto_iterations} proposals/worker) -> "
                          f"Local {effective.hybrid_local_rounds} rounds "
                          f"({config.iterations} proposals/worker/round), "
                          f"{effective.hybrid_cycles} maximum cycle(s) per seed ({stop})")
        else:
            allocation = f"{config.search_backend} {config.iterations}"
        if config.search_backend in ("hybrid", "hybrid-restart", "hybrid-local-control"):
            progress(f"[auto:user-splice:budget] {allocation}; {config.workers} worker(s); "
                     f"{config.rounds or 'unlimited'} outer multi-splice round(s); "
                     + ("persistent cross-backend replay population; "
                        if config.search_backend == "hybrid" else
                        "restart-only population between calls; ")
                     + "stage checkpoint and final replay verification unchanged")
        elif config.splice_auto_stagnation_rounds or config.splice_local_stagnation_rounds:
            parts = []
            if config.search_backend in ("both", "endpoint-auto"):
                parts.append(f"Auto: {config.splice_auto_stagnation_rounds} stagnant backend rounds")
            if config.search_backend in ("both", "local"):
                parts.append(f"Local: {config.splice_local_stagnation_rounds} stagnant backend rounds")
            progress(f"[auto:user-splice:budget] {allocation} proposals per worker "
                     f"per continuous backend round; {'; '.join(parts)}; "
                     "each backend retains its population until stagnant; "
                     "repeat Auto -> Local phases if either improves; "
                     f"{config.workers} worker(s); "
                     f"{config.rounds or 'unlimited'} outer multi-splice round(s)")
            if config.splice_rounds != 1:
                progress(f"[auto:user-splice] ignoring [multi-splicer] rounds="
                         f"{config.splice_rounds} in independent backend stagnation mode; "
                         "remove the setting from your TOML")
        elif config.splice_stagnation_rounds:
            progress(f"[auto:user-splice:budget] {allocation} proposals per worker "
                     f"per backend turn; {config.splice_rounds} internal round(s) "
                     "per turn; adaptive stage search stops after "
                     f"{config.splice_stagnation_rounds} consecutive non-improving "
                     f"cycle(s) per seed; {config.workers} worker(s); "
                     f"{config.rounds or 'unlimited'} outer multi-splice round(s)")
        else:
            progress(f"[auto:user-splice:budget] {allocation} proposals per worker "
                     f"per internal round, for every stage seed; "
                     f"{config.splice_rounds} internal round(s) per seed; "
                     f"{config.workers} worker(s); "
                     f"{config.rounds or 'unlimited'} outer multi-splice round(s)")

    if progress and (first_stage or last_stage != len(stages) - 1):
        progress(f"[auto:user-splice] selected stages "
                 f"{first_stage+1}-{last_stage+1}/{len(stages)} "
                 f"({stages[first_stage].name!r} through {stages[last_stage].name!r}); "
                 "earlier named goals are non-binding helpers; "
                 "partial-run outputs remain stage checkpoints")

    # Summary reports use the same authoritative, enemy-enabled endpoint
    # evaluations as checkpoint acceptance. Cache stage/replay comparisons:
    # listing must not add another quadratic number of duplicate simulations.
    propagation_scores: dict[tuple[int, int, tuple[InputFrame, ...]], EndpointEvaluation | None] = {}
    propagation_traces: dict[tuple[InputFrame, ...], object] = {}

    def goal_on_checkpoint(goal_index: int, replay_index: int
                           ) -> EndpointEvaluation | None:
        candidate = stage_checkpoints[replay_index]
        key = (goal_index, replay_index, candidate or ())
        if key not in propagation_scores:
            if candidate is None:
                propagation_scores[key] = None
            else:
                padded = _materialise_splice_tail(
                    candidate, stages[goal_index].goal.target_frame)
                value = original_endpoints[goal_index].evaluate(padded)
                # A physically dead prefix must not be reported as a gain.
                if candidate not in propagation_traces:
                    # The same route may be scored against earlier and later
                    # goals. Trace it through the *latest* target once, or an
                    # early cached trace could hide a later enemy death.
                    propagation_traces[candidate] = evaluate_replay_with_sentinel(
                        level, _materialise_splice_tail(
                            candidate, max(s.goal.target_frame for s in stages)))
                trace = propagation_traces[candidate]
                propagation_scores[key] = (
                    value if value.feasible and
                    (trace.fatal_death_tick is None or trace.fatal_death_tick > value.frame) and
                    (trace.finish_tick is None or trace.finish_tick >= value.frame)
                    else None)
        return propagation_scores[key]

    def _short_source(source: str) -> str:
        if source.startswith("fastest archived section"):
            return "archived transplant"
        return source.split('; ', 1)[0][:70]

    def propagation_summary(index: int, saved: tuple[InputFrame, ...],
                            arrived: EndpointEvaluation) -> tuple[str, bool]:
        """Where the *gain* survives; ancestry remains even when it does not.

        Goal rank is authoritative (not an exact input comparison). A modified
        descendant retaining the earlier score is explicitly distinguished
        from an unrelated replay with the same score. For an incomplete or
        lost goal, keep the known origin and report the loss independently.
        """
        anchor = _replay_control_prefix(saved, arrived.frame)
        best_exact = (best_rank is not None and
                      _replay_control_prefix(best_output, arrived.frame) == anchor)
        start = input_stage_evals[index]
        anchor_gain = _spliced_gain_against_input(start, arrived)
        last = stages[index].name
        furthest = stages[index].name
        break_at = None
        break_detail = None
        retained = 0
        modified_retained = []
        for later in range(index + 1, len(stages)):
            checkpoint = stage_checkpoints[later]
            if checkpoint is None:
                if break_at is None:
                    break_at, break_detail = stages[later].name, "no checkpoint"
                continue
            score = goal_on_checkpoint(index, later)
            ancestry = stage_checkpoint_lineage[later]
            source_id = _checkpoint_prefix_id(saved, arrived.frame)
            descended = ancestry.get(stages[index].name) == source_id
            prefix_match = _replay_control_prefix(checkpoint, arrived.frame) == anchor
            # Compare the source checkpoint's actual objective, not just a
            # same-length replay's pixel position. A descendant can be edited
            # without changing its origin or losing its saved frame advantage.
            preserves = _checkpoint_gain_survives(start, arrived, score)
            if preserves:
                retained += 1
                if descended and not prefix_match:
                    modified_retained.append(stages[later].name)
                furthest = stages[later].name
                if break_at is None:
                    last = stages[later].name
                continue
            if break_at is None:
                break_at = stages[later].name
                if score is None:
                    reason = "goal missed"
                else:
                    reason = _spliced_gain_against_input(start, score)
                    if score.frame == arrived.frame:
                        reason += " (weaker score)"
                if descended:
                    reason += ", origin retained; gain lost"
                elif stage_seed_trials[later].get(stages[index].name) == source_id:
                    reason += ", tried; not adopted"
                elif stage_trials_observed[later]:
                    reason += ", not adopted"
                else:
                    reason += ", source unrecorded"
                break_detail = reason
        result = f"; propagation: {anchor_gain} through {last!r}"
        if retained:
            result += f" ({retained}/{sum(c is not None for c in stage_checkpoints[index+1:])} later retained)"
        if furthest != last:
            result += f"; also retained at {furthest!r} (nonconsecutive)"
        if modified_retained:
            result += f"; retained (modified) at {', '.join(repr(x) for x in modified_retained)}"
        if break_at is not None:
            source = stage_checkpoint_sources[next(
                i for i, stage in enumerate(stages) if stage.name == break_at)]
            if source not in ("saved", "saved (untracked)", "saved alternative (untracked)"):
                # Display what actually won the later stage, which can differ
                # from a prior seed that was tried without being adopted.
                break_detail += f", winner from {_short_source(source)}"
            result += f"; stops {break_at!r} ({break_detail})"
        if stage_checkpoint_sources[index] not in ("saved", "saved (untracked)"):
            result += f"; source {_short_source(stage_checkpoint_sources[index])}"
        return result, best_exact

    def report_checkpoint_summary(label: str) -> None:
        """Show verified full-run propagation, not misleading stage-only ranks.

        'In best' means the saved replay's input prefix through this stage is
        literally present in the completed run. 'Covered' means the completed
        run meets or exceeds its objective, possibly using a different route.
        Neither claims that a temporary stage checkpoint completes the level.
        """
        if progress is None:
            return
        progress(f"[auto:user-splice:summary] {label}: checkpoint propagation "
                 f"({sum(r is not None for r in stage_checkpoints)}/{len(stages)} saved)")
        # A scored exit goal already has the authoritative pre-finish gap.
        # Only non-distance end goals need the independent raw-input
        # diagnostic, which keeps the demo archive's enemy-enabled simulation.
        # Neither path changes scoring or adds work during active search.
        distance_suffix = {}
        raw_end_indices = [
            i for i, stage in enumerate(stages)
            if stage.name == "end" and stage.goal.secondary_objective != "min-exit-distance"
        ]
        if summary_only and raw_end_indices:
            distance_level = worlds.get(True)
            if distance_level is None and level.source_level_string is not None:
                try:
                    distance_level = parse_level_string(level.source_level_string,
                                                        simulate_enemies=True)
                except (ValueError, RuntimeError):
                    # A display-only metric must not prevent listing otherwise
                    # valid checkpoints in an enemy-disabled physics world.
                    distance_level = None
            distances: dict[tuple[InputFrame, ...], str] = {}

            def distance_text(frames: Sequence[InputFrame]) -> str:
                body = tuple(frames)
                if body not in distances:
                    try:
                        gap = (_replay_distance_to_door(distance_level, body)
                               if distance_level is not None else None)
                    except (ValueError, RuntimeError, ArithmeticError):
                        gap = None
                    distances[body] = "unavailable" if gap is None else f"{gap} px"
                return distances[body]

            input_body = (reporting_distance_input_frames
                          if reporting_distance_input_frames is not None else
                          reporting_input_frames if reporting_input_frames is not None
                          else source_frames)
            full_body = (reporting_distance_full_run_frames
                         if reporting_distance_full_run_frames is not None else source_frames)
            # Keep all full-run comparisons on the end splice's own line.
            # Intermediate checkpoints need neither a distance nor a replay.
            full_run = (f"input run: {distance_text(input_body)}, "
                        f"full run: {distance_text(full_body)}")
            if registered_comparison_frames is not None:
                full_run += f", registered run: {distance_text(registered_comparison_frames)}"
            for i in raw_end_indices:
                body = stage_report_bodies.get(i)
                gap = distance_text(body) if body is not None else "unavailable"
                distance_suffix[i] = (f"; distance to door (pre-finish or last input): {gap} "
                                      f"(enemies on; {full_run})")
        for i, stage in enumerate(stages):
            archived = stage_checkpoints[i]
            candidate = stage_checkpoint_evals[i]
            scored_distance = (summary_only and stage.name == "end" and
                               stage.goal.secondary_objective == "min-exit-distance")
            row_distance = distance_suffix.get(i, "")
            best_stage = None
            if (archived is not None and candidate is not None) or scored_distance:
                best_workspace = _materialise_splice_tail(best_output, len(current) - 1)
                if best_rank is not None and stage_feasible(best_workspace, i):
                    best_stage = original_endpoints[i].evaluate(best_workspace)
            if scored_distance:
                # The summary and its comparison values must refer to the
                # same reached goal, target door and full-run physics world.
                comparisons = (f"input run: {_scored_exit_gap_text(input_stage_evals[i])}, "
                               f"full run: {_scored_exit_gap_text(best_stage)}")
                if registered_comparison_frames is not None:
                    comparisons += f", registered run: {_scored_exit_gap_text(registered_stage_evals[i])}"
                enemies = "on" if level.simulate_enemies else "off"
                row_distance = (f"; distance to door (pre-finish): {_scored_exit_gap_text(candidate)} "
                                f"(enemies {enemies}; {comparisons})")
            if archived is None or candidate is None:
                progress(f"[auto:user-splice:summary:empty] {stage.name!r}: "
                         f"no saved stage gain{row_distance}")
                continue
            detail = _stage_summary_text(stage.goal, candidate, level=level)
            inheritance, exact_in_best = propagation_summary(i, archived, candidate)
            elapsed = section_duration(i, archived)
            if elapsed is not None:
                detail += f"; from {stages[i-1].name}: {elapsed} section frames"
                timed = [span for item in archived_frontiers[i]
                         if (span := section_duration(i, item)) is not None]
                if timed:
                    detail += f"; fastest archived section {min(timed)} frames"
            if best_stage is None or candidate.objective_key < best_stage.objective_key:
                against = ("best run has no feasible checkpoint" if best_stage is None
                           else "full run: " + _stage_summary_text(stage.goal, best_stage, level=level))
                summary_tag = ("summary:dead-end" if stage.dead_end else "summary:pending")
                status = ("dead-end (reporting only; " + stage_checkpoint_origin[i] + ")"
                          if stage.dead_end else "pending (" + stage_checkpoint_origin[i] + ")")
                progress(f"[auto:user-splice:{summary_tag}] {stage.name!r}: "
                         f"{status}{inheritance}; "
                         f"splice: {detail}; {against}"
                         f"{reported_savings(i, candidate, archived)}"
                         f"{row_distance}")
            else:
                # Compare through the reached goal, not the configurable edit
                # boundary: later splice searches legitimately change inputs
                # after this goal without breaking earlier prefix inheritance.
                state = ("in best (same input prefix)" if exact_in_best else
                         "covered by best (different route)")
                progress(f"[auto:user-splice:summary:propagated] {stage.name!r}: "
                         f"{state} ({stage_checkpoint_origin[i]}){inheritance}; "
                         f"splice: {detail}; full run: "
                         f"{_stage_summary_text(stage.goal, best_stage, level=level)}"
                         f"{reported_savings(i, candidate, archived)}"
                         f"{row_distance}")

    report_checkpoint_summary("saved checkpoints" if summary_only else
                              "before merges" if merge_only else "startup")
    if summary_only:
        return UserSpliceResult(best_output, 0, 0, 0)

    # Elites are retained across rounds as well as across stage boundaries.
    # Their rank is the objective of the stage that produced them; earlier
    # helper objectives do not veto a different route at a later stage.
    elites: list[list[tuple[InputFrame, ...]]] = [list(pool[:config.frontier]) for pool in archived_frontiers]
    def run_saved_merge_pass(phase: str, *, repair: bool = False) -> None:
        # Unlike the normal Auto/Local searches, direct merge has no backend
        # worker scheduler.  Use the configured CPU count for independent
        # pair verification, then commit candidates in original pair order.
        if merge_worker_count <= 1:
            return run_saved_merge_pass_impl(phase, repair=repair)
        context = multiprocessing.get_context("spawn")
        pool = ProcessPoolExecutor(max_workers=min(merge_worker_count, 8),
                                   mp_context=context,
                                   initializer=_init_merge_worker,
                                   initargs=(level,))
        with _LocalExecutorScope(pool) as executor:
            return run_saved_merge_pass_impl(phase, repair=repair,
                                             executor=executor)

    def run_saved_merge_pass_impl(phase: str, *, repair: bool = False,
                                  executor: ProcessPoolExecutor | None = None) -> None:
        """Try saved-stage joins *and* current-input-to-saved-route joins.

        A manual edit need not satisfy any named helper goal. The unchanged
        positional input is a real prefix candidate, even when it later dies;
        the verified completed output is a suffix candidate. All emitted
        movies must still pass the canonical replay/control verification gate.
        No Auto/Local mutation search runs here.
        """
        nonlocal best_rank, best_output, current, improvements
        pairs = attempted = joined = upgraded = completed = input_attempted = section_attempted = 0
        report = ("[auto:user-splice:repair-only]" if merge_repair_only else
                  "[auto:user-splice:merge-only]" if merge_only else
                  f"[auto:user-splice:merge:{phase}]")
        phase_names = ["propagation", "direct graft"]
        if merge_retime_gains:
            phase_names.append("gain retime")
        if repair:
            phase_names.append("bridge repair")
        last_progress = (None, -1, 0.0)

        def phase_progress(name, done, total, unit, *, fraction=0.0,
                           detail="", force=False):
            """Measured completed work within each phase; overall is phase-weighted."""
            nonlocal last_progress
            if progress is None:
                return
            phase_index = phase_names.index(name)
            ratio = min(1.0, (done + fraction) / total) if total else 1.0
            percent = 100.0 * ratio
            overall = 100.0 * (phase_index + ratio) / len(phase_names)
            now = time.monotonic()
            bucket = int(percent // 10)
            previous_name, previous_bucket, previous_time = last_progress
            if not (force or name != previous_name or bucket > previous_bucket
                    or now - previous_time >= 20.0):
                return
            last_progress = (name, bucket, now)
            progress(f"{report} merge progress: phase {phase_index + 1}/{len(phase_names)} "
                     f"{name}: {done}/{total} {unit} completed ({percent:.1f}%); "
                     f"overall phase-weighted {overall:.1f}% (not time)"
                     + (f"; {detail}" if detail else ""))

        if progress:
            progress(f"{report} grafting saved stage routes and current input; "
                     f"all earlier stages eligible (normal search lookback "
                     f"remains {config.stage_lookback}); seam lookback "
                     f"{config.lookback} frame(s); "
                     "direct-graft subpass only; bridge mutation search follows when enabled")
            progress(f"{report} direct-graft verification: "
                     f"{min(merge_worker_count, 8) if executor is not None else 1} "
                     "CPU worker(s); pair results accepted in original order")

        # The CLI input is not automatically included in saved stage checkpoints
        # (especially in merge-only mode), so offer it separately as a prefix.
        # Cap the seam at the final live input tick: edits that die before a
        # later helper must still be considered at the last reachable seam.
        input_prefix = _materialise_splice_tail(source, len(current) - 1)
        last_live = (source_eval.dead_tick - 1 if source_eval.dead_tick is not None
                     else source_eval.finish_tick - 2 if source_eval.finish_tick is not None
                     else len(source) - 2)
        last_live = max(1, min(len(input_prefix) - 2, last_live))
        if progress and merge_only:
            if saved_final is None:
                comparison = "no saved completed-output replay was loaded"
            else:
                mismatch = next((tick for tick, (a, b) in enumerate(zip(source, saved_final))
                                 if a != b), None)
                if mismatch is None and len(source) != len(saved_final):
                    mismatch = min(len(source), len(saved_final))
                comparison = (f"differs from saved output starting at frame {mismatch}"
                              if mismatch is not None else "identical to saved output")
            progress(f"{report} current input: {len(source)} frames; "
                     f"{comparison}; last live candidate seam frame {last_live}")
        seen_requests: set[tuple[tuple[InputFrame, ...], tuple[InputFrame, ...],
                                 int, int | None]] = set()

        def merge_routes(index: int) -> list[tuple[str, tuple[InputFrame, ...]]]:
            """Keep a separate locally fast section when the stage best is slower.

            The endpoint winner and fastest *within-section* replay can differ:
            a later arrival at the previous helper can still yield a shorter
            subsequent interval. Frontier sidecars retain this independent
            candidate, but the fast merge used to ignore them completely.
            Include one archived alternative even when duration is unmeasurable
            (e.g. fixed-frame spatial goals), without claiming it is faster.
            """
            stage = stages[index]
            routes: list[tuple[str, tuple[InputFrame, ...]]] = []
            best = stage_checkpoints[index]
            if best is not None:
                routes.append((stage.name, best))
            others = [frames for frames in archived_frontiers[index]
                      if frames != best]
            timed = [(duration, original_endpoints[index].evaluate(frames).objective_key,
                      frames) for frames in others
                     if (duration := section_duration(index, frames)) is not None]
            if timed:
                # Different replays can have identical section durations and
                # endpoint scores. Compare only those sortable values: Python
                # cannot order InputFrame tuples when both scores tie. min()
                # is stable, preserving archive order as the tie-breaker.
                duration, _score, frames = min(timed, key=lambda row: (row[0], row[1]))
                routes.append((f"{stage.name} archived section ({duration} frames)", frames))
            elif others:
                routes.append((f"{stage.name} archived alternative", others[0]))
            return routes

        def first_input_difference(suffix: tuple[InputFrame, ...]) -> int | None:
            """Do not graft before the first manual edit and drop that edit."""
            first = next((i for i, (a, b) in enumerate(zip(source, suffix))
                          if a != b), None)
            if first is None and len(source) > len(suffix):
                return len(suffix)
            # A truncated but otherwise identical input has no changed input
            # frame to preserve. It is valid to graft the old tail onto it.
            return first

        def offer_candidate(candidate: tuple[InputFrame, ...],
                            later: int | None, label: str) -> tuple[bool, bool]:
            """Rank stage checkpoints and completions independently."""
            nonlocal best_rank, best_output, current, improvements, upgraded, completed
            padded = _materialise_splice_tail(candidate, len(current) - 1)
            stage_ok = later is not None and stage_feasible(padded, later)
            if stage_ok:
                score = original_endpoints[later].evaluate(padded)
                # Stage search may use simulate-enemies=false. The canonical
                # full-physics trace must be alive or successfully completed
                # at this checkpoint; death *after* the goal is allowed for
                # stage-only saves.
                physical = evaluate_replay_with_sentinel(level, padded)
                if (physical.fatal_death_tick is not None and physical.fatal_death_tick <= score.frame or
                        physical.finish_tick is not None and physical.finish_tick < score.frame):
                    stage_ok = False
            if stage_ok:
                pool = {frames: original_endpoints[later].evaluate(frames).objective_key
                        for frames in archived_frontiers[later]}
                pool[padded] = score.objective_key
                selected = select_archive(later, pool)
                changed_archive = selected != archived_frontiers[later]
                archived_frontiers[later] = selected
                if (stage_checkpoint_evals[later] is None or
                        record_improves(score.objective_key, stage_checkpoint_evals[later].objective_key)):
                    stage_checkpoints[later] = padded
                    stage_checkpoint_evals[later] = score
                    stage_checkpoint_origin[later] = "verified merge"
                    ancestry = seed_lineage(padded, later)
                    for source_index in range(later):
                        source_stage = stages[source_index]
                        if not (label.startswith(source_stage.name + " ->") or
                                label.startswith(source_stage.name + " archived ") or
                                label.startswith(source_stage.name + " already reaches")):
                            continue
                        source_checkpoint = stage_checkpoints[source_index]
                        source_score = stage_checkpoint_evals[source_index]
                        if (source_checkpoint is not None and source_score is not None and
                                _replay_control_prefix(padded, source_score.frame) ==
                                _replay_control_prefix(source_checkpoint, source_score.frame)):
                            ancestry.update(stage_checkpoint_lineage[source_index])
                            ancestry[source_stage.name] = _checkpoint_prefix_id(
                                source_checkpoint, source_score.frame)
                        break
                    stage_checkpoint_lineage[later] = ancestry
                    stage_checkpoint_sources[later] = f"verified merge ({label})"
                    # The next stage's search compares against stage_best,
                    # not stage_checkpoint_evals. Keep both in sync or a
                    # worse search candidate can overwrite this merged best.
                    if (stage_best[later] is None or
                            record_improves(score.objective_key, stage_best[later])):
                        stage_best[later] = score.objective_key
                        stage_best_evaluation[later] = score
                    upgraded += 1
                    if stage_best_callback:
                        stage_best_callback(stages[later].name, stage_export(padded, later))
                    publish_stage_provenance(later)
                    if merge_only and progress:
                        annotation = " [dead-end]" if stages[later].dead_end else ""
                        progress(f"{report} {label}: new saved stage best; "
                                 f"{_stage_improvement_text(stages[later].goal, None, score, level=level)}"
                                 f"{reported_savings(later, score, padded)}{annotation}")
                if frontier_callback and (not merge_only or changed_archive):
                    frontier_callback(stages[later].name,
                                      tuple(archived_frontiers[later]))
            # A completed improvement is never rejected by helper goals.
            complete = final_rank(padded)
            completion_ok = complete is not None
            if complete is not None and record_improves(complete[0], best_rank):
                best_rank, best_output = complete
                current = padded
                improvements += 1
                completed += 1
                if best_callback:
                    best_callback(best_output)
                if not merge_only:
                    promote_completed_checkpoints(best_output, origin="verified merge")
                if progress:
                    completion = reported_completion_frame(best_output, best_rank)
                    detail = (f"completed replay at {completion} frames" if require_complete else
                              f"checkpoint replay; game completion frame: {completion}")
                    progress(f"[auto:user-splice:merge] {label}: improved verified "
                             f"{detail}; saved")
            return stage_ok, completion_ok

        def prepare_join(prefix: tuple[InputFrame, ...],
                         suffix: tuple[InputFrame, ...], seam: int,
                         later: int | None, label: str,
                         *, require_suffix_completion: bool = False):
            """Freeze one request before scheduling its expensive physics."""
            nonlocal pairs, attempted, input_attempted, section_attempted
            pairs += 1
            # Identity joins do not propagate the input or change the route.
            if prefix == suffix:
                if merge_only and progress and merge_verbose:
                    progress(f"{report} {label}: skipped (identical replays)")
                return None
            key = (prefix, suffix, seam, later)
            if key in seen_requests:
                return None
            seen_requests.add(key)
            attempted += 1
            manual_input = label.startswith("current input ->")
            if manual_input:
                input_attempted += 1
            if "archived section" in label or "archived alternative" in label:
                section_attempted += 1
            # When an edited input is grafted onto a historical suffix, the
            # seam must at least contain its first changed input frame.  A
            # seam *before* the edits merely reproduces the old run.
            changed_at = first_input_difference(suffix) if manual_input else None
            # A saved stage route can differ from the current input at frame 0
            # even when the *manual* edit was made hundreds of frames later.
            # Use the independently loaded completed output as another floor
            # for every current-input join, so an unrelated early stage route
            # cannot make us graft away the manual edit.
            if manual_input and saved_final is not None and saved_rank is not None:
                saved_difference = first_input_difference(saved_final)
                if saved_difference is not None:
                    changed_at = max(saved_difference, changed_at or 0)
            min_prefix_frame = 1 if changed_at is None else max(1, changed_at)
            centres = [seam]
            # A splice's configured deadline is often much later than its
            # *actual* first arrival. For a 442 checkpoint reached at 375,
            # scanning only 410..474 can miss a clean ceiling contact near
            # 375 or earlier. Try the arrival and a preceding neighbourhood
            # as additional seam centres, without changing normal lookback.
            if not manual_input:
                source_index = next((i for i, stage in enumerate(stages)
                                     if label.startswith(stage.name + " ->") or
                                     label.startswith(stage.name + " archived ")), None)
                if source_index is not None and stages[source_index].goal.is_earliest:
                    # A faster verified completion is saved at its true finish
                    # tick, even when a later named goal has a larger search
                    # deadline. Evaluating this trimmed source directly would
                    # raise "target frame ... outside a ...-frame replay" after
                    # promote_completed_checkpoints() updates that checkpoint.
                    # Pad only the *scoring view*, not the physical graft source.
                    arrival = original_endpoints[source_index].evaluate(
                        _materialise_splice_tail(
                            prefix, stages[source_index].goal.target_frame))
                    if arrival.feasible and arrival.frame < seam - config.lookback // 2:
                        centres.extend((arrival.frame,
                                        max(2, arrival.frame - config.lookback),
                                        max(2, arrival.frame - 2 * config.lookback)))
            return (prefix, suffix, later, label, require_suffix_completion,
                    min_prefix_frame, tuple(dict.fromkeys(centres)))

        def accept_join(plan, grafts: tuple[tuple[InputFrame, ...], ...]) -> None:
            """Apply worker results in the original deterministic pair order."""
            nonlocal joined
            _prefix, _suffix, later, label, _required, _min_frame, _centres = plan
            physically_verified = len(grafts)
            accepted = completed_join = stage_join = False
            for graft in grafts:
                stage_ok, completion_ok = offer_candidate(graft, later, label)
                if stage_ok or completion_ok:
                    accepted = True
                    completed_join = completed_join or completion_ok
                    stage_join = stage_join or stage_ok
            if accepted:
                joined += 1
                if merge_only and progress and merge_verbose:
                    result = ("completed join accepted despite missing destination helper"
                              if completed_join and later is not None and not stage_join else
                              "verified completed join" if completed_join else
                              "verified stage join")
                    annotation = (" [dead-end]" if stage_join and not completed_join and
                                  later is not None and stages[later].dead_end else "")
                    progress(f"{report} {label}: {result} accepted{annotation}")
            elif merge_only and progress and merge_verbose:
                reason = ("no physically compatible seam" if not physically_verified
                          else "no join satisfies its destination objective or completion")
                progress(f"{report} {label}: rejected ({reason})")

        direct_groups_done = 0
        direct_groups_total = 0

        def run_join_batch(jobs, group_label) -> None:
            """Parallelise only a frozen independent batch of pair requests.

            Each batch is confined to a single source/destination stage group.
            Stage-frontier changes from accepted grafts therefore become
            visible before the next group is planned, just as in serial mode.
            """
            nonlocal direct_groups_done
            plans = [plan for prefix, suffix, seam, later, label, required in jobs
                     if (plan := prepare_join(prefix, suffix, seam, later, label,
                                              require_suffix_completion=required)) is not None]
            verified = 0

            def report_batch():
                phase_progress("direct graft", direct_groups_done, direct_groups_total,
                               "stage groups", fraction=verified / len(plans) if plans else 0,
                               detail=f"{group_label}: {verified}/{len(plans)} pair verifications "
                                      f"committed; {len(plans)-verified} pending; "
                                      f"{joined} joined, {upgraded} stage and {completed} completed best(s) improved")

            report_batch()
            if executor is not None and len(plans) > 1:
                futures = [executor.submit(
                    _verified_merge_join_worker, prefix, suffix, centres,
                    config.lookback, required, min_frame)
                    for prefix, suffix, _later, _label, required, min_frame, centres in plans]
                for plan, future in zip(plans, futures):
                    while True:
                        try:
                            grafts = future.result(timeout=10.0)
                            break
                        except FutureTimeout:
                            report_batch()
                    accept_join(plan, grafts)
                    verified += 1
                    # The group itself is counted only after all its results
                    # have been accepted in deterministic pair order.
                    if verified < len(plans):
                        report_batch()
            else:
                for plan in plans:
                    prefix, suffix, _later, _label, required, min_frame, centres = plan
                    accept_join(plan, _verified_merge_join(
                        level, prefix, suffix, centres, config.lookback,
                        required, min_frame))
                    verified += 1
                    if verified < len(plans):
                        report_batch()
            direct_groups_done += 1
            phase_progress("direct graft", direct_groups_done, direct_groups_total,
                           "stage groups", detail=f"{group_label}: {verified}/{len(plans)} "
                           "pair verifications committed", force=direct_groups_done == direct_groups_total)

        # Promote later checkpoints already achieved by a saved stage replay,
        # WITHOUT requiring a completed run or a new suffix graft. A saved 442
        # movie may reach 553 and 630 earlier, then die just before the exit:
        # that death must not erase its earlier, independently verified gains.
        # The ordinary stage objective and real-physics live trace both have
        # to reach the destination; only canonical completions reach best_output.
        promoted_sources = promoted_checks = promoted_stages = 0
        promoted_seen: set[tuple[int, tuple[InputFrame, ...]]] = set()
        propagation_total = len(stages) - 1
        phase_progress("propagation", 0, propagation_total, "source stages", force=True)
        for earlier in range(propagation_total):
            # Freeze this source list: offering a later checkpoint can update
            # its frontier, but must not trigger a second pass on the same
            # physical replay under another source label.
            for source_name, prefix in merge_routes(earlier):
                if (earlier, prefix) in promoted_seen:
                    continue
                promoted_seen.add((earlier, prefix))
                promoted_sources += 1
                physical = evaluate_replay_with_sentinel(level, prefix)
                # Check liveness at each later goal using the canonical trace,
                # but NEVER crop the stored replay at a subsequent death.
                # Such cropping was neutral-padding the saved stage movie and
                # permanently erasing useful inputs after the checkpoint.
                # A dead-after-goal replay remains a valid stage seed; it is
                # never promoted to a verified completed run.
                padded = _materialise_splice_tail(prefix, len(current) - 1)
                for later in range(earlier + 1, len(stages)):
                    # A completed movie is handled by the normal completion
                    # rank; helper checkpoints past death are not promoted.
                    score = original_endpoints[later].evaluate(padded)
                    promoted_checks += 1
                    if not score.feasible:
                        continue
                    if ((physical.fatal_death_tick is not None and
                         physical.fatal_death_tick <= score.frame) or
                        (physical.finish_tick is not None and
                         physical.finish_tick < score.frame)):
                        continue
                    old_score = stage_checkpoint_evals[later]
                    if old_score is not None and not record_improves(score.objective_key, old_score.objective_key):
                        continue
                    before = old_score.objective_key if old_score is not None else None
                    offer_candidate(prefix, later,
                                    f"{source_name} already reaches {stages[later].name}")
                    after = stage_checkpoint_evals[later]
                    if after is not None and (before is None or record_improves(after.objective_key, before)):
                        promoted_stages += 1
                        if progress:
                            status = (f"; source dies later at frame {physical.fatal_death_tick}"
                                      if physical.fatal_death_tick is not None else "")
                            progress(f"{report} {source_name} -> {stages[later].name}: "
                                     "existing replay propagated to later checkpoint"
                                     f" (arrival frame {score.frame}){status}")
            phase_progress("propagation", earlier + 1, propagation_total,
                           "source stages", detail=f"through {stages[earlier].name}; "
                           f"{promoted_checks} later checkpoints checked",
                           force=earlier + 1 == propagation_total)
        if progress:
            progress(f"{report} existing replay propagation: "
                     f"{promoted_sources} saved source(s), "
                     f"{promoted_checks} later checkpoint(s) checked, "
                     f"{promoted_stages} stage best(s) improved; "
                     "a later death does not invalidate an earlier checkpoint")
            progress(f"{report} direct-graft pair search starting: "
                     "current input, saved completed suffix and all "
                     "earlier-to-later stage routes; pair progress reported periodically")

        # A manually edited positional replay is the first source, not a
        # fallback after all saved-splice pairings. First try to reconnect it
        # to the previous verified completion, independently of helper goals.
        have_saved_suffix = saved_final is not None and saved_rank is not None
        n = len(stages)
        # Groups are fixed by the stage order. Individual pair counts may
        # change as earlier grafts update later archives, so do not estimate
        # a global pair denominator from a stale snapshot.
        direct_groups_total = n + n * (n - 1) // 2 + (n + 1 if have_saved_suffix else 0)
        phase_progress("direct graft", 0, direct_groups_total, "stage groups", force=True)
        if have_saved_suffix:
            jobs = [(input_prefix, saved_final, min(last_live, stage.end), None,
                     f"current input -> saved completed run (seam {min(last_live, stage.end)})", True)
                    for stage in stages]
            jobs.append((input_prefix, saved_final, last_live, None,
                         f"current input -> saved completed run (last live seam {last_live})", True))
            run_join_batch(jobs, "current input -> saved completion")

        # Give the positional input a chance against BOTH the endpoint winner
        # and the independently archived section candidate at every stage.
        # All pairs are independent; an unmergeable stage cannot block others.
        for later, stage in enumerate(stages):
            jobs = []
            # Keep the suffix snapshot taken once per destination stage, even
            # if accepting an earlier graft later updates its best frontier.
            for suffix_name, suffix in merge_routes(later):
                tried_seams: set[int] = set()
                for earlier in range(later + 1):
                    seam = min(last_live, stages[earlier].end)
                    if seam in tried_seams:
                        continue
                    tried_seams.add(seam)
                    jobs.append((input_prefix, suffix, seam, later,
                                 f"current input -> {suffix_name} (seam {seam})", False))
                if last_live not in tried_seams:
                    jobs.append((input_prefix, suffix, last_live, later,
                                 f"current input -> {suffix_name} (last live seam {last_live})", False))
            run_join_batch(jobs, f"current input -> {stage.name}")

        # Saved stage checkpoints and one independent archived candidate per
        # stage are also viable prefixes. Try the saved completed suffix before
        # spending work on other intermediate goals; these are best-effort
        # joins and do not become mandatory constraints.
        if have_saved_suffix:
            for earlier, stage in enumerate(stages):
                run_join_batch([
                    (prefix, saved_final, stage.end, None,
                     f"{source_name} -> saved completed run (seam {stage.end})", True)
                    for source_name, prefix in merge_routes(earlier)],
                    f"{stage.name} -> saved completion")

        elif progress and merge_only:
            progress(f"{report} no verified saved completed replay for suffix grafting; "
                     "only saved stage suffixes were available")

        # Earlier-to-later stage propagation still runs. The archived candidate
        # is considered independently from each stage's absolute-frame winner,
        # in both prefix and suffix roles. A later-arriving fast section can
        # therefore survive, and a failed join at e.g. 564 does not prevent
        # another from connecting 522 directly to 614 or a completed suffix.
        for later in range(1, len(stages)):
            for earlier in range(later):
                prefixes = merge_routes(earlier)
                suffixes = merge_routes(later)
                if not prefixes or not suffixes:
                    pairs += 1
                    if merge_only and progress and merge_verbose:
                        missing = ("both checkpoints" if not prefixes and not suffixes else
                                   "source checkpoint" if not prefixes else "destination checkpoint")
                        progress(f"{report} {stages[earlier].name} -> {stages[later].name}: "
                                 f"skipped (missing {missing})")
                    direct_groups_done += 1
                    phase_progress("direct graft", direct_groups_done, direct_groups_total,
                                   "stage groups",
                                   detail=f"{stages[earlier].name} -> {stages[later].name}: skipped",
                                   force=direct_groups_done == direct_groups_total)
                    continue
                run_join_batch([
                    (prefix, suffix, stages[earlier].end, later,
                     f"{source_name} -> {suffix_name}", False)
                    for source_name, prefix in prefixes
                    for suffix_name, suffix in suffixes],
                    f"{stages[earlier].name} -> {stages[later].name}")

        if merge_retime_gains:
            run_gain_retime_pass(report, offer_candidate, phase_progress)
        if repair:
            run_bridge_repair_pass(report, offer_candidate, phase_progress)
        if progress:
            progress(f"{report} done: {pairs} pair(s) considered; "
                     f"{attempted} attempted; {joined} verified join(s); "
                     f"{upgraded} stage best(s) improved; "
                     f"{completed} completed best(s) improved; "
                     f"{pairs-attempted} skipped; {attempted-joined} rejected; "
                     f"{input_attempted} current-input graft attempt(s); "
                     f"{section_attempted} archived-alternative graft attempt(s)")

    def run_gain_retime_pass(report: str, offer, phase_progress) -> None:
        """Cheap deterministic sweep before stochastic repair, with no pair cap.

        Scan every eligible saved earliest-arrival stage gain, unless --from
        selects one. Use the old completed continuation and the *nearest*
        later saved stage to avoid the quadratic number of section pairs.
        --to can override that choice. Invalid/incomplete results are merely
        proposals: normal stage/complete ranking and verification still apply.
        """
        nonlocal evaluations
        completions: list[tuple[str, tuple[InputFrame, ...]]] = []
        for name, frames in (("saved completed", saved_final),
                             ("current best completed", best_output if best_rank else None)):
            if frames is None or any(frames == other for _, other in completions):
                continue
            checked = evaluate_replay_with_sentinel(level, frames)
            if checked.valid and checked.finish_tick == len(frames):
                completions.append((name, tuple(frames)))
        pairs = proposals = feasible = stage_gains = completed_gains = 0
        skipped = 0
        retime_started = time.monotonic()
        if progress:
            progress(f"{report} gain-aware suffix retime: scanning saved "
                     "earliest-arrival gains before bridge search")
        if progress and merge_repair_from == "current":
            progress(f"{report} gain-aware suffix retime: --from current has "
                     "no named earliest-arrival checkpoint to measure a gain; "
                     "select a saved splice name instead")
        # Read from independent checkpoint/archive records. A later improved
        # completion should not turn an earlier saved source into itself.
        eligible = [(index, stage) for index, stage in enumerate(stages)
                    if stage.goal.is_earliest and
                    (merge_repair_from is None or merge_repair_from == stage.name)]
        phase_progress("gain retime", 0, len(eligible), "source stages", force=True)
        for ordinal, (index, stage) in enumerate(eligible, 1):
            variants = []
            checkpoint = stage_checkpoints[index]
            if checkpoint is not None:
                variants.append((stage.name, checkpoint))
            # Include the fastest archived alternative if it has a distinct
            # physical trajectory and an actual positive frame lead.
            for archive in archived_frontiers[index]:
                if archive != checkpoint:
                    variants.append((stage.name + " archived", archive))
                    break
            suffixes: list[tuple[str, tuple[InputFrame, ...], int | None]] = []
            if merge_repair_to is None or merge_repair_to == "completed":
                suffixes.extend((name, frames, None) for name, frames in completions)
            if merge_repair_to != "completed":
                for later in range(index+1, len(stages)):
                    if merge_repair_to is not None and stages[later].name != merge_repair_to:
                        continue
                    later_saved = stage_checkpoints[later]
                    if later_saved is not None:
                        suffixes.append((stages[later].name, later_saved, later))
                        if merge_repair_to is None:
                            break  # only the next available continuation
            for source_label, prefix in variants:
                try:
                    arrival = original_endpoints[index].evaluate(
                        _materialise_splice_tail(prefix, stage.goal.target_frame))
                except (ValueError, IndexError):
                    continue
                if not arrival.feasible:
                    continue
                for destination, reference, later in suffixes:
                    try:
                        old = original_endpoints[index].evaluate(
                            _materialise_splice_tail(reference, stage.goal.target_frame))
                    except (ValueError, IndexError):
                        skipped += 1
                        continue
                    if not old.feasible or old.frame <= arrival.frame:
                        skipped += 1
                        continue
                    # A stored first-arrival result may have no live prefix at
                    # that tick. Never search after the end of its recording.
                    gain = old.frame - arrival.frame
                    candidates = gain_aware_suffix_retimes(
                        prefix, reference, prefix_arrival=arrival.frame,
                        reference_arrival=old.frame)
                    if not candidates:
                        skipped += 1
                        continue
                    pairs += 1
                    old_eval = evaluate_replay_with_sentinel(level, reference)
                    for offset, proposal in candidates:
                        proposals += 1
                        if progress and (proposals == 1 or proposals % 25 == 0):
                            progress(f"{report} gain-aware suffix retime progress: "
                                     f"{proposals} proposal(s) checked/queued, "
                                     f"source {source_label} -> {destination}; "
                                     f"{time.monotonic() - retime_started:.1f}s elapsed")
                        phase_progress("gain retime", ordinal - 1, len(eligible),
                                       "source stages", detail=f"{source_label} -> {destination}; "
                                       f"{proposals} proposals queued/checked")
                        # If a completed reference opened controls the new
                        # replay never activates, do not publish that shortcut.
                        checked = evaluate_replay_with_sentinel(level, proposal)
                        evaluations += 1
                        if (old_eval.valid and old_eval.finish_tick == len(reference)
                                and not _control_preserved(old_eval, checked)):
                            continue
                        before_stage = (stage_checkpoint_evals[later].objective_key
                                        if later is not None and
                                        stage_checkpoint_evals[later] is not None else None)
                        before_best = best_rank
                        stage_ok, completion_ok = offer(
                            proposal, later,
                            f"gain retime {source_label} -> {destination} "
                            f"({gain:+d}f, offset {offset:+d})")
                        feasible += int(stage_ok or completion_ok)
                        after_stage = (stage_checkpoint_evals[later].objective_key
                                       if later is not None and
                                       stage_checkpoint_evals[later] is not None else None)
                        new_stage = (after_stage is not None and
                                     record_improves(after_stage, before_stage))
                        new_best = (best_rank is not None and
                                    (before_best is None or record_improves(best_rank, before_best)))
                        stage_gains += int(new_stage)
                        completed_gains += int(new_best)
                        if merge_verbose and progress and (new_stage or new_best):
                            progress(f"{report} retime {source_label} -> {destination}: "
                                     f"saved {gain}f; offset {offset:+d}; "
                                     f"improved {'completed' if new_best else 'stage'}")
                    if merge_verbose and progress:
                        progress(f"{report} retime {source_label} -> {destination}: "
                                 f"checkpoint {arrival.frame}, old {old.frame}, "
                                 f"gain {gain}f, {len(candidates)} tested")
            phase_progress("gain retime", ordinal, len(eligible), "source stages",
                           detail=f"through {stage.name}; {proposals} proposals checked",
                           force=ordinal == len(eligible))
        if progress:
            progress(f"{report} gain-aware suffix retime: "
                     f"{pairs} gain/source-destination pair(s); "
                     f"{proposals} deterministic proposal(s); "
                     f"{feasible} feasible; {stage_gains} stage best(s) improved; "
                     f"{completed_gains} completed best(s) improved; "
                     f"{skipped} unavailable/non-positive comparisons; "
                     "no stochastic repair budget consumed")

    def run_bridge_repair_pass(report: str, offer, phase_progress) -> None:
        """Repair independent saved-prefix routes without blocking on failures.

        Every prefix gets a first opportunity before any gets a second one.
        A stalled splice (for example 564) therefore cannot consume all work
        or prevent a later/earlier independent gain from being propagated.
        """
        nonlocal evaluations, attempts
        phase_progress("bridge repair", 0, 1, "planning steps",
                       detail="selecting independent pairs and physical seam centres", force=True)
        # A verified in-memory best is a *score threshold*, not necessarily the
        # continuation to which the user wants to connect a manual edit.  In
        # particular a better completed positional input becomes best_output,
        # but the *older saved final* can still supply the missing suffix.
        # Keep both independent completions, preferring the persisted suffix.
        completions: list[tuple[str, tuple[InputFrame, ...]]] = []
        for name, candidate in (("saved completed", saved_final),
                                ("current best completed", best_output if best_rank is not None else None)):
            if candidate is None:
                continue
            checked = evaluate_replay_with_sentinel(level, candidate)
            if (checked.valid and checked.finish_tick == len(candidate) and
                    all(candidate != frames for _, frames in completions)):
                completions.append((name, tuple(candidate)))
        if not completions and progress:
            progress(f"{report} bridge repair: no verified completed suffix; "
                     "trying only intermediate saved splices")
        # Source provenance is fixed for the whole pass.  Do not replace the
        # positional input with best_output or suppress it merely because the
        # input currently holds the best completion time.
        comparison = next((frames for _, frames in completions if frames != source), None)
        first_difference = None
        if comparison is not None:
            first_difference = next((tick for tick, (left, right) in
                                     enumerate(zip(source, comparison))
                                     if left != right), None)
            if first_difference is None and len(source) != len(comparison):
                first_difference = min(len(source), len(comparison))
        manual_repair_seam = (min(len(source)-2, first_difference + merge_repair_window)
                              if first_difference is not None else len(source)-2)
        manual_repair_seam = max(2, manual_repair_seam)
        if progress:
            names = ", ".join(f"{label} ({len(frames)} frames)" for label, frames in completions)
            progress(f"{report} bridge sources: positional current input "
                     f"({len(source)} frames) is first; verified continuations: "
                     f"{names or 'none'}; manual seam {manual_repair_seam}")
        sources: list[tuple[str, tuple[InputFrame, ...], int | None]] = [
            ("current input", input_prefix_for_repair, None)]
        for index, stage in enumerate(stages):
            prefix = stage_checkpoints[index]
            if prefix is None:
                continue
            # A completed best may exceed a saved stage's *overall objective*
            # while that stage has a useful, faster local section.  The local
            # candidate is considered separately below, regardless of this.
            covered = False
            completed_best = next((frames for name, frames in completions
                                   if name == "current best completed"), None)
            if completed_best is not None:
                # A verified completion can end before a later helper's target
                # frame (e.g. finish at 788, final helper target at 811).
                # EndpointEvaluator needs the implicit neutral search tail,
                # but the saved completed replay itself must stay trimmed.
                completed_workspace = _materialise_splice_tail(
                    completed_best, stage.goal.target_frame)
                if stage_feasible(completed_workspace, index):
                    full_eval = original_endpoints[index].evaluate(completed_workspace)
                    score = stage_checkpoint_evals[index]
                    covered = (score is not None and
                               score.objective_key >= full_eval.objective_key)
            # Explicit source selection must not lose a saved candidate merely
            # because the current completion already covers that *goal*; its
            # downstream physics or interaction state may still differ.
            if (not covered or merge_repair_from == stage.name) and prefix != input_prefix_for_repair:
                sources.append((stage.name, prefix, index))
        primary_count = len(sources)
        # The saved archive has an independent fastest-section slot (when a
        # physical duration is measurable).  A locally faster replay may have
        # a *later absolute arrival* and a worse endpoint objective; it still
        # deserves an independent repair attempt.  Do not require it to beat
        # the current completed run or the saved stage best.
        primary_frames = {(frames, index) for _, frames, index in sources}
        for index, stage in enumerate(stages):
            candidates = sorted(archived_frontiers[index], key=lambda item, at=index: (
                (span if (span := section_duration(at, item)) is not None
                 else float('inf')),
                original_endpoints[at].evaluate(item).objective_key))
            for item in candidates:
                if (item, index) in primary_frames or item == input_prefix_for_repair:
                    continue
                duration = section_duration(index, item)
                label = (f"{stage.name} archived section ({duration} local frames)"
                         if duration is not None else
                         f"{stage.name} archived alternative (section time unknown)")
                sources.append((label, item, index))
                break

        # Independent source/continuation pairings: use persisted final first,
        # even if the positional input is already the in-memory best.  A
        # completed suffix identical to a source is skipped, but other suffixes
        # remain eligible.  The full verification gate still ranks completions.
        tasks = []
        for label, prefix, index in sources:
            suffixes = [(name, candidate, None, True)
                        for name, candidate in completions if candidate != prefix]
            if index is not None:
                for later in range(index + 1, len(stages)):
                    later_prefix = stage_checkpoints[later]
                    if later_prefix is not None and later_prefix != prefix:
                        suffixes.append((stages[later].name, later_prefix, later, False))
            else:
                for later in range(len(stages)):
                    later_prefix = stage_checkpoints[later]
                    if later_prefix is not None and later_prefix != prefix:
                        suffixes.append((stages[later].name, later_prefix, later, False))
            tasks.append((label, prefix, index, suffixes))
        attempts_used = feasible_pairs = search_calls = repair_evals = 0
        improved_stages = improved_completions = candidate_grafts = endpoint_candidates = 0
        failed_preflight = 0
        failure_reasons: dict[str, int] = {}
        attempted_labels: set[str] = set()
        seen_pairs: set[tuple[tuple[InputFrame, ...], tuple[InputFrame, ...]]] = set()
        # Targeting applies to *bridge mutation searches*. Direct verified
        # grafts remain a separate, inexpensive pass and are not suppressed.
        source_name = merge_repair_from
        destination_name = merge_repair_to
        if source_name is not None and source_name != 'current' and not any(
                stage.name == source_name for stage in stages):
            if progress:
                progress(f"{report} bridge repair: source {source_name!r} "
                         "is not in this route; no bridge pairs selected")
        if destination_name is not None and destination_name != 'completed' and not any(
                stage.name == destination_name for stage in stages):
            if progress:
                progress(f"{report} bridge repair: destination {destination_name!r} "
                         "is not in this route; no bridge pairs selected")
        active_tasks = []
        for label, prefix, index, suffixes in tasks:
            if source_name is not None and (
                    (source_name == 'current' and index is not None) or
                    (source_name != 'current' and
                     (index is None or stages[index].name != source_name))):
                continue
            filtered = [(name, candidate, later, complete)
                        for name, candidate, later, complete in suffixes
                        if (destination_name is None or
                            (destination_name == 'completed' and complete) or
                            (destination_name != 'completed' and later is not None and
                             stages[later].name == destination_name))]
            if filtered:
                active_tasks.append((label, prefix, index, filtered))

        def saved_frame_gain(item) -> int:
            """Frame lead over best *completed* replay at this helper goal.

            A spatial-only goal has no meaningful frame lead. Later-arriving
            archived sections remain eligible irrespective of this priority.
            """
            _label, prefix, index, _suffixes = item
            if index is None or not stages[index].goal.is_earliest:
                return 0
            best_completion = next((frames for _name, frames in completions), None)
            if best_completion is None:
                return 0
            try:
                prefix_eval = original_endpoints[index].evaluate(
                    _materialise_splice_tail(
                        prefix, stages[index].goal.target_frame))
                completed_eval = original_endpoints[index].evaluate(
                    _materialise_splice_tail(best_completion,
                                             stages[index].goal.target_frame))
                if prefix_eval.feasible and completed_eval.feasible:
                    return max(0, completed_eval.frame - prefix_eval.frame)
            except (ValueError, IndexError):
                return 0
            return 0

        # Give a proven checkpoint lead several independent destinations
        # early, rather than spending the whole default 48-pair budget on
        # one pairing per unrelated source. Retain the positional input's
        # legacy first opportunity when no explicit target was requested.
        prioritized = sorted((item for item in active_tasks
                              if saved_frame_gain(item) >= 2),
                             key=saved_frame_gain, reverse=True)
        ordinary = [item for item in active_tasks if item not in prioritized]
        plan: list[tuple[tuple, int]] = []
        if source_name is None and destination_name is None and ordinary and ordinary[0][2] is None:
            plan.append((ordinary.pop(0), 0))
        for item in prioritized:
            plan.extend((item, turn) for turn in range(min(2, len(item[3]))))
        # When the source is explicitly targeted, explore *every* requested
        # destination before moving to other sources. This is useful for e.g.
        # 527 -> 599 and 527 -> completed in a single pass.
        if source_name is not None:
            for item in ordinary:
                plan.extend((item, turn) for turn in range(len(item[3])))
        else:
            for turn in range(max((len(item[3]) for item in ordinary), default=0)):
                for item in ordinary:
                    if turn < len(item[3]):
                        plan.append((item, turn))
        for item in prioritized:
            plan.extend((item, turn) for turn in range(2, len(item[3])))
        if progress and (source_name is not None or destination_name is not None):
            progress(f"{report} bridge repair selection: "
                     f"from={source_name or 'all'}, to={destination_name or 'all'}; "
                     f"{len(active_tasks)} source(s), {len(plan)} candidate pair(s); "
                     f"budget {merge_repair_pairs}; "
                     f"repair frame {merge_repair_at_frame if merge_repair_at_frame is not None else 'automatic'}")
        # Build the set of independent pairings once. A large per-target
        # budget must not monopolise one seam before other sources are tried.
        selected_pairs = []
        for (label, prefix, index, suffixes), turn in plan:
            if len(selected_pairs) >= merge_repair_pairs:
                break
            if turn >= len(suffixes):
                continue
            target_name, suffix, later, needs_completion = suffixes[turn]
            if (prefix, suffix) in seen_pairs:
                continue
            seen_pairs.add((prefix, suffix))
            selected_pairs.append((label, prefix, index, target_name, suffix,
                                   later, needs_completion))
        attempts_used = len(selected_pairs)
        if progress:
            progress(f"{report} bridge pair selection: {len(plan)} planned pairing "
                     f"slot(s); {attempts_used} distinct pair(s) selected "
                     f"(merge-repair-pairs cap {merge_repair_pairs}); "
                     f"{max(0, len(plan) - attempts_used)} remaining or "
                     "duplicate slot(s); prioritized saved frame leads first, "
                     "ordinary sources round-robin")
        budget = config.repair_iterations
        chunk = min(budget, merge_repair_sweep_iterations)
        total_sweeps = (budget + chunk - 1) // chunk
        feasible_pair_keys: set[tuple] = set()
        # A sweep is ONLY a scheduling quantum, never a new physical seam.
        # Plan distinct centres first, then grant EACH centre its own complete
        # repair-iterations budget (per worker/target). Otherwise moving the
        # centre on every sweep silently divides the intended seam budget.
        pair_seams: list[tuple[tuple[int, ...], int | None]] = []
        for label, prefix, index, target_name, suffix, later, needs_completion in selected_pairs:
            protected_through = None
            if index is not None:
                try:
                    evaluation = original_endpoints[index].evaluate(
                        _materialise_splice_tail(
                            prefix, stages[index].goal.target_frame))
                    if evaluation.feasible and stages[index].goal.is_earliest:
                        protected_through = evaluation.frame
                except (ValueError, IndexError):
                    pass
            if merge_repair_at_frame is not None:
                # An explicit physical target is always exact; no clamping,
                # additional centres, or surprise extra repair campaigns.
                pair_seams.append(((merge_repair_at_frame,), protected_through))
                continue
            base = (stages[index].end if index is not None else
                    min(len(prefix) - 2, max(manual_repair_seam,
                        stages[later].end if later is not None else manual_repair_seam)))
            if protected_through is not None:
                base = max(base, protected_through + max(3, merge_repair_window // 2))
            # Match the physical prefix's live horizon. The native bridge
            # evaluator will clamp dead/finished sources as well; planning
            # within the same corridor avoids paying for duplicate centres.
            physical = evaluate_replay_with_sentinel(level, prefix)
            live = (physical.dead_tick - 1 if physical.dead_tick is not None else
                    physical.finish_tick - 2 if physical.finish_tick is not None else
                    len(prefix) - 2)
            latest = min(len(prefix) - 2, len(suffix) - 2,
                         live + max(2, merge_repair_window // 4))
            earliest = max(2, protected_through + 2 if protected_through is not None else 2)
            if latest < earliest:
                # Keep one visible preflight attempt to explain why this
                # pairing cannot be repaired after its protected checkpoint.
                centres = (max(earliest, base),)
            else:
                first = max(earliest, min(base, latest))
                available = latest - first
                count = min(merge_repair_seams, available + 1)
                centres = tuple(dict.fromkeys(
                    first + (available * i) // max(1, count - 1)
                    for i in range(count)))
            pair_seams.append((centres, protected_through))
        # Interleave by centre before pairing: every selected pairing/seam
        # gets its first quantum before any receives its second quantum.
        jobs = [(pair_number, seam_number, seam, protected)
                for seam_number in range(1, max((len(seams) for seams, _ in pair_seams), default=0) + 1)
                for pair_number, (seams, protected) in enumerate(pair_seams, 1)
                if seam_number <= len(seams)
                for seam in (seams[seam_number - 1],)]
        if progress:
            progress(f"{report} bridge scheduling: {len(selected_pairs)} independent "
                     f"pair(s); {len(jobs)} physical seam centre(s); "
                     f"{total_sweeps} sweep(s) per seam; {chunk} proposals "
                     f"per worker per target per full sweep; "
                     f"{budget} per worker/target FOR EACH seam, not globally; "
                     f"targets {merge_repair_targets}; "
                     f"explicit seam {merge_repair_at_frame if merge_repair_at_frame is not None else 'automatic'}")
        total_jobs = len(jobs) * total_sweeps
        finished_jobs = 0
        phase_progress("bridge repair", 0, total_jobs, "seam sweeps", force=True)
        for sweep_number in range(1, total_sweeps + 1):
            batch_iterations = min(chunk, budget - (sweep_number - 1) * chunk)
            if progress:
                progress(f"{report} bridge sweep {sweep_number}/{total_sweeps}: "
                         f"{len(jobs)} independent seam job(s); "
                         f"{batch_iterations} proposals/worker/target for each job")
            for job_number, (pair_number, seam_number, seam, protected_through) in enumerate(jobs, 1):
                label, prefix, index, target_name, suffix, later, needs_completion = selected_pairs[pair_number - 1]
                attempted_labels.add(label)
                phase_progress("bridge repair", finished_jobs, total_jobs, "seam sweeps",
                               detail=f"sweep {sweep_number}/{total_sweeps}, "
                               f"{label} -> {target_name}, seam {seam}")
                if progress and (merge_verbose or job_number == 1 or
                                 job_number == len(jobs) or
                                 job_number % max(1, len(jobs) // 8) == 0):
                    progress(f"{report} bridge {label} -> {target_name}: "
                             f"sweep {sweep_number}/{total_sweeps}, "
                             f"pair {pair_number}/{len(selected_pairs)}, "
                             f"seam {seam_number}/{len(pair_seams[pair_number - 1][0])} "
                             f"(frame {seam}); job {job_number}/{len(jobs)}; "
                             f"protected checkpoint through frame {protected_through}; "
                             f"window {merge_repair_window}, targets {merge_repair_targets}, "
                             f"{config.workers} worker(s) x {batch_iterations} "
                             "proposals per target and backend batch")
                try:
                    result = repair_suffix_grafts(
                        level, prefix, suffix, seam_frame=seam,
                        config=replace(config, repair_iterations=batch_iterations),
                        window=merge_repair_window, targets=merge_repair_targets,
                        completion_required=needs_completion,
                        seed=rng.getrandbits(63),
                        protected_through=protected_through,
                        at_frame=merge_repair_at_frame,
                        progress=(lambda line, prefix_name=label, suffix_name=target_name:
                                  progress(f"{report} bridge {prefix_name} -> {suffix_name}: {line}")
                                  if progress and merge_verbose else None))
                except KeyboardInterrupt:
                    if progress:
                        progress(f"{report} bridge interrupted; verified results saved "
                                 "before interruption are retained")
                    raise
                except (ValueError, RuntimeError) as exc:
                    failed_preflight += 1
                    reason = f"preflight {type(exc).__name__}"
                    failure_reasons[reason] = failure_reasons.get(reason, 0) + 1
                    # A corrupt or unrepairable section may fail its preflight.
                    # Do not lose other source/suffix opportunities.
                    if progress and merge_verbose:
                        progress(f"{report} bridge {label} -> {target_name}: "
                                 f"failed ({type(exc).__name__}: {exc}); "
                                 "continuing with independent repair pairs")
                    finished_jobs += 1
                    phase_progress("bridge repair", finished_jobs, total_jobs, "seam sweeps",
                                   detail=f"{label} -> {target_name}: preflight rejected",
                                   force=finished_jobs == total_jobs)
                    continue
                search_calls += result.searches
                repair_evals += result.evaluations
                endpoint_candidates += result.endpoint_candidates
                candidate_grafts += len(result.grafts)
                if not result.grafts:
                    reason = result.failure_reason or "no replay-verified graft"
                    failure_reasons[reason] = failure_reasons.get(reason, 0) + 1
                any_feasible = False
                before_stage_key = (stage_checkpoint_evals[later].objective_key
                                    if later is not None and stage_checkpoint_evals[later] is not None
                                    else None)
                before_completion_rank = best_rank
                for repaired in result.grafts:
                    stage_ok, completed_ok = offer(repaired, later, f"repair {label} -> {target_name}")
                    any_feasible = stage_ok or completed_ok or any_feasible
                if any_feasible:
                    feasible_pair_keys.add((prefix, suffix))
                after_stage_key = (stage_checkpoint_evals[later].objective_key
                                   if later is not None and stage_checkpoint_evals[later] is not None
                                   else None)
                stage_improved = (after_stage_key is not None and
                                  record_improves(after_stage_key, before_stage_key))
                completion_improved = (best_rank is not None and
                                      (before_completion_rank is None or record_improves(best_rank, before_completion_rank)))
                improved_stages += int(stage_improved)
                improved_completions += int(completion_improved)
                if progress and merge_verbose:
                    status = ('improved completed replay' if completion_improved else
                              'improved stage best' if stage_improved else
                              'feasible but no improvement' if any_feasible else
                              result.failure_reason or 'no verified graft')
                    progress(f"{report} bridge {label} -> {target_name}: "
                             f"sweep {sweep_number}; {status}; "
                             f"{len(result.grafts)} verified graft(s); "
                             f"{result.endpoint_candidates} endpoint candidate(s), "
                             f"{result.rejected_prefix} immutable-prefix violation(s); "
                             f"{result.searches} backend search(es), "
                             f"{result.evaluations} evaluations")
                finished_jobs += 1
                phase_progress("bridge repair", finished_jobs, total_jobs, "seam sweeps",
                               detail=f"sweep {sweep_number}/{total_sweeps}, "
                               f"{label} -> {target_name}, seam {seam}",
                               force=finished_jobs == total_jobs)
        feasible_pairs = len(feasible_pair_keys)
        evaluations += repair_evals
        attempts += search_calls
        if progress:
            progress(f"{report} bridge repair done: {attempts_used} independent "
                     f"pair(s) attempted; {feasible_pairs} feasible; "
                     f"{improved_stages} stage best(s) improved; "
                     f"{improved_completions} completed best(s) improved; "
                     f"{candidate_grafts} verified graft candidate(s), "
                     f"{endpoint_candidates} endpoint candidate(s); "
                     f"{attempts_used-feasible_pairs} not feasible; "
                     f"{failed_preflight} failed preflight(s); "
                     f"{search_calls} backend search(es), {repair_evals} evaluations "
                     f"over {len(jobs)} seam centre(s) x {total_sweeps} budget sweep(s); "
                     f"positional input {'attempted' if 'current input' in attempted_labels else 'not attempted'}, "
                     f"archived sections {sum(label in attempted_labels for label, _, _, _ in active_tasks if 'archived' in label)}"
                     f"/{sum('archived' in label for label, _, _, _ in active_tasks)} attempted; "
                     "failed pairs do not stop other attempts")
            if failure_reasons:
                progress(f"{report} bridge rejection reasons: " +
                         "; ".join(f"{name}: {count}" for name, count in
                                   sorted(failure_reasons.items())))

    # The input must remain a separate repair source even when saved final
    # state is used for other search or reporting paths.
    input_prefix_for_repair = _materialise_splice_tail(source, len(current) - 1)

    if merge_stage_bests:
        if skip_startup_merge:
            if progress:
                progress("[auto:user-splice:merge:startup] skipped "
                         "(--skip-startup-merge); saved checkpoint seeds remain available")
        else:
            run_saved_merge_pass("startup", repair=merge_repair_only)
        if merge_only:
            report_checkpoint_summary("after merges")
            return UserSpliceResult(best_output, improvements, attempts, evaluations)

    # When a startup merge already propagated the saved/starting records,
    # only a subsequent search gain warrants a second (final) merge.
    if merge_stage_bests and not skip_startup_merge:
        final_merge_keys = stage_record_keys()
        final_merge_improvements = improvements
    else:
        final_merge_keys = archived_stage_keys
        final_merge_improvements = 0

    if type(resume_outer_round) is not int or resume_outer_round < 0:
        raise ValueError("invalid saved outer-round progress")
    first_round = (int(active_phase["round_no"]) if active_phase is not None
                   else resume_outer_round)
    max_stage_lookback = max(
        (int(stage.config_overrides.get("stage_lookback", config.stage_lookback))
         for stage in stages), default=config.stage_lookback)
    for round_no in (itertools.count(first_round) if config.rounds == 0
                     else range(first_round, config.rounds)):
        # --start-at-splice is a restart point for round 1 only when opted in.
        # Use absolute round numbers so interrupted searches resume correctly.
        round_first_stage = (0 if start_first_round_only and round_no > 0
                             else first_stage)
        if progress and round_first_stage != first_stage:
            progress(f"[auto:user-splice:round-start] round {round_no+1}: "
                     f"starting again from {stages[round_first_stage].name!r}")
        begun = time.monotonic()
        selected = (config.splice_round_speeds[min(round_no, len(config.splice_round_speeds)-1)]
                    if config.splice_round_speeds else config.splice_speed)
        if (progress and selected and config.search_backend not in
                ("hybrid", "hybrid-restart", "hybrid-local-control")):
            progress(f"[auto:user-splice] round {round_no+1}: speed={selected} "
                     "(one complete cycle for vfast; otherwise cycle-level stagnation)")
        # A propagation run deliberately retries the archived splice-best
        # path on every outer round, rather than restarting only from the best
        # fully completed run. Completed replay verification remains strict,
        # but preceding helper objectives do not constrain later stages.
        # When the input seed is disabled, an unchanged input must not slip
        # back in through the initial history or an archived identical replay.
        history: list[list[tuple[InputFrame, ...]]] = [[propagation_seed]
            if (use_current_run or propagation_seed != input_seed) else []]
        history_origins: list[int | None] = [from_best_index]
        if vvfast:
            history, history_origins = [[vvfast_seed]], [None]
        if not vvfast and round_first_stage == 0 and archived_frontiers[0]:
            # A normal restart can search from saved alternatives immediately,
            # rather than merely comparing their scores after the search.
            history[0] = list(dict.fromkeys((*history[0],
                                             *archived_frontiers[0][:config.frontier if use_current_run else max(1, config.frontier)])))
        # Reconstruct lookback at the interrupted stage, not only at the
        # originally requested start. Other routes remain on disk while the
        # interrupted backend's own seed is resumed first.
        restore_index = int(active_phase["stage_index"]) if active_phase is not None else round_first_stage
        if not vvfast and restore_index > 0:
            if from_best_index is None and archived_frontiers[restore_index - 1]:
                history[0] = list(dict.fromkeys(
                    (*archived_frontiers[restore_index - 1][:config.frontier if use_current_run else max(1, config.frontier)], *history[0])))
                history_origins[0] = restore_index - 1
            for prior in range(restore_index - 2, max(-1, restore_index - max_stage_lookback - 1), -1):
                if archived_frontiers[prior]:
                    history.append(archived_frontiers[prior][:config.frontier])
                else:
                    history.append([])
                history_origins.append(prior)
            history = history[:max_stage_lookback]
            history_origins = history_origins[:max_stage_lookback]
        improved = False
        unfulfilled: list[str] = []
        # New stage bests are considered at the next stage boundary, not in
        # every worker callback. Keep only the latest verified faster arrival.
        next_section_retimes: dict[int, tuple[tuple[InputFrame, ...], int,
                                             tuple[tuple[InputFrame, ...], ...]]] = {}
        stage_begin = int(active_phase["stage_index"]) if active_phase is not None else round_first_stage
        for index in range(stage_begin, last_stage + 1):
            stage = stages[index]
            vvfast_baseline = (original_endpoints[index].evaluate(vvfast_seed)
                               if vvfast else None)
            vvfast_rejected_best = None
            if not single_input_seed:
                # Prefer the actually reached n-1 checkpoint, or n-2 when
                # n-1 has no feasible replay. A newly gained frame can move
                # this boundary earlier during later outer rounds.
                earlier = tuple(stage_best_evaluation[i] for i in
                                range(index - 1, max(-1, index - 3), -1))
                # A true section length requires both bounding goals to be
                # feasible on the same replay; independent checkpoint frames
                # cannot be subtracted as if they formed a viable route.
                measured_section = None
                if index > 0:
                    for replay_candidate in (() if vvfast else (stage_checkpoints[index],
                                             restored_stage_frames[index],
                                             current, best_output)):
                        if replay_candidate is None:
                            continue
                        measured_section = section_duration(index, replay_candidate)
                        if measured_section is not None:
                            break
                range_score = stage_best_evaluation[index]
                if vvfast:
                    # Adapt the edit window to the carried route only, not
                    # faster arrival frames from unrelated archived routes.
                    scores = (original_endpoints[i].evaluate(vvfast_seed)
                              for i in range(index - 1, max(-1, index - 3), -1))
                    earlier = tuple(score if score.feasible else None for score in scores)
                    range_score = vvfast_baseline if vvfast_baseline.feasible else None
                    measured_section = section_duration(index, vvfast_seed) if index else None
                configured_range = (stage.start, stage.end)
                stage, range_warnings = _adapt_named_stage_range(
                    stage, earlier, range_score,
                    lookback=config.adaptive_range_lookback,
                    warn_frames=config.section_warning_frames,
                    measured_section=measured_section)
                if progress:
                    range_adapted = (stage.start, stage.end) != configured_range
                    for warning_index, warning in enumerate(range_warnings):
                        # The first warning describes the adjusted range when
                        # one was necessary. Keep length warnings separate so
                        # only those remain red in the terminal.
                        tag = ("range-adapted" if range_adapted and warning_index == 0
                               else "range-warning")
                        progress(f"[auto:user-splice:{tag}] {warning}")
            # Stage-specific Local TOML is an override for both Auto and Local
            # search backends, not a new choice of search backend.
            overrides = dict(stage.config_overrides)
            if vvfast:
                overrides.update(splice_speed="vvfast", splice_round_speeds=(),
                                 splice_rounds=1, splice_stagnation_rounds=0,
                                 splice_auto_stagnation_rounds=0,
                                 splice_local_stagnation_rounds=0)
            stage_config = splice_config_for_round(replace(config, **overrides), round_no)
            if progress and stage.config_overrides:
                progress(f"[auto:user-splice:config] {stage.name!r}: "
                         + ", ".join(f"{key}={value}" for key, value in
                                     sorted(stage.config_overrides.items()))
                         + f"; search={stage_config.search_backend}")
            stage_started = time.monotonic()
            evaluations_before_stage = evaluations
            attempts_before_stage = attempts
            temp_gains = 0
            stage_history = history[:stage_config.stage_lookback]
            stage_history_origins = history_origins[:stage_config.stage_lookback]
            branches = _stage_sources_history(stage_history, config.frontier)
            if from_best_index is None:
                # Selection quotas stay unchanged, but search the best seed
                # from each prior stage before lower-ranked alternatives from
                # that same stage: n-1 rank 1, n-2 rank 1, ..., n-1 rank 2.
                # A replay in multiple pools takes its best (rank, recency).
                priorities: dict[tuple[InputFrame, ...], tuple[int, int]] = {}
                for depth, pool in enumerate(stage_history):
                    for rank, candidate in enumerate(pool):
                        key = (rank, depth)
                        if candidate not in priorities or key < priorities[candidate]:
                            priorities[candidate] = key
                branches.sort(key=lambda candidate: priorities[candidate])
            if start_from_stage_bests and stage_checkpoints[index] is not None:
                # Retry the best of *this* splice as another starting point,
                # even when it never propagated to the previous stage frontier.
                local_best = _materialise_splice_tail(
                    stage_checkpoints[index], len(current) - 1)
                branches = [local_best, *(b for b in branches if b != local_best)]
            if from_best_index is None and not vvfast:
                # A reconverged route can carry several independently searched
                # prefixes. Reserve a search for every injected branch before
                # the normal frontier quota; physical duplicates are removed
                # below, but a slower branch must not disappear at this seam.
                if index == stage_begin and initial_seeds:
                    injected = [_materialise_splice_tail(
                        tuple(editable_frames(candidate)), len(current) - 1)
                        for candidate in initial_seeds]
                    branches = list(dict.fromkeys((*injected, *branches)))
                # Manual input edits are optional search seeds. When disabled,
                # discard them even if the same replay is in an old archive.
                # The input is still used for scoring/reporting baselines.
                if use_current_run:
                    branches = [input_seed, *(b for b in branches if b != input_seed)]
                else:
                    branches = [b for b in branches if b != input_seed]
            archived_seed_details: dict[tuple[InputFrame, ...], str] = {}
            if not single_input_seed and not vvfast and index in next_section_retimes:
                fast_replay, fast_frame, old_sources = next_section_retimes.pop(index)
                # Use real prior arrivals on each source; nominal splice
                # numbers and goal deadlines are not physical seam frames.
                source_endpoint = original_endpoints[index - 1]
                # Bound this deterministic preparation step independently of
                # the size of saved archives and the ordinary seed quota.
                references = dict.fromkeys((*old_sources, *branches[:3], input_seed))
                ranked_references = []
                for reference_replay in tuple(references)[:8]:
                    reference_replay = _materialise_splice_tail(
                        reference_replay, stage.goal.target_frame)
                    source_score = source_endpoint.evaluate(reference_replay)
                    if not source_score.feasible or source_score.frame <= fast_frame:
                        continue
                    next_score = original_endpoints[index].evaluate(reference_replay)
                    section_end = (next_score.frame if next_score.feasible and
                                   next_score.frame > source_score.frame else
                                   stage.goal.target_frame)
                    activity = sum(int(f.left or f.right or f.jump) for f in
                                   reference_replay[source_score.frame + 1:section_end + 1])
                    # Prefer an actual feasible continuation over an archived
                    # stage-only replay padded with neutral input. Otherwise
                    # prefer a section containing real control transitions.
                    ranked_references.append((not next_score.feasible, -activity,
                                              reference_replay, source_score))
                ranked_references.sort(key=lambda item: item[:2])
                for _, _, reference_replay, source_score in ranked_references:
                    shifted = _realign_next_section_seed(
                        fast_replay, reference_replay,
                        improved_arrival=fast_frame,
                        reference_arrival=source_score.frame,
                        next_target=stage.goal.target_frame,
                        next_start=stage.start,
                        source_endpoint=source_endpoint,
                        next_endpoint=original_endpoints[index],
                        next_level=stage_levels[index])
                    if shifted is None:
                        continue
                    offset, candidate = shifted
                    if candidate not in branches:
                        branches.append(candidate)
                        description = (f"realigned {stages[index-1].name} -> "
                                       f"{stage.name} ({source_score.frame-fast_frame}f lead, "
                                       f"offset {offset:+d})")
                        archived_seed_details[candidate] = description
                        seed_ancestry[candidate] = seed_lineage(fast_replay, index)
                        if progress:
                            progress(f"[auto:user-splice:realign] {description}; "
                                     "verified source checkpoint; next stage search seed only")
                    break
            # Reserve the fastest archived section for a *final* seed. Do not
            # assemble it yet: earlier seeds may discover a better section to
            # receive the donor's inputs. A graft does not need to be feasible
            # before search, and the intact archived replay is never used as
            # a fallback for a failed graft.
            archived_section = (fastest_archived_section(index)
                                if not single_input_seed and not vvfast else None)
            if active_phase is not None and index == stage_begin:
                # Never search another route before recovering the interrupted
                # backend. The other viable routes remain archived separately.
                resumed_branch = tuple(editable_frames(decode_complex_replay(
                    active_phase["branch"]).frames))
                branches = [resumed_branch, *(b for b in branches if b != resumed_branch)]
            if single_input_seed:
                # Standalone `hybrid` is one Auto/Local search on the movie's
                # launch-time `inputs`, not a multi-splicer campaign. Saved
                # completions, stage checkpoints and frontier archives remain
                # comparison/publication references, never additional seeds.
                # A resumed backend uses the same launch-time input branch;
                # the resume identity above rejects older multi-seed states.
                if active_phase is not None and index == stage_begin and branches[0] != input_seed:
                    raise ValueError("single-input hybrid resume does not match "
                                     "the launch-time input replay")
                branches = [input_seed]
            if vvfast:
                branches = [vvfast_seed]
            # A current input, a saved final replay and a frontier candidate
            # can be distinct files but identical searches after stage.start.
            # Keep their first-ranked origin and avoid repeated millions of
            # backend proposals on the same physical start and input suffix.
            if not branches:
                raise ValueError(f"splice {stage.name!r} has no search seeds after "
                                 "disabling the current input; load saved splice "
                                 "frontiers/checkpoints or a distinct completed best")
            before_dedup = len(branches)
            branches = _unique_search_seeds(stage_levels[index], branches, stage.start)
            if progress and before_dedup != len(branches):
                progress(f"[auto:user-splice] {stage.name!r}: skipped "
                         f"{before_dedup - len(branches)} physically duplicate seed(s)")
            if progress and len(stage_history) > 1:
                labels = "/".join(f"n-{i}" for i in range(1, len(stage_history) + 1))
                counts = "/".join(str(len(pool)) for pool in stage_history)
                order = ("current input, then " if from_best_index is None and
                         use_current_run else "")
                if active_phase is not None and index == stage_begin:
                    order = "resumed backend, then " + order
                seed_count = (f"up to {len(branches) + 1} seed(s)" if
                              archived_section is not None else
                              f"{len(branches)} seed(s)")
                archive_note = (", archived transplant last" if
                                archived_section is not None else "")
                progress(f"[auto:user-splice] {stage.name!r}: "
                         f"{seed_count}: {order}{labels} frontiers{archive_note} "
                         f"({counts} available; lookback {stage_config.stage_lookback})")
            # Previously discovered stage elites are valid candidates without
            # spending more simulation proposals to rediscover them.
            eligible: dict[tuple[InputFrame, ...], tuple] = {}
            for saved in (() if vvfast else elites[index]):
                if stage_feasible(saved, index):
                    eligible[saved] = original_endpoints[index].evaluate(saved).objective_key
            planned_seeds = len(branches) + int(archived_section is not None)

            def ordered_search_seeds():
                # This generator is deliberately lazy. The final candidate is
                # constructed only after the preceding _search_stage calls
                # have updated ``eligible`` and stage_checkpoints.
                yield from branches
                if archived_section is None:
                    return
                # Choose the best *current* stage result, including results
                # obtained during this round, before older saved/source runs.
                # If no stage result reaches the goal yet, still attempt a
                # transplant on the best available source prefix.
                ranked_bases = list(sorted(eligible, key=eligible.__getitem__))
                checkpoint = stage_checkpoints[index]
                if checkpoint is not None and checkpoint not in ranked_bases:
                    checkpoint_score = original_endpoints[index].evaluate(
                        _materialise_splice_tail(
                            checkpoint, stage.goal.target_frame))
                    if checkpoint_score.feasible:
                        checkpoint_rank = checkpoint_score.objective_key
                        insertion = next((position for position, candidate
                                          in enumerate(ranked_bases)
                                          if eligible[candidate] > checkpoint_rank),
                                         len(ranked_bases))
                        ranked_bases.insert(insertion, checkpoint)
                ranked_bases.extend(branches)
                seen_bases = set()
                for base in ranked_bases:
                    if base in seen_bases:
                        continue
                    seen_bases.add(base)
                    graft = transplant_fastest_archived_section(
                        index, base, archived_section)
                    if graft is None:
                        continue
                    candidate, description = graft
                    # The archived seed should add a distinct search, not
                    # repeat a normal seed (or an identical native prefix).
                    if (candidate in branches or
                            len(_unique_search_seeds(stage_levels[index],
                                                     [*branches, candidate],
                                                     stage.start)) <= len(branches)):
                        continue
                    archived_seed_details[candidate] = description
                    seed_ancestry[candidate] = seed_lineage(base, index)
                    if progress:
                        progress(f"[auto:user-splice:archive-seed] "
                                 f"{stage.name!r}: {description}")
                    yield candidate
                    return
                if progress:
                    progress(f"[auto:user-splice:archive-seed] "
                             f"{stage.name!r}: no distinct transplantable "
                             "current route; archived seed skipped")

            for seed_index, branch in enumerate(ordered_search_seeds(), 1):
                parent_lineage = seed_lineage(branch, index)
                # Sources are ranked *within* their own checkpoint objective,
                # not by the score of the stage we are about to search.
                source_detail = "input/best completed replay"
                if vvfast:
                    source_detail = "vvfast carried input"
                elif active_phase is not None and index == stage_begin and seed_index == 1:
                    source_detail = "resumed interrupted backend seed"
                elif from_best_index is None and branch == input_seed:
                    source_detail = "current input run"
                elif (start_from_stage_bests and stage_checkpoints[index] is not None and
                      branch == _materialise_splice_tail(stage_checkpoints[index], len(current)-1)):
                    source_detail = f"start from splice {stage.name} (saved stage best)"
                elif branch in archived_seed_details:
                    source_detail = archived_seed_details[branch]
                else:
                    origins = [(pool.index(branch), depth, origin)
                               for depth, (pool, origin) in enumerate(
                                   zip(stage_history, stage_history_origins)) if branch in pool]
                    if origins:
                        rank, _depth, origin = min(origins)
                        if origin is not None:
                            source_detail = (f"start from splice {stages[origin].name} "
                                             f"(n-{index-origin}, source rank {rank+1})")
                        elif from_best_index is not None:
                            source_detail = f"start from splice {stages[from_best_index].name}"
                # A frontier may be an older alternative, not the saved stage
                # winner. Record its *source* without falsely claiming it
                # inherited the newest saved checkpoint's exact improvement.
                if not parent_lineage:
                    for pool, prior in zip(stage_history, stage_history_origins):
                        if prior is None or prior >= index or branch not in pool:
                            continue
                        prior_checkpoint = stage_checkpoints[prior]
                        prior_score = stage_checkpoint_evals[prior]
                        if prior_checkpoint is not None and prior_score is not None and (
                                _replay_control_prefix(branch, prior_score.frame) ==
                                _replay_control_prefix(prior_checkpoint, prior_score.frame)):
                            parent_lineage = dict(stage_checkpoint_lineage[prior])
                            parent_lineage[stages[prior].name] = _checkpoint_prefix_id(
                                prior_checkpoint, prior_score.frame)
                        break
                note_stage_seed(index, parent_lineage)
                if progress:
                    phase_mode = (stage_config.splice_auto_stagnation_rounds or
                                  stage_config.splice_local_stagnation_rounds)
                    if stage_config.search_backend in ("hybrid", "hybrid-restart", "hybrid-local-control"):
                        auto_per_worker = (stage_config.hybrid_auto_iterations
                                           if stage_config.hybrid_auto_iterations is not None
                                           else stage_config.iterations)
                        allocation = (f"{stage_config.workers * (auto_per_worker + stage_config.iterations * stage_config.hybrid_local_rounds) * stage_config.hybrid_cycles} "
                                      "maximum nominal proposal slots per seed over all hybrid cycles "
                                      f"(Auto {auto_per_worker}, Local {stage_config.iterations} "
                                      "proposals/worker/round)")
                    elif phase_mode:
                        allocation = (f"up to {stage_config.iterations * stage_config.workers * stage_config.splice_rounds} "
                                      "nominal proposal slots per backend batch; "
                                      "total depends on independent Auto/Local stagnation limits")
                    elif stage_config.splice_stagnation_rounds:
                        allocation = (f"{stage_config.iterations * stage_config.workers * stage_config.splice_rounds} "
                                      "nominal proposal slots per cycle for this seed "
                                      "(shared by backends when search=both)")
                    else:
                        allocation = (f"{stage_config.iterations * stage_config.workers * stage_config.splice_rounds} "
                                      "nominal proposal slots for this seed "
                                      "(shared by the two backends when search=both)")
                    progress(f"[auto:user-splice] round {round_no+1}/{config.rounds or chr(8734)} "
                             f"stage {index+1}/{len(stages)} {stage.name!r} "
                             f"seed {seed_index}/{planned_seeds} [{source_detail}]; "
                             f"range {stage.start}:{stage.end}, target {stage.goal.target_frame}; "
                             f"search={'Auto -> Local' if stage_config.search_backend == 'both' else stage_config.search_backend}; "
                             f"{allocation}")
                def accept_stage_candidate(candidate: tuple[InputFrame, ...]) -> None:
                    nonlocal current, best_output, best_rank, improvements, improved, temp_gains
                    nonlocal vvfast_rejected_best
                    # Verify promising live candidates without making every
                    # worker wait for repeated stage/archive simulations.
                    # The encode/decode round trip only rebuilds trigger bits;
                    # editable_frames drops them again. Check this stage alone.
                    normalized = tuple(editable_frames(candidate))
                    if not single_input_seed:
                        # Multi-splicer accepts earlier-stage/early-completion
                        # replays that can end before this stage's deadline.
                        # Their neutral tail is a search workspace only.
                        normalized = _materialise_splice_tail(
                            normalized, stage.goal.target_frame)
                    if single_input_seed or vvfast:
                        # Hybrid's editable interval may extend beyond an early
                        # qualifying goal. Keep all original inputs after that
                        # arrival, not the backend's post-arrival mutations.
                        # Preserve the survival witness when requested.
                        preliminary = original_endpoints[index].evaluate(normalized)
                        if preliminary.feasible:
                            through = preliminary.frame + stage.goal.survive_after_goal
                            if vvfast:
                                if stage.goal.velocity_frames is not None:
                                    through = max(through, stage.goal.velocity_frames[1])
                                protected = _materialise_splice_tail(normalized, through)
                                normalized = (protected[:through + 1] +
                                              vvfast_seed[through + 1:])
                            elif through + 1 < len(normalized):
                                normalized = (normalized[:through + 1]
                                              + input_seed[through + 1:])
                    if normalized in eligible:
                        # Duplicate live notifications and returned winners are
                        # common; their verified stage score cannot change.
                        return
                    evaluation = original_endpoints[index].evaluate(normalized)
                    if vvfast:
                        if not evaluation.feasible:
                            return
                        if (vvfast_baseline.feasible and
                                evaluation.objective_key > vvfast_baseline.objective_key):
                            if (vvfast_rejected_best is None or
                                    evaluation.objective_key < vvfast_rejected_best.objective_key):
                                vvfast_rejected_best = evaluation
                            return
                    # A faster canonical completion is valid even if this
                    # *helper* goal is infeasible. Such a route must never be
                    # discarded before independently checking the finish.
                    candidate_final = (
                        final_rank(normalized)
                        if require_complete or
                        (evaluation.feasible and index == len(stages) - 1)
                        else None
                    )
                    is_final_gain = (candidate_final is not None
                                     and record_improves(candidate_final[0], best_rank))
                    # A newly saved completed replay can improve the full-run
                    # ranking without beating the saved *stage* absolute best.
                    # Snapshot that comparison before the candidate can update
                    # stage_best_evaluation below; use it for both gain logs.
                    previous_absolute = stage_best_evaluation[index]
                    if single_input_seed:
                        saved_completion = completed_stage_evaluations[index]
                        if (saved_completion is not None and
                                (previous_absolute is None or
                                 saved_completion.objective_key < previous_absolute.objective_key)):
                            previous_absolute = saved_completion
                    absolute_stage_gain = (evaluation.feasible and
                                           (previous_absolute is None or
                                            record_improves(evaluation.objective_key, previous_absolute.objective_key)))
                    if not evaluation.feasible:
                        if not is_final_gain:
                            return
                    else:
                        # Earlier goals may be bypassed. Only the current
                        # goal selects stage improvements and backend leaders.
                        rank = evaluation.objective_key
                        eligible[normalized] = rank
                        # Keep provenance only for accepted leaders, not for
                        # millions of merely feasible proposals. Frontiers
                        # that share the winning goal prefix are annotated at
                        # the stage boundary below.
                        # Frontier archives are persistence, not the active
                        # population. Flush them at stage boundaries.
                        old_stage_rank = stage_best[index]
                        old_evaluation = stage_best_evaluation[index]
                        if single_input_seed and not vvfast:
                            previous_session = session_stage_evaluations[index]
                            if (previous_session is None or
                                    record_improves(rank, previous_session.objective_key)):
                                session_stage_evaluations[index] = evaluation
                                if session_best_callback is not None:
                                    # The named checkpoint remains the absolute
                                    # best; persist the session leader separately
                                    # even if a stronger saved checkpoint exists.
                                    session_best_callback(stage.name, stage_export(normalized, index))
                                if progress:
                                    label = ("new absolute best" if absolute_stage_gain else
                                             "improves input only")
                                    progress(
                                        f"[auto:hybrid:gain:{'absolute' if absolute_stage_gain else 'input'}] "
                                        f"{stage.name!r}: {label}; "
                                        f"{_stage_improvement_text(stage.goal, previous_session, evaluation, level=level)}; "
                                        f"{_stage_savings_text(stage.goal, evaluation, input_stage_evals[index], 'input run')}; "
                                        f"{_stage_savings_text(stage.goal, evaluation, previous_absolute, 'previous absolute best')}")
                        saved_stage = stage_checkpoint_evals[index]
                        if (record_improves(rank, old_stage_rank) and
                                (saved_stage is None or
                                 record_improves(rank, saved_stage.objective_key))):
                            if (not single_input_seed and not vvfast and index < last_stage and
                                    old_evaluation is not None and
                                    old_evaluation.frame > evaluation.frame):
                                # A new *frame* lead, not merely a better
                                # position or velocity tie-break, is what
                                # makes downstream inputs late.
                                preceding = stage_checkpoints[index]
                                references = tuple(dict.fromkeys(
                                    r for r in (preceding, branch, current, input_seed)
                                    if r is not None))
                                next_section_retimes[index + 1] = (
                                    normalized, evaluation.frame, references)
                            stage_best[index] = rank
                            stage_best_evaluation[index] = evaluation
                            exported = stage_export(normalized, index)
                            stage_checkpoints[index] = exported
                            stage_checkpoint_evals[index] = evaluation
                            stage_checkpoint_origin[index] = "this run"
                            stage_checkpoint_lineage[index] = dict(parent_lineage)
                            stage_checkpoint_sources[index] = source_detail
                            seed_ancestry[normalized] = dict(parent_lineage)
                            seed_ancestry[exported] = dict(parent_lineage)
                            temp_gains += 1
                            if stage_best_callback:
                                stage_best_callback(stage.name, exported)
                            publish_stage_provenance(index)
                            if progress and not is_final_gain and not single_input_seed:
                                label = ("first feasible" if old_stage_rank is None
                                         else "new stage best")
                                temporary_tag = ("temporary:dead-end" if stage.dead_end
                                                 else "temporary")
                                progress(f"[auto:user-splice:{temporary_tag}] "
                                         f"round {round_no+1} stage {index+1}/{len(stages)} "
                                         f"{stage.name!r}: {label}; "
                                         f"{_stage_improvement_text(stage.goal, old_evaluation, evaluation, level=level)}"
                                         f"{reported_savings(index, evaluation, normalized)}")
                    if is_final_gain:
                        candidate_rank, completed_frames = candidate_final
                        # Compare final best vs final best. old_evaluation
                        # belongs to the *stage checkpoint*, which may be a
                        # different, incomplete route with a better x/frame.
                        previous_best_rank = best_rank
                        previous_best_output = best_output
                        previous_final = (
                            original_endpoints[index].evaluate(
                                _materialise_splice_tail(previous_best_output, len(current)-1))
                            if previous_best_rank is not None else None)
                        previous_savings = (_stage_savings_text(
                            stage.goal, evaluation, previous_final, "previous best run")
                            if progress else "")
                        current = normalized
                        # The stage checkpoint/frontier goes through the
                        # Shift cleaner, but this separate final/provisional
                        # replay is written directly by the standalone writer.
                        # Canonicalise the accepted body as well, never inside
                        # the proposal evaluation loop or beyond this goal.
                        best_output = canonical_stage_input(completed_frames, index)
                        if completed_frames == normalized:
                            current = best_output
                            if current != normalized:
                                seed_ancestry.setdefault(current, dict(parent_lineage))
                        best_rank = candidate_rank
                        improvements += 1
                        improved = True
                        if best_callback:
                            best_callback(best_output)
                        # A completion found at this stage may already have
                        # reached the goals of subsequent named splices. Save
                        # those gains now, before their searches start.
                        promote_completed_checkpoints(
                            best_output, from_index=index + 1)
                        if progress:
                            new_finish = reported_completion_frame(best_output, candidate_rank)
                            if previous_best_rank is not None:
                                old_finish = reported_completion_frame(
                                    previous_best_output, previous_best_rank)
                                completed_text = f"verified game completion frame: {old_finish} -> {new_finish}"
                            else:
                                completed_text = (f"verified game completion frame: {new_finish} "
                                                  "(no previous eligible result)")
                            if not require_complete:
                                completed_text = (
                                    "checkpoint-ranked save (full-run completion not required); "
                                    + completed_text)
                            if require_complete and previous_best_rank is not None:
                                # The final rank contains centre distances.
                                # Use each actual completed door's collision
                                # edge gap in output, even for a non-exit goal.
                                # Re-evaluate only accepted, logged winners.
                                old_gap = pre_finish_exit_edge_distance_text(
                                    level, evaluate_replay_with_sentinel(level, previous_best_output))
                                new_gap = pre_finish_exit_edge_distance_text(
                                    level, evaluate_replay_with_sentinel(level, best_output))
                                completed_text += (
                                    f"; verified pre-finish exit distance "
                                    f"{old_gap} -> {new_gap} px")
                            # Standalone Hybrid may save a better *completed*
                            # replay while a stronger stage checkpoint is
                            # still the absolute best. Mark this line itself,
                            # so the CLI need not infer color from earlier
                            # events that may not have been printed.
                            stage_status = (
                                "; new absolute stage best" if absolute_stage_gain else
                                "; absolute stage best unchanged"
                            ) if single_input_seed else ""
                            progress(f"[auto:user-splice] improved verified final replay "
                                     f"({stage.name}); {completed_text}; "
                                     f"{'final-goal' if index == len(stages)-1 else 'stage-goal'} comparison "
                                     f"({'informational' if require_complete else 'checkpoint ranking'}): "
                                     f"{_stage_improvement_text(stage.goal, previous_final, evaluation, level=level)}; "
                                     f"{_stage_savings_text(stage.goal, evaluation, input_stage_evals[index], 'input run')}; "
                                     f"{previous_savings}{stage_status}; saved")

                last_live_accept = float("-inf")
                def live_candidate(candidate: tuple[InputFrame, ...], frame: int) -> None:
                    nonlocal last_live_accept
                    now = time.monotonic()
                    if not stage_config.live_save_best and stage_config.workers > 1 and now - last_live_accept < 30.0:
                        return
                    last_live_accept = now
                    accept_stage_candidate(candidate)

                def save_phase(state: dict[str, object]) -> None:
                    if save_resume_state is None:
                        return
                    envelope = {"version": 1,
                                "level_sha256": hashlib.sha256(level.source_level_string.encode()).hexdigest(),
                                "source_sha256": hashlib.sha256(encode_complex_replay(source).encode()).hexdigest(),
                                "stages": [item.name for item in stages],
                                "stage_settings": [repr(item) for item in stages],
                                "config": repr(config), "from_best": from_best,
                                "start_from_stage_bests": start_from_stage_bests,
                                "use_current_run": use_current_run,
                                "single_input_seed": single_input_seed,
                                **({"seed_from_saved_final": False} if not seed_from_saved_final else {}),
                                "reference_sha256": hashlib.sha256(encode_complex_replay(reference).encode()).hexdigest() if reference is not None else None,
                                "merge_stage_bests": merge_stage_bests,
                                "start_at": start_at, "stop_at": stop_at,
                **({"start_first_round_only": True} if start_first_round_only else {}),
                                "round_no": round_no, "stage_index": index,
                                "stage": stage.name,
                                "branch": encode_complex_replay(branch),
                                "phase": state}
                    save_resume_state(envelope)

                def report_backend(message: str) -> None:
                    if progress is None:
                        return
                    if message.startswith("baseline:"):
                        # Match standalone endpoint-Auto's baseline category.
                        progress(f"[auto:baseline] {stage.name!r}: "
                                 f"{message[len('baseline:'):].strip()}")
                    elif message.startswith("["):
                        # Local population and scheduler diagnostics already
                        # carry their own mode tag; preserve that normal text.
                        progress(message)
                    else:
                        progress(f"[auto:parallel] {stage.name!r}: {message}")

                # A selected Auto/Local/Hybrid stage should display the same
                # frame/position/round information as its underlying search,
                # alongside the saved-splice checkpoint messages.
                selected_progress = (report_backend if show_backend_progress and progress
                                     else progress)
                details = ({"backend_progress": True} if show_backend_progress and progress
                           else {})
                resuming_this_seed = (active_phase is not None and
                                      index == stage_begin and seed_index == 1)
                # A source checkpoint can contain only the inputs through a
                # previous goal. Never send that shorter replay to Auto/Local
                # with a later target: its implicit idle tail must be present.
                search_branch = _materialise_splice_tail(
                    branch, stage.goal.target_frame)
                seed_started = time.monotonic()
                seed_updates_before = temp_gains
                seed_diagnostics: dict[str, int] = {}
                if (stage_config.search_backend not in
                        ("hybrid", "hybrid-restart", "hybrid-local-control") and
                        (stage_config.splice_stagnation_rounds or
                         stage_config.splice_auto_stagnation_rounds or
                         stage_config.splice_local_stagnation_rounds)):
                    def admissible_rank(candidate, at=index):
                        # The Auto/Local leader must use the same acceptance
                        # rule as standalone Auto: this named goal only.
                        evaluation = original_endpoints[at].evaluate(candidate)
                        return evaluation.objective_key if evaluation.feasible else None
                    found, used, calls = _search_stage(
                        stage_levels[index], search_branch, stage, stage_config, rng,
                        stage_rank=admissible_rank, progress=selected_progress,
                        candidate_callback=live_candidate,
                        diagnostics=seed_diagnostics, **details,
                        **({"resume_phase": active_phase["phase"] if resuming_this_seed else None,
                            "phase_started": save_phase,
                            "backend_checkpoint_path":
                                (lambda backend, name=stage.name:
                                 backend_checkpoint_path(name, backend))}
                           if save_resume_state is not None and backend_checkpoint_path is not None
                           else {}))
                else:
                    found, used, calls = _search_stage(
                        stage_levels[index], search_branch, stage, stage_config, rng,
                        candidate_callback=live_candidate,
                        diagnostics=seed_diagnostics,
                        **({"progress": selected_progress, **details}
                           if show_backend_progress and progress else {}))
                if save_resume_state is not None:
                    save_resume_state(None)
                active_phase = None
                attempts += calls
                evaluations += used
                # Do not silently manufacture a successful result by adding
                # the input to a cycle that returned only worse/dead proposals.
                returned = found if vvfast else (*found, (search_branch, stage.goal.target_frame))
                for candidate, _ in returned:
                    accept_stage_candidate(candidate)
                if progress:
                    hybrid = stage_config.search_backend in (
                        "hybrid", "hybrid-restart", "hybrid-local-control")
                    cycles = seed_diagnostics.get("cycles")
                    cycle_info = (
                        f"{cycles}/{stage_config.hybrid_cycles}" if hybrid and cycles is not None
                        else str(cycles) if cycles is not None else "unavailable")
                    dead = seed_diagnostics.get("prefix_dead", 0)
                    short = seed_diagnostics.get("short_seed", 0)
                    unexplained = seed_diagnostics.get("zero_evaluation_calls", 0)
                    exits = dead + short
                    reasons = ", ".join(
                        part for part in (
                            f"prefix died {dead}" if dead else "",
                            f"seed too short {short}" if short else "") if part)
                    progress(
                        f"[auto:user-splice:seed] round {round_no+1}/{config.rounds or chr(8734)} "
                        f"stage {index+1}/{len(stages)} {stage.name!r} "
                        f"seed {seed_index}/{planned_seeds} [{source_detail}]: "
                        f"{time.monotonic()-seed_started:.1f}s; cycles {cycle_info}; "
                        f"backend calls {calls}; evaluations {used}; "
                        f"early exits {exits}" + (f" ({reasons})" if reasons else "")
                        + (f"; other zero-eval calls {unexplained}" if unexplained else "")
                        + (f"; cycle stop: {seed_diagnostics['hybrid_stagnation_stop']} stagnant cycles"
                           if seed_diagnostics.get("hybrid_stagnation_stop") else "")
                        + f"; stage-best updates {temp_gains-seed_updates_before}")
            if progress:
                progress(f"[auto:user-splice:stage] round {round_no+1} "
                         f"{stage.name!r}: {attempts - attempts_before_stage} "
                         f"backend search(es), {evaluations - evaluations_before_stage} "
                         f"distinct evaluations, {len(eligible)} eligible replay(s), "
                         f"{temp_gains} stage-best update(s); "
                         f"stage best "
                         f"{_stage_improvement_text(stage.goal, None, stage_best_evaluation[index], level=level) if stage_best_evaluation[index] is not None else 'none'}; "
                         f"{reported_savings(index, stage_best_evaluation[index], restored_stage_frames[index]) if stage_best_evaluation[index] is not None else 'no feasible stage checkpoint'}; "
                         f"{time.monotonic() - stage_started:.1f}s")
            if not eligible:
                if stage_result_callback is not None:
                    stage_result_callback(stage.name, None)
                if vvfast:
                    unfulfilled.append(stage.name)
                    if progress:
                        reason = ("no feasible cycle result" if vvfast_rejected_best is None else
                                  "best cycle result is worse; " + _stage_savings_text(
                                      stage.goal, vvfast_rejected_best, vvfast_baseline,
                                      "carried input"))
                        progress(f"[auto:vvfast:stop] {stage.name!r}: {reason}; "
                                 "stopping forward pass")
                    break
                # A temporarily infeasible intermediate checkpoint must not
                # silently abort the remaining named stages. Later edits may
                # recover it, and the unchanged (possibly completed) source
                # remains a useful seed for an independently searched final
                # stage. Keep the two-back branches rather than discarding
                # them on a failed waypoint. Crucially, final_rank STILL
                # requires every named goal and canonical completion: these
                # fallbacks are search seeds, not accepted results.
                unfulfilled.append(stage.name)
                fallback_candidates = ((current, *branches) if use_current_run
                                       else tuple(branches))
                fallbacks = list(dict.fromkeys(fallback_candidates))[:max(2, config.frontier)]
                if progress:
                    progress(f"[auto:user-splice] stage {index+1}/{len(stages)} "
                             f"{stage.name!r}: no candidate met its own goal; "
                             f"continuing with {len(fallbacks)} fallback seed(s) "
                             "(completed replay verification remains strict)")
                history = [fallbacks, *history][:max_stage_lookback]
                history_origins = [index, *history_origins][:max_stage_lookback]
                continue
            ordered = sorted(eligible.items(), key=lambda item: item[1])
            # Keep distinct earlier-stage frontiers independent of whether a
            # more recent stage wins its own intermediate ranking.
            selected = list(dict.fromkeys(
                canonical_stage_input(candidate, index)
                for candidate, _ in ordered[:max(1, config.frontier)]
            ))
            if vvfast:
                # A tie is safe, but should not replace the input with an
                # unrelated equal-scoring control sequence.
                winner = (canonical_stage_input(vvfast_seed, index)
                          if vvfast_baseline.feasible and
                          ordered[0][1] == vvfast_baseline.objective_key else selected[0])
                vvfast_seed = winner
                selected = [winner]
                if session_best_callback is not None:
                    session_best_callback(stage.name, stage_export(winner, index))
                if progress:
                    score = original_endpoints[index].evaluate(winner)
                    progress(f"[auto:vvfast] {stage.name!r}: "
                             f"{_stage_improvement_text(stage.goal, vvfast_baseline if vvfast_baseline.feasible else None, score, level=level)}; "
                             f"{_stage_savings_text(stage.goal, score, vvfast_baseline if vvfast_baseline.feasible else None, 'carried input')}; "
                             + ("pass complete" if index == last_stage else
                                "continuing with this replay"))
            elites[index] = selected
            for selected_candidate in selected:
                score = stage_checkpoint_evals[index]
                winner = stage_checkpoints[index]
                if score is None or winner is None:
                    continue
                if (_replay_control_prefix(selected_candidate, score.frame) ==
                        _replay_control_prefix(winner, score.frame)):
                    descendants = dict(seed_ancestry.get(selected_candidate, {}))
                    descendants.update(stage_checkpoint_lineage[index])
                    descendants[stage.name] = _checkpoint_prefix_id(winner, score.frame)
                    seed_ancestry[selected_candidate] = descendants
            if stage_result_callback is not None:
                stage_result_callback(stage.name, stage_export(selected[0], index))
            publish_frontier(index, [candidate for candidate, _ in ordered])
            history = [selected] if vvfast else [selected, *history][:max_stage_lookback]
            history_origins = [index] if vvfast else [index, *history_origins][:max_stage_lookback]
            if reference is not None and selected:
                # Use the best eligible checkpoint at this stage as a prefix;
                # the reference supplies a known completed route suffix.
                accept_merged_completion(selected[0], stage.end, stage.name)
        stagnant = 0 if improved else stagnant + 1
        if progress:
            progress(f"[auto:user-splice] round {round_no+1} complete in "
                     f"{time.monotonic()-begun:.1f}s; {evaluations} evaluations; "
                     f"{improvements} saved improvement(s); stagnant {stagnant}"
                     + (f"; unmet checkpoints: {', '.join(unfulfilled)}"
                        if unfulfilled else ""))
        report_checkpoint_summary(f"after round {round_no+1}")
        stopping = bool(config.stagnation_rounds and stagnant >= config.stagnation_rounds)
        # A complete outer round is not committed until its inter-round Auto
        # pass finishes. Interrupted Auto must not cause the next start to skip
        # this round's global search.
        if (between_rounds is not None and not stopping and
                (config.rounds == 0 or round_no + 1 < config.rounds)):
            candidate = between_rounds(round_no + 1,
                best_output if require_complete and best_rank is not None else None)
            if candidate is not None:
                candidate = tuple(editable_frames(candidate))
                verified = evaluate_replay_with_sentinel(level, candidate)
                if (verified.valid and verified.finish_tick == len(candidate)):
                    try:
                        verify_trimmed_replay(level, candidate)
                    except ValueError:
                        pass
                    else:
                        # Promote Auto's completed winner into the next splice
                        # round, not just into the on-disk best result.
                        old_completion_policy = require_complete
                        require_complete = True
                        result_rank = final_rank(_materialise_splice_tail(
                            candidate, len(current) - 1))
                        if result_rank is None:
                            # For example, a source-control requirement can
                            # reject a physically completed Auto candidate.
                            # It must not change the campaign ranking policy.
                            require_complete = old_completion_policy
                        else:
                            if not old_completion_policy:
                                previous = final_rank(_materialise_splice_tail(
                                    best_output, len(current) - 1))
                                best_rank = previous[0] if previous is not None else None
                            if record_improves(result_rank[0], best_rank):
                                best_rank, best_output = result_rank
                                current = _materialise_splice_tail(candidate, len(current)-1)
                                propagation_seed = current
                                improvements += 1
                                stagnant = 0  # Global Auto also improved the completed run.
                                promote_completed_checkpoints(best_output,
                                                              origin="inter-round Auto")
        if save_outer_round is not None:
            save_outer_round(round_no + 1)
        if stopping:
            break
    if save_outer_round is not None:
        save_outer_round(None)
    propagation_gain = has_propagation_gain(archived_stage_keys)
    if merge_stage_bests:
        # Keep full-route and explicit merge behaviour unchanged. A selected
        # single-stage search need not repeat the merge/repair sweep when
        # neither its named records nor a verified completion got better.
        if (not final_merge_requires_gain or
                has_propagation_gain(final_merge_keys, final_merge_improvements)):
            run_saved_merge_pass("final", repair=merge_repair_at_end)
        elif progress:
            progress("[auto:user-splice:merge:final] skipped "
                     "(no new feasible checkpoint or improved saved record)")
    report_checkpoint_summary("final")
    return UserSpliceResult(best_output, improvements, attempts, evaluations,
                            propagation_gain=propagation_gain)
