"""Reference-guided Auto search for Local's shared endpoint goals.

This is deliberately separate from completed-route Auto: checkpoint goals may
become feasible even when the remaining replay dies or never exits. It reuses
Local's exact native endpoint evaluator and Auto's structural mutation tools,
without pretending that a partial replay can enter the completion-only splice
and repair coordinator.
"""
from __future__ import annotations

from dataclasses import dataclass, replace, field, asdict
import itertools
import json
import os
import hashlib
import tempfile
from pathlib import Path
import math
from bisect import insort
import random
import time
from collections.abc import Callable, Sequence

from nv14_auto import (NEUTRAL_INPUT, evaluate_replay_with_sentinel, mutate_jump_pulse,
                       pre_finish_exit_edge_distance)
from nv14_endpoint import EndpointEvaluation, EndpointEvaluator, EndpointGoal, verify_endpoint
from nv14_engine import APP_TILE_SCALE, OBJTYPE_EXIT, InputFrame, Level
from nv14_population import (
    PopulationCandidate, _mutate as _population_mutate,
    _select_population as _select_population,
    _select_population_from_ranked,
    _rank as _population_rank,
)
from nv14_search import ALL_INPUT_CHOICES
from nv14_route_mutations import parse_operators, operators as route_operators, propose as route_propose
from nv14_native import require_native
from nv14_replay import (
    RetimeMutation, apply_single_transition_retime, apply_suffix_retime,
    editable_frames, input_transition_frames, encode_complex_replay, decode_complex_replay,
)


@dataclass(frozen=True, slots=True)
class AutoEndpointConfig:
    iterations: int = 5000
    beam_width: int = 32
    max_retime: int = 3
    seed: int = 0
    range_start: int = 0
    range_end: int | None = None
    mutation_span: int = 24
    route_mutations: str | tuple[str, ...] = "low"  # low/medium/high or explicit operator names
    completion_policy: str = "checkpoint"
    repair_steps: int = 32
    repair_lookback: int = 40
    auto_mutation_share: float = 0.5
    # Interleave the original Hybrid beam with persistent Local population search.
    progressive_refinement: bool = True
    refinement_share: float = 0.25
    adaptive_refinement: bool = True
    refinement_cycle: int = 128
    refinement_polish: bool = True
    refinement_chain_steps: int = 32
    # Supplemental sharing does not replace or consume original proposals.
    shared_refinement_proposals: int = 0
    performance_stats: bool = False

    def __post_init__(self) -> None:
        if self.iterations < 0 or self.beam_width < 1:
            raise ValueError("iterations must be non-negative and beam width positive")
        if not 1 <= self.max_retime <= 3:
            raise ValueError("max-retime must be between 1 and 3")
        if self.range_start < 0 or self.range_end is not None and self.range_end < self.range_start:
            raise ValueError("invalid editable range")
        if self.mutation_span < 1:
            raise ValueError("mutation-span must be positive")
        object.__setattr__(self, "route_mutations", parse_operators(self.route_mutations))
        if self.completion_policy not in ("checkpoint", "complete"):
            raise ValueError("completion-policy must be checkpoint or complete")
        if type(self.repair_steps) is not int or self.repair_steps < 0:
            raise ValueError("endpoint repair-steps must be nonnegative")
        if type(self.repair_lookback) is not int or self.repair_lookback < 1:
            raise ValueError("endpoint repair-lookback must be positive")
        if not math.isfinite(self.auto_mutation_share) or not 0 <= self.auto_mutation_share <= 1:
            raise ValueError("endpoint auto-mutation-share must be between 0 and 1")
        if (type(self.progressive_refinement) is not bool
                or type(self.adaptive_refinement) is not bool
                or type(self.refinement_polish) is not bool):
            raise ValueError("progressive/adaptive/polish refinement must be booleans")
        if not math.isfinite(self.refinement_share) or not 0 <= self.refinement_share <= 1:
            raise ValueError("refinement-share must be between 0 and 1")
        if type(self.refinement_cycle) is not int or self.refinement_cycle < 2:
            raise ValueError("refinement-cycle must be an integer of at least 2")
        if type(self.refinement_chain_steps) is not int or self.refinement_chain_steps < 0:
            raise ValueError("refinement-chain-steps must be a nonnegative integer")
        if type(self.shared_refinement_proposals) is not int or self.shared_refinement_proposals < 0:
            raise ValueError("shared-refinement-proposals must be nonnegative")
        if type(self.performance_stats) is not bool:
            raise ValueError("performance-stats must be a boolean")


@dataclass(frozen=True, slots=True)
class AutoEndpointCandidate:
    frames: tuple[InputFrame, ...]
    evaluation: EndpointEvaluation
    complete: bool = False
    # Cache only *held-button* identity, not trigger metadata. This preserves
    # the previous Auto deduplication/tie-break semantics.
    identity: bytes | None = field(default=None, compare=False)
    edits: int | None = field(default=None, compare=False)
    native_key: bytes | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class _EndpointWorkerProgress:
    """Small heartbeat; no native objects or replay data cross processes."""
    worker_index: int
    proposals: int
    evaluations: int
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class _EndpointWorkerStats:
    worker_index: int
    proposals: int
    distinct: int
    duplicates: int
    single_frame_packs: int
    beam_rejections: int
    local_rejections: int
    evaluation_seconds: float
    packing_seconds: float
    mutation_seconds: float
    population_seconds: float
    total_seconds: float


def endpoint_exit_edge_distance(
    level: Level, goal: EndpointGoal, evaluation: EndpointEvaluation,
) -> float | None:
    """Signed player-edge to exit-door-edge gap at the evaluated endpoint.

    Only report this for explicit exit-door objectives (for example,
    ``target-object=exit:0``). A partial endpoint uses its evaluated player
    position; other objective types have no door-distance display.
    Never affect scoring.
    """
    if not math.isfinite(evaluation.x) or not math.isfinite(evaluation.y):
        return None
    doors = [spec.params[:2] for spec in level.all_specs
             if spec.obj_type == OBJTYPE_EXIT and len(spec.params) >= 4]
    if not doors:
        return None

    requested: set[int] = set()
    if goal.target is not None:
        requested = {item.type_index for item in goal.target.targets
                     if item.obj_type == OBJTYPE_EXIT and item.anchor == "door"
                     and item.type_index is not None}
    elif goal.interaction_target is not None:
        from nv14_objectives import INTERACTION_EXIT_DOOR
        requested = {atom.type_index for atom in goal.interaction_target.alternatives
                     if atom.kind == INTERACTION_EXIT_DOOR}
    # Do not report distance to an arbitrary nearby exit for ordinary splice
    # goals such as max-x, target-point or switch/contact objectives.
    if not requested:
        return None
    indexes = sorted(requested)
    indexes = [index for index in indexes if 0 <= index < len(doors)]
    if not indexes:
        return None

    # Exit-interaction scoring can already have the exact pre-exit centre gap,
    # avoiding a costly second replay and matching full-run Auto precisely.
    if (evaluation.pre_finish_exit_distance is not None
            and math.isfinite(evaluation.pre_finish_exit_distance)
            and evaluation.completed_exit_index in indexes):
        return pre_finish_exit_edge_distance(level, evaluation)
    centre_distance = min(math.hypot(
        evaluation.x - float(doors[index][0]),
        evaluation.y - float(doors[index][1]),
    ) for index in indexes)
    return centre_distance - level.player.r - APP_TILE_SCALE


# The native endpoint key also records jump-trigger metadata. Historically
# Auto's identity and tie-break intentionally considered *only held buttons*.
# Translating the packed key in C retains that exact identity, while allowing
# the full native key to be passed straight to EndpointEvaluator._evaluate_packed.
_HELD_BUTTONS = bytes(i & 7 for i in range(256))


def _packed_keys(frames: tuple[InputFrame, ...]) -> tuple[bytes, bytes]:
    packed = require_native().population_input_key(frames)[0]
    return packed, packed.translate(_HELD_BUTTONS)


def _key(frames: Sequence[InputFrame]) -> bytes:
    return _packed_keys(tuple(frames))[1]


def _input_code(frame: InputFrame) -> int:
    """Same lossless five-bit format as native population_input_key."""
    trigger = frame.jump_trigger
    return (int(bool(frame.left)) | (int(bool(frame.right)) << 1)
            | (int(bool(frame.jump)) << 2)
            | (16 if trigger is None else int(bool(trigger)) << 3))


def _rank(candidate: AutoEndpointCandidate, source_key: bytes) -> tuple:
    result = candidate.evaluation
    identity = candidate.identity if candidate.identity is not None else _key(candidate.frames)
    changed = (candidate.edits if candidate.edits is not None else
               sum(a != b for a, b in zip(identity, source_key)))
    if candidate.complete or result.feasible:
        return (0, *result.objective_key, changed, identity)
    return (1, result.progress_key, changed, identity)


def _proposal(
    parent: tuple[InputFrame, ...], *, rng: random.Random,
    config: AutoEndpointConfig, start: int, end: int,
    donor: tuple[InputFrame, ...] | None,
) -> tuple[InputFrame, ...]:
    """Auto-style transitions, suffix timing, jump pulses and section splices.

    Never mutate outside the inclusive range; no fixed-frame length changes.
    Invalid structural moves fall back to a small directional/jump edit.
    """
    result = list(parent)
    mutation = rng.randrange(7)
    if mutation in (0, 1):
        transitions = [i for i in input_transition_frames(parent)
                       if start <= i <= end]
        if transitions:
            seam = rng.choice(transitions)
            delta = rng.choice((-1, 1, -2, 2, -3, 3))
            if abs(delta) <= config.max_retime:
                try:
                    spec = RetimeMutation(seam, delta)
                    changed = (apply_single_transition_retime(parent, spec)
                               if mutation == 0 else apply_suffix_retime(parent, spec))
                    if all(parent[i] == changed[i] for i in range(start)) and all(
                        parent[i] == changed[i] for i in range(end + 1, len(parent))
                    ):
                        return tuple(changed)
                except ValueError:
                    pass
    if mutation == 2:
        pulses = []
        pressed = False
        for index, frame in enumerate(parent):
            if frame.jump and not pressed:
                pulses.append(index)
            pressed = frame.jump
        pulses = [index for index in pulses if start <= index <= end]
        if pulses:
            selected = rng.choice(pulses)
            full_pulses = []
            pressed = False
            for index, frame in enumerate(parent):
                if frame.jump and not pressed:
                    full_pulses.append(index)
                pressed = frame.jump
            try:
                moved = mutate_jump_pulse(
                    parent + (NEUTRAL_INPUT,), full_pulses.index(selected),
                    start_delta=rng.choice((-2, -1, 1, 2)),
                )[:-1]
                if all(parent[i] == moved[i] for i in range(start)) and all(
                    parent[i] == moved[i] for i in range(end + 1, len(parent))
                ):
                    return moved
            except ValueError:
                pass
    if mutation == 3 and donor is not None and end - start >= 2:
        left = rng.randint(start, end - 1)
        right = min(end + 1, left + rng.randint(1, config.mutation_span))
        result[left:right] = donor[left:right]
    elif mutation in (4, 5):
        left = rng.randint(start, end)
        right = min(end + 1, left + rng.randint(1, config.mutation_span))
        direction = rng.choice((-1, 0, 1))
        for index in range(left, right):
            f = result[index]
            result[index] = InputFrame(direction < 0, direction > 0, f.jump, None)
    else:
        index = rng.randint(start, end)
        f = result[index]
        if rng.randrange(2):
            result[index] = InputFrame(f.left, f.right, not f.jump, None)
        else:
            direction = rng.choice((-1, 0, 1))
            result[index] = InputFrame(direction < 0, direction > 0, f.jump, None)
    return tuple(result)


def _hybrid_proposal(
    parent: AutoEndpointCandidate, donor: AutoEndpointCandidate, *,
    rng: random.Random, config: AutoEndpointConfig, start: int, end: int,
    level: Level | None = None,
) -> tuple[tuple[InputFrame, ...], int]:
    """Mix Auto retiming/jump macros with Local's richer pulse/jump/crossover ops.

    Both operators preserve the immutable replay prefix/suffix and do not
    require a completed level. Using Local's actual mutation implementation
    prevents the endpoint path from drifting into a weaker copy of its tools.
    """
    # Dedicate a bounded *fraction* of existing Auto proposals to structurally
    # different routes; no additional native evaluations are allocated. Failed
    # structural attempts fall through to the established Hybrid path.
    available = route_operators(config.route_mutations)
    share = (0.10 if config.route_mutations == "low" else
             0.20 if config.route_mutations == "medium" else
             0.30 if config.route_mutations == "high" else 0.20)
    if available and rng.random() < share:
        name = rng.choice(available)
        broad = route_propose(name, parent.frames, rng=rng, start=start, end=end,
                              donor=donor.frames, level=level)
        if broad is not None:
            first_changed = next(i for i in range(start, end + 1)
                                 if broad[i] != parent.frames[i])
            return broad, first_changed
    # Preserve the original Auto/Local 50/50 mix for ordinary proposals.
    use_auto = (bool(rng.randrange(2)) if config.auto_mutation_share == 0.5
                else rng.random() < config.auto_mutation_share)
    if use_auto:
        frames = _proposal(parent.frames, rng=rng, config=config,
                           start=start, end=end, donor=donor.frames)
        changes = [i for i in range(start, end + 1)
                   if frames[i] != parent.frames[i]]
        return frames, (changes[0] if changes else rng.randint(start, end))
    first = PopulationCandidate(parent.frames, parent.evaluation)
    second = PopulationCandidate(donor.frames, donor.evaluation)
    frames, _label, anchor = _population_mutate(
        first, second, ((start, end),), tuple(range(start, end + 1)),
        rng, config.mutation_span,
    )
    return frames, anchor


@dataclass(frozen=True, slots=True, order=True)
class _RankedEndpointCandidate:
    """Immutable beam record: expensive input identity/rank are computed once."""
    rank: tuple
    identity: bytes = field(compare=False)
    candidate: AutoEndpointCandidate = field(compare=False)


def _ranked_candidate(
    candidate: AutoEndpointCandidate, source_key: bytes,
    identity: bytes | None = None,
) -> _RankedEndpointCandidate:
    if identity is None:
        identity = candidate.identity if candidate.identity is not None else _key(candidate.frames)
    changed = (candidate.edits if candidate.edits is not None else
               sum(a != b for a, b in zip(identity, source_key)))
    result = candidate.evaluation
    if candidate.complete or result.feasible:
        rank = (0, *result.objective_key, changed, identity)
    else:
        rank = (1, result.progress_key, changed, identity)
    return _RankedEndpointCandidate(rank, identity, candidate)


def _select_ranked_endpoint_beam(
    entries: Sequence[_RankedEndpointCandidate], size: int,
) -> list[_RankedEndpointCandidate]:
    """Original niche/reserve policy operating on pre-ranked, ordered entries.

    ``entries`` is already sorted by immutable rank.  In contrast to the old
    selector, this does not re-encode or re-rank the 16-128 survivors on every
    search proposal; only the newly inserted candidate requires that work.
    """
    if len(entries) <= size:
        return list(entries)
    feasible = [entry for entry in entries if entry.candidate.evaluation.feasible]
    infeasible = [entry for entry in entries if not entry.candidate.evaluation.feasible]
    reserve = min(len(infeasible), max(1, size // 4), size - 1) if feasible else size
    target_valid = size - reserve if feasible else 0
    selected: list[_RankedEndpointCandidate] = []
    used: set[bytes] = set()

    def add_from(group: list[_RankedEndpointCandidate], limit: int) -> None:
        if not limit:
            return
        niches: set[tuple] = set()
        chosen: list[_RankedEndpointCandidate] = []
        for entry in group[:max(1, limit // 4)]:
            if entry.identity not in used:
                chosen.append(entry)
                used.add(entry.identity)
                niches.add(entry.candidate.evaluation.niche_key)
        for entry in group:
            if len(chosen) >= limit:
                break
            if entry.identity not in used and entry.candidate.evaluation.niche_key not in niches:
                chosen.append(entry)
                used.add(entry.identity)
                niches.add(entry.candidate.evaluation.niche_key)
        for entry in group:
            if len(chosen) >= limit:
                break
            if entry.identity not in used:
                chosen.append(entry)
                used.add(entry.identity)
        selected.extend(chosen)

    add_from(feasible, target_valid)
    add_from(infeasible, reserve)
    for entry in entries:
        if len(selected) >= size:
            break
        if entry.identity not in used:
            selected.append(entry)
            used.add(entry.identity)
    # Sorting a handful of cached tuples is cheap; no replay scan is needed.
    selected.sort()
    return selected


class _EndpointBeam:
    """Bounded, sorted beam with one key and rank calculation per proposal."""

    __slots__ = ("entries", "width", "source_key", "identities")

    def __init__(self, initial: AutoEndpointCandidate, width: int, source_key: bytes):
        first = _ranked_candidate(initial, source_key, source_key)
        self.entries = [first]
        self.width = width
        self.source_key = source_key
        self.identities = {source_key}

    def add(self, candidate: AutoEndpointCandidate, identity: bytes) -> None:
        # In the search, `visited` prevents duplicates. Keep this guard here
        # too so the selection policy never spends capacity on identical paths.
        if identity in self.identities:
            return
        entry = _ranked_candidate(candidate, self.source_key, identity)
        # Exact fast reject for the homogeneous, single-niche case only.
        # A new (feasible or infeasible) class or physical niche MUST still
        # pass through the full diversity selector.
        if (len(self.entries) == self.width and entry >= self.entries[-1]
                and all(e.candidate.evaluation.feasible == candidate.evaluation.feasible
                        and e.candidate.evaluation.niche_key == candidate.evaluation.niche_key
                        for e in self.entries)):
            return
        insort(self.entries, entry)
        if len(self.entries) > self.width:
            self.entries = _select_ranked_endpoint_beam(self.entries, self.width)
            self.identities = {item.identity for item in self.entries}
        else:
            self.identities.add(identity)


def _endpoint_frontier(
    beam: _EndpointBeam, limit: int,
) -> tuple[AutoEndpointCandidate, ...]:
    """Export a small, diverse survivor set for multi-stage route builders.

    Feasible alternatives and live infeasible near-misses are both useful for
    subsequent waypoint searches.  Fatally dead candidates and the original
    baseline are not useful donors.  Ranking, deduplication, and the feasible/infeasible
    reserve are exactly those of the active Hybrid beam.
    """
    if limit <= 0:
        return ()
    eligible = [entry for entry in beam.entries
                if entry.identity != beam.source_key
                and (entry.candidate.evaluation.feasible or not entry.candidate.evaluation.dead)]
    return tuple(entry.candidate for entry in
                 _select_ranked_endpoint_beam(eligible, min(limit, beam.width)))


def _select_endpoint_beam(
    candidates: Sequence[AutoEndpointCandidate], size: int, source_key: bytes,
) -> list[AutoEndpointCandidate]:
    """Stateless compatibility selector; retained for tests and comparison.

    Search uses ``_EndpointBeam`` to avoid re-ranking previously seen entries.
    """
    unique = {_key(candidate.frames): candidate for candidate in candidates}
    entries = sorted(_ranked_candidate(candidate, source_key, identity)
                     for identity, candidate in unique.items())
    return [entry.candidate for entry in _select_ranked_endpoint_beam(entries, size)]


def _repair_frame_candidates(
    frames: Sequence[InputFrame], source: Sequence[InputFrame],
    goal: EndpointGoal, candidate: AutoEndpointCandidate, *, anchor: int,
    start: int, end: int, lookback: int, rng: random.Random,
) -> list[int]:
    """Prioritise the mutation, failure, jump windows and reference transitions.

    A required event might be many frames before the target; only looking at
    the last 32 frames silently prevents repairing that event.
    """
    centers = [anchor]
    endpoint = candidate.evaluation
    if endpoint.terminal_dead and start <= endpoint.terminal_frame <= end:
        centers.insert(0, endpoint.terminal_frame)
    if endpoint.missing_jump or endpoint.missing_jump_indices:
        for requirement in goal.required_jumps:
            centers.extend((requirement.frames[0], requirement.frames[1]))
        if goal.require_jump_frames is not None:
            centers.extend(goal.require_jump_frames)
    centers.append(min(end, max(start, endpoint.frame)))
    # Prefer nearby changed frames and places where the known source changes
    # input. Repair can undo damage and restore a required route-control event.
    centers = [min(end, max(start, c)) for c in centers]
    seen: set[int] = set()
    positions: list[int] = []
    for center in centers:
        bounds = range(max(start, center - lookback), min(end, center + 4) + 1)
        local = [i for i in bounds if frames[i] != source[i]
                 or (i > start and source[i] != source[i - 1])]
        local += [i for i in bounds if i not in local]
        for index in local:
            if index not in seen:
                positions.append(index)
                seen.add(index)
    # Prevent a fixed seed from inspecting precisely the same distant frames.
    distant = [i for i in range(start, end + 1) if i not in seen]
    rng.shuffle(distant)
    positions.extend(distant)
    return positions


def _endpoint_repair(
    candidate: AutoEndpointCandidate, parent: AutoEndpointCandidate,
    source: tuple[InputFrame, ...], goal: EndpointGoal,
    *, anchor: int, start: int, end: int, config: AutoEndpointConfig,
    rng: random.Random, consider: Callable[[tuple[InputFrame, ...]], AutoEndpointCandidate | None],
    budget: int,
) -> None:
    """Bounded, goal-scored local continuation/interaction repair.

    Every trial uses EndpointEvaluator, which enforces switch identities,
    required jumps and checkpoint constraints. No completion-only Auto splice
    state is reused. Repair trials consume the *same* search budget as macros.
    """
    if budget <= 0:
        return
    positions = _repair_frame_candidates(candidate.frames, source, goal, candidate,
                                         anchor=anchor, start=start, end=end,
                                         lookback=config.repair_lookback, rng=rng)
    repaired = candidate
    used = 0
    source_key = _key(source)
    for index in positions:
        if used >= budget:
            break
        # Try source restoration and parent restoration first: switch-safe
        # repair often consists of reintroducing one skipped reference input.
        choices = [source[index], parent.frames[index]]
        pool = list(ALL_INPUT_CHOICES)
        rng.shuffle(pool)
        choices += pool
        keys: set[tuple] = set()
        for choice in choices:
            if used >= budget:
                break
            buttons = (choice.left, choice.right, choice.jump, choice.jump_trigger)
            if buttons in keys or choice == repaired.frames[index]:
                continue
            keys.add(buttons)
            frames = list(repaired.frames)
            frames[index] = choice
            used += 1
            outcome = consider(tuple(frames))
            if outcome is not None and _rank(outcome, source_key) < _rank(repaired, source_key):
                repaired = outcome
                # One repair may enable a previously missed interaction; allow
                # follow-up changes at other frames, not just single-bit fixes.

def _next_refinement_share(
    share: float, local_gains: int, local_used: int,
    auto_gains: int, auto_used: int,
) -> float:
    """Reallocate only after a complete cycle, using verified strict gains."""
    if not local_used or not auto_used:
        return share
    local_rate = local_gains / local_used
    auto_rate = auto_gains / auto_used
    if local_rate > auto_rate:
        return min(0.5, share + 0.05)
    if auto_rate > local_rate:
        return max(0.1, share - 0.05)
    return share



class _SingleFramePolisher:
    """Exhaust the six-input, one-frame neighbourhood of a verified leader.

    Unlike nested endpoint repair, each trial uses exactly one ordinary
    proposal slot. The sweep is reset on a strict new best and not repeated
    after exhaustion. This gives endpoint polishing a small bounded cost
    (at most five variants per editable frame per leader), not a multiplier
    on every macro mutation. A nearby endpoint frame gets first priority.
    """

    __slots__ = ("leader_key", "pending")

    def __init__(self) -> None:
        self.leader_key: bytes | None = None
        self.pending: list[tuple[int, InputFrame]] = []

    def propose_edit(
        self, leader: AutoEndpointCandidate, *, start: int, end: int,
        rng: random.Random,
    ) -> tuple[int, InputFrame] | None:
        identity = leader.identity if leader.identity is not None else _key(leader.frames)
        if identity != self.leader_key:
            self.leader_key = identity
            self.pending = []
            # Editing *after* the measured interaction cannot improve it.
            finish = min(end, leader.evaluation.frame)
            close = list(range(max(start, finish - 31), finish + 1))
            distant = list(range(start, max(start, finish - 31)))
            rng.shuffle(close)
            rng.shuffle(distant)
            # Pop the near-end region first; keep a chance to improve earlier
            # acceleration/turnaround frames before exhausting the leader.
            for index in distant + close:
                original = leader.frames[index]
                alternatives = [choice for choice in ALL_INPUT_CHOICES
                                if (choice.left, choice.right, choice.jump)
                                != (original.left, original.right, original.jump)]
                rng.shuffle(alternatives)
                self.pending.extend((index, choice) for choice in alternatives)
        if not self.pending:
            return None
        return self.pending.pop()

    def propose(self, leader: AutoEndpointCandidate, *, start: int, end: int,
                rng: random.Random) -> tuple[InputFrame, ...] | None:
        edit = self.propose_edit(leader, start=start, end=end, rng=rng)
        if edit is None:
            return None
        index, choice = edit
        frames = list(leader.frames)
        frames[index] = choice
        return tuple(frames)


class _BudgetedLocalChain:
    """Local-style successive repairs, using *existing* Local proposal slots.

    A promising macro mutation seeds a temporary work-in-progress replay.
    Later input probes build on its improving intermediate states instead of
    repeatedly restarting from the global winner. Nothing is evaluated here;
    callers account for each attempt using their normal consider() path.
    """

    __slots__ = ("current", "pending", "remaining")

    def __init__(self) -> None:
        self.current: AutoEndpointCandidate | None = None
        self.pending: list[tuple[int, InputFrame]] = []
        self.remaining = 0

    def seed(
        self, candidate: AutoEndpointCandidate, *, anchor: int,
        start: int, end: int, lookback: int, steps: int,
        rng: random.Random,
    ) -> None:
        if self.remaining or not steps:
            return
        self.current = candidate
        self.remaining = steps
        centre = min(end, max(anchor, candidate.evaluation.frame))
        near_endpoint = range(max(start, centre - lookback), centre + 1)
        near_mutation = range(max(start, anchor - lookback), min(end, anchor) + 1)
        indexes = list(dict.fromkeys((*near_endpoint, *near_mutation)))
        rng.shuffle(indexes)
        self.pending = []
        for index in indexes:
            choices = list(ALL_INPUT_CHOICES)
            rng.shuffle(choices)
            self.pending.extend((index, choice) for choice in choices)
        self.pending.reverse()

    def propose_edit(self) -> tuple[int, InputFrame] | None:
        if self.current is None:
            return None
        while self.remaining and self.pending:
            index, choice = self.pending.pop()
            if self.current.frames[index] == choice:
                continue
            self.remaining -= 1
            return index, choice
        self.current = None
        self.pending.clear()
        self.remaining = 0
        return None

    def propose(self) -> tuple[InputFrame, ...] | None:
        edit = self.propose_edit()
        if edit is None or self.current is None:
            return None
        index, choice = edit
        changed = list(self.current.frames)
        changed[index] = choice
        return tuple(changed)

    def observe(self, candidate: AutoEndpointCandidate | None, source_key: bytes) -> None:
        if (candidate is not None and self.current is not None
                and _rank(candidate, source_key) < _rank(self.current, source_key)):
            self.current = candidate



def _stagnation_refinement_share(share: float, idle_cycles: int) -> float:
    """Gradually favour fine tuning after many *whole* cycles without gains.

    A requested zero share remains zero, and explicit shares above the cap
    are never reduced. No additional proposals are generated.
    """
    if 0 < share < 0.65 and idle_cycles and idle_cycles % 24 == 0:
        return min(0.65, share + 0.05)
    return share

def optimise_auto_endpoint(
    level: Level, source_frames: Sequence[InputFrame], goal: EndpointGoal,
    config: AutoEndpointConfig, *,
    best_callback: Callable[[AutoEndpointCandidate], None] | None = None,
    progress: Callable[[int, int, AutoEndpointCandidate | None], None] | None = None,
    frontier_callback: Callable[[tuple[AutoEndpointCandidate, ...]], None] | None = None,
    frontier_limit: int = 0,
    initial_population: Sequence[AutoEndpointCandidate] = (),
    stats_callback: Callable[[_EndpointWorkerStats], None] | None = None,
) -> tuple[AutoEndpointCandidate, AutoEndpointCandidate | None, int]:
    """Return (baseline, best feasible candidate or None, unique evaluations).

    The evaluator's feasibility and ordered objective keys are *identical* to
    Local population's, including earliest-event history, constraints and
    secondary tie breaks. Partial results are not converted into completed TASes.
    """
    source = tuple(editable_frames(source_frames))
    if goal.target_frame >= len(source):
        raise ValueError("target-frame lies beyond the supplied replay; add input frames")
    end = min(len(source) - 1, goal.target_frame,
              len(source) - 1 if config.range_end is None else config.range_end)
    start = config.range_start
    if start > end:
        raise ValueError("editable range is empty or lies beyond target-frame")
    started_at = time.perf_counter()
    evaluation_seconds = packing_seconds = mutation_seconds = population_seconds = 0.0
    duplicates = single_frame_packs = 0
    beam_rejections = local_rejections = 0
    evaluator = EndpointEvaluator(level, goal, source, prefix_frame=start)
    rng = random.Random(config.seed)
    original_packed, original_key = _packed_keys(source)
    visited = {original_key}
    # Count changed held-button frames with native big-integer bit operations;
    # a byte changes iff at least one of its low three bits differs.  This is
    # equivalent to sum(a != b for ...), but avoids an 805-iteration Python loop
    # for every unique candidate in long replays.
    reference_bits = int.from_bytes(original_key, "little")
    byte_low_bits = int.from_bytes(b"\x01" * len(original_key), "little")

    def edited_frames(identity: bytes) -> int:
        different = int.from_bytes(identity, "little") ^ reference_bits
        return ((different | (different >> 1) | (different >> 2)) & byte_low_bits).bit_count()

    def evaluate_candidate(
        frames: tuple[InputFrame, ...], native_key: bytes, identity: bytes,
        edits: int,
    ) -> AutoEndpointCandidate:
        # Never encode the same inputs twice: the native evaluator accepts the
        # original packed key, while Auto's dedup/rank uses held-button identity.
        evaluation = evaluator._evaluate_packed(native_key, frames)
        complete = False
        if config.completion_policy == "complete" and evaluation.feasible:
            full = evaluate_replay_with_sentinel(level, frames)
            complete = full.valid and full.finish_tick == len(frames)
            if not complete:
                # Incomplete solutions may remain repair/exploration donors, but
                # cannot displace an independently completed result.
                evaluation = replace(evaluation, feasible=False)
        return AutoEndpointCandidate(frames, evaluation, complete, identity, edits, native_key)

    baseline = evaluate_candidate(source, original_packed, original_key, 0)
    beam = _EndpointBeam(baseline, config.beam_width, original_key)
    # Each phase keeps a separate survivor policy. They share one endpoint
    # evaluator and visited set; neither phase runs an additional simulation.
    def as_local(candidate: AutoEndpointCandidate, identity: bytes) -> PopulationCandidate:
        return PopulationCandidate(
            candidate.frames, candidate.evaluation, (),
            candidate.edits if candidate.edits is not None else
            edited_frames(identity), identity,
        )

    local_pool: tuple[PopulationCandidate, ...] = (
        _select_population((as_local(baseline, original_key),), config.beam_width)
        if config.progressive_refinement else ()
    )
    # The selector retains exactly Local's niche/elite rules.  Keep the
    # previously sorted rank records and insert only the new candidate, rather
    # than re-sorting/de-duplicating the whole beam on every evaluation.
    local_ranked: list[tuple[tuple, PopulationCandidate]] = [
        (_population_rank(item), item) for item in local_pool
    ]

    def add_to_pools(candidate: AutoEndpointCandidate, identity: bytes) -> None:
        nonlocal local_pool, beam_rejections, local_rejections, population_seconds
        pop_start = time.perf_counter() if config.performance_stats else 0.0
        old_beam_count = len(beam.entries)
        beam.add(candidate, identity)
        if len(beam.entries) == old_beam_count and identity not in beam.identities:
            beam_rejections += 1
        if config.progressive_refinement:
            item = as_local(candidate, identity)
            rank = _population_rank(item)
            # The full Local selector cannot reject unseen niches cheaply.
            # When every retained candidate is in precisely the same niche
            # and feasibility class, a worse-ranked newcomer cannot survive.
            if (len(local_ranked) == config.beam_width and rank >= local_ranked[-1][0]
                    and all(old.evaluation.feasible == item.evaluation.feasible
                            and old.evaluation.niche_key == item.evaluation.niche_key
                            and old.evaluation.objective_key == item.evaluation.objective_key
                            and old.evaluation.progress_key == item.evaluation.progress_key
                            for _, old in local_ranked)):
                local_rejections += 1
                if config.performance_stats:
                    population_seconds += time.perf_counter() - pop_start
                return
            insort(local_ranked, (rank, item))
            if len(local_ranked) <= config.beam_width:
                local_pool = tuple(item for _, item in local_ranked)
            else:
                local_pool = _select_population_from_ranked(
                    tuple(item for _, item in local_ranked), config.beam_width,
                )
                local_ranked[:] = [(_population_rank(item), item) for item in local_pool]
        if config.performance_stats:
            population_seconds += time.perf_counter() - pop_start
    # The source is a baseline, not a newly discovered improvement.  It must
    # never enter the checkpoint callback merely because it is feasible.
    best = baseline if baseline.evaluation.feasible else None
    evaluated = 0
    # Reevaluate inherited survivors under the current reference/goal, rather
    # than trusting evaluations from an earlier round. They are seeds, not new
    # mutation proposals, and therefore do not spend the iteration budget.
    for inherited in initial_population:
        frames = tuple(inherited.frames)
        if (len(frames) != len(source) or frames[:start] != source[:start]
                or frames[end + 1:] != source[end + 1:]):
            continue
        native_key, identity = _packed_keys(frames)
        if identity in visited:
            continue
        visited.add(identity)
        edits = edited_frames(identity)
        refreshed = evaluate_candidate(frames, native_key, identity, edits)
        evaluated += 1
        add_to_pools(refreshed, identity)
        if (refreshed.evaluation.feasible and
                (best is None or refreshed.evaluation.objective_key < best.evaluation.objective_key)):
            checked = verify_endpoint(level, frames, goal, expected=refreshed.evaluation)
            if checked.feasible:
                best = AutoEndpointCandidate(frames, checked, refreshed.complete,
                                             identity, edits)
                if best_callback is not None:
                    best_callback(best)
    spent = 0
    last_progress = time.monotonic()
    last_reported = -1
    if progress is not None:
        progress(0, 0, best)
        last_reported = 0

    def consider(frames: tuple[InputFrame, ...] | None,
                 *, single: tuple[AutoEndpointCandidate, int, InputFrame] | None = None,
                 ) -> AutoEndpointCandidate | None:
        nonlocal evaluated, spent, best, duplicates, single_frame_packs, evaluation_seconds, packing_seconds
        if spent >= config.iterations:
            return None
        spent += 1
        pack_start = time.perf_counter() if config.performance_stats else 0.0
        if single is not None:
            parent, index, choice = single
            # Reuse the immutable prefix/suffix and the already packed parent.
            # Duplicates never allocate another complete replay tuple.
            parent_key = (parent.native_key if parent.native_key is not None
                          else _packed_keys(parent.frames)[0])
            edited_key = bytearray(parent_key)
            edited_key[index] = _input_code(choice)
            native_key = bytes(edited_key)
            identity = native_key.translate(_HELD_BUTTONS)
            single_frame_packs += 1
        else:
            assert frames is not None
            native_key, identity = _packed_keys(frames)
        if config.performance_stats:
            packing_seconds += time.perf_counter() - pack_start
        if identity in visited:
            duplicates += 1
            return None
        visited.add(identity)
        if frames is None:
            parent, index, choice = single  # type: ignore[misc]
            frames = parent.frames[:index] + (choice,) + parent.frames[index + 1:]
        edits = edited_frames(identity)
        t0 = time.perf_counter() if config.performance_stats else 0.0
        candidate = evaluate_candidate(frames, native_key, identity, edits)
        if config.performance_stats:
            evaluation_seconds += time.perf_counter() - t0
        evaluated += 1
        if candidate.evaluation.feasible and (
            best is None or candidate.evaluation.objective_key < best.evaluation.objective_key
        ):
            # Canonical packed replay and completion policy are always verified
            # before publication, including candidates recovered by repair.
            from nv14_replay import decode_complex_replay, encode_complex_replay
            packed = tuple(editable_frames(decode_complex_replay(
                encode_complex_replay(frames)).frames))
            checked = verify_endpoint(level, packed, goal, expected=candidate.evaluation)
            valid_finish = True
            if config.completion_policy == "complete":
                full = evaluate_replay_with_sentinel(level, packed)
                valid_finish = full.valid and full.finish_tick == len(packed)
            if checked.feasible and valid_finish:
                # Canonicalisation may change stored trigger metadata, so keep
                # identity consistent with the actual verified replay.
                best_identity = _key(packed)
                best = AutoEndpointCandidate(
                    packed, checked, valid_finish if config.completion_policy == "complete" else False,
                    best_identity,
                    edited_frames(best_identity),
                    _packed_keys(packed)[0],
                )
                if best_callback:
                    best_callback(best)
        add_to_pools(candidate, identity)
        return candidate

    # The phase schedule is deterministic and interleaved (not a terminal
    # Local pass). A cycle's allocated Local proposals are spread evenly.
    cycle_start = 0
    cycle_length = min(config.refinement_cycle, config.iterations)
    share = config.refinement_share
    local_gains = auto_gains = local_used = auto_used = 0
    idle_cycles = 0
    polisher = _SingleFramePolisher()
    local_chain = _BudgetedLocalChain()
    mutable_frames = tuple(range(start, end + 1))
    while spent < config.iterations:
        mutation_start = time.perf_counter() if config.performance_stats else 0.0
        use_local = False
        if config.progressive_refinement:
            offset = spent - cycle_start
            slots = round(cycle_length * share)
            use_local = ((offset + 1) * slots // cycle_length
                         > offset * slots // cycle_length)
        if use_local:
            # Reserve every other Local slot for a bounded, systematic
            # one-frame search around the *verified* feasible winner. This
            # detects tiny secondary-objective gains that broad mutations miss.
            # Exhaustion falls back to ordinary Local population evolution.
            # Four-way schedule leaves half of Local slots for fresh
            # population mutations. The other half can exploit either the
            # verified leader or a promising *non-best* mutation through a
            # bounded, progressive, multi-frame repair chain.
            polish = (polisher.propose_edit(best, start=start, end=end, rng=rng)
                      if config.refinement_polish and best is not None
                      and local_used % 4 == 0 else None)
            chain_parent = local_chain.current if local_used % 4 == 1 else None
            chained = local_chain.propose() if chain_parent is not None else None
            if polish is not None:
                parent = best
                anchor, choice = polish
                proposed = None
                local_proposal_kind = "polish"
            elif chained is not None:
                parent = chain_parent
                proposed = chained
                anchor = next(i for i in range(start, end + 1)
                              if chained[i] != parent.frames[i])
                local_proposal_kind = "chain"
            else:
                local_proposal_kind = "population"
                # Local's tournament selection and niche-aware population, not
                # merely Local's mutation operators inside Auto's beam.
                first = (min(rng.sample(local_pool, min(2, len(local_pool))),
                             key=lambda c: (c.evaluation.progress_key, c.edits, c.input_key))
                         if rng.random() < 0.65 else rng.choice(local_pool))
                second = rng.choice(local_pool)
                proposed, _label, anchor = _population_mutate(
                    first, second, ((start, end),), mutable_frames, rng,
                    config.mutation_span,
                )
                parent = AutoEndpointCandidate(first.frames, first.evaluation,
                                               False, first.input_key, first.edits)
        else:
            # Unmodified Hybrid Auto exploration, including its pre-existing
            # 50/50 Auto/Local mutation policy and parent selection.
            parent_entry = (min(rng.sample(beam.entries, min(2, len(beam.entries))))
                            if rng.random() < 0.7 else rng.choice(beam.entries))
            parent = parent_entry.candidate
            donor = rng.choice(beam.entries).candidate
            proposed, anchor = _hybrid_proposal(parent, donor, rng=rng,
                                                config=config, start=start, end=end,
                                                level=level)
        if config.performance_stats:
            mutation_seconds += time.perf_counter() - mutation_start
        previous_best = best
        candidate = (consider(None, single=(parent, anchor, choice))
                     if proposed is None else
                     consider(proposed, single=(parent, anchor, proposed[anchor]))
                     if use_local and local_proposal_kind == "chain"
                     else consider(proposed))
        if config.progressive_refinement:
            if use_local:
                if local_proposal_kind == "chain":
                    local_chain.observe(candidate, original_key)
                elif (local_proposal_kind == "population" and candidate is not None
                      and config.refinement_chain_steps
                      and _rank(candidate, original_key) < _rank(parent, original_key)):
                    local_chain.seed(
                        candidate, anchor=anchor, start=start, end=end,
                        lookback=config.repair_lookback,
                        steps=config.refinement_chain_steps, rng=rng,
                    )
                local_used += 1
                local_gains += best is not previous_best
            else:
                auto_used += 1
                auto_gains += best is not previous_best
            if spent - cycle_start >= cycle_length:
                if local_gains + auto_gains:
                    idle_cycles = 0
                else:
                    idle_cycles += 1
                if config.adaptive_refinement:
                    if local_gains + auto_gains:
                        share = _next_refinement_share(
                            share, local_gains, local_used, auto_gains, auto_used,
                        )
                    else:
                        share = _stagnation_refinement_share(share, idle_cycles)
                cycle_start = spent
                cycle_length = min(config.refinement_cycle, config.iterations - spent)
                local_gains = auto_gains = local_used = auto_used = 0
        elif (candidate is not None and config.repair_steps
              and spent < config.iterations and
              (_rank(candidate, original_key) < _rank(parent, original_key)
               or (not candidate.evaluation.feasible and rng.random() < 0.25))):
            # Historical Hybrid fallback retains its repair behavior. The new
            # progressive path intentionally avoids this costly inner loop.
            _endpoint_repair(candidate, parent, source, goal, anchor=anchor,
                             start=start, end=end, config=config, rng=rng,
                             consider=consider,
                             budget=min(config.repair_steps, config.iterations - spent))
        # Repairs can advance spent by dozens of proposals in one step, so
        # checking spent modulo a fixed stride would miss many reporting
        # opportunities. The clock check is negligible beside simulation.
        if progress is not None:
            now = time.monotonic()
            if now - last_progress >= 1.5 or spent == config.iterations:
                progress(spent, evaluated, best)
                last_progress = now
                last_reported = spent
    if progress is not None and last_reported != spent:
        progress(spent, evaluated, best)
    if stats_callback is not None:
        stats_callback(_EndpointWorkerStats(
            -1, spent, evaluated, duplicates, single_frame_packs,
            beam_rejections, local_rejections, evaluation_seconds,
            packing_seconds, mutation_seconds, population_seconds,
            time.perf_counter() - started_at))
    if frontier_callback is not None and frontier_limit > 0:
        if config.progressive_refinement:
            # Export local-only niches as well as Auto's beam survivors so
            # cross-round inheritance can exploit either search phase.
            candidates = {
                entry.identity: entry.candidate for entry in beam.entries
                if entry.identity != original_key and
                (entry.candidate.evaluation.feasible or not entry.candidate.evaluation.dead)
            }
            for item in local_pool:
                if item.input_key != original_key and (item.evaluation.feasible or not item.evaluation.dead):
                    candidates.setdefault(
                        item.input_key, AutoEndpointCandidate(item.frames, item.evaluation),
                    )
            frontier = _select_endpoint_beam(
                tuple(candidates.values()), min(frontier_limit, config.beam_width),
                original_key,
            )
            frontier_callback(tuple(frontier))
        else:
            frontier_callback(_endpoint_frontier(beam, frontier_limit))
    return baseline, best, evaluated


def _endpoint_worker(payload: tuple) -> tuple[AutoEndpointCandidate, AutoEndpointCandidate | None, int]:
    """Spawn-safe worker: construct engine locally, never transfer native handles."""
    # The seven-element payload retains the existing worker ABI. Only callers
    # requesting a survivor frontier include the optional eighth element.
    level_string, simulate_enemies, frames, goal, config, updates, worker_index = payload[:7]
    frontier_limit = payload[7] if len(payload) > 7 else 0
    initial_population = payload[8] if len(payload) > 8 else ()
    shared_best = payload[9] if len(payload) > 9 else None
    best_update_interval = payload[10] if len(payload) > 10 else 0.75
    survivor_batches: list[tuple[AutoEndpointCandidate, ...]] = []
    from nv14_engine import parse_level_string
    local_level = parse_level_string(level_string, simulate_enemies=simulate_enemies)
    started = time.monotonic()
    last_sent = 0.0

    def send(candidate: AutoEndpointCandidate) -> None:
        nonlocal last_sent
        now = time.monotonic()
        # Multi-splicer verification can be much slower than worker search.
        # Coalesce interim best notifications; every worker still returns its
        # actual winner at round completion, so no search result is discarded.
        if updates is not None and now - last_sent >= best_update_interval:
            updates.put(candidate)
            last_sent = now

    def heartbeat(proposals: int, evaluations: int, _best: AutoEndpointCandidate | None) -> None:
        if updates is not None:
            updates.put(_EndpointWorkerProgress(
                worker_index, proposals, evaluations, time.monotonic() - started,
            ))

    def worker_stats(stats: _EndpointWorkerStats) -> None:
        if updates is not None:
            updates.put(replace(stats, worker_index=worker_index))

    result = optimise_auto_endpoint(
        local_level, frames, goal, config,
        best_callback=send if updates is not None else None,
        progress=heartbeat if updates is not None else None,
        frontier_callback=survivor_batches.append if frontier_limit else None,
        frontier_limit=frontier_limit,
        initial_population=initial_population,
        stats_callback=worker_stats if config.performance_stats else None,
    )
    # Additive cross-worker search: the entire original seeded stream has
    # already finished, so incoming discoveries cannot replace its proposals,
    # its survivors or its probability of finding an improvement. This extra
    # budget is reported separately and can be turned off (the default).
    if shared_best is not None and config.shared_refinement_proposals:
        remote = shared_best.get('best')
        if (remote is not None and remote.evaluation.feasible and
                (result[1] is None or remote.evaluation.objective_key <
                 result[1].evaluation.objective_key)):
            supplemental = optimise_auto_endpoint(
                local_level, frames, goal,
                replace(config, iterations=config.shared_refinement_proposals,
                        seed=config.seed ^ 0x2F40A3C9D571B28E),
                best_callback=send if updates is not None else None,
                initial_population=(*initial_population, remote),
                frontier_callback=survivor_batches.append if frontier_limit else None,
                frontier_limit=frontier_limit,
                stats_callback=worker_stats if config.performance_stats else None,
            )
            winner = result[1]
            extra = supplemental[1]
            if extra is not None and (winner is None or
                    extra.evaluation.objective_key < winner.evaluation.objective_key):
                winner = extra
            result = (result[0], winner, result[2] + supplemental[2])
            if updates is not None:
                updates.put(("shared-refinement", worker_index,
                             config.shared_refinement_proposals, supplemental[2]))
    if frontier_limit:
        # All survivors are additional seeds; never replace the normal beam.
        joined = tuple(item for batch in survivor_batches for item in batch)
        return (*result, joined)
    return result


def _auto_round_identity(level: Level, source: tuple[InputFrame, ...],
                         goal: EndpointGoal, config: AutoEndpointConfig,
                         workers: int) -> dict[str, object]:
    """Refuse stale checkpoints after a change in physics or search semantics."""
    level_string = getattr(level, "source_level_string", None)
    if not level_string:
        raise ValueError("Auto round checkpoints require the original level string")
    build = hashlib.sha256()
    for filename in ("nv14_auto_endpoint.py", "nv14_route_mutations.py", "nv14_endpoint.py", "nv14_population.py"):
        build.update((Path(__file__).with_name(filename)).read_bytes())
    return {"format": 1, "build_sha256": build.hexdigest(),
            "level_sha256": hashlib.sha256(level_string.encode()).hexdigest(),
            "enemies": bool(level.simulate_enemies),
            "source_sha256": hashlib.sha256(encode_complex_replay(source).encode()).hexdigest(),
            "goal": repr(goal), "config": json.loads(json.dumps(asdict(config))),
            "workers": workers}


def _write_auto_round(path: Path, identity: dict[str, object],
                      population: tuple[AutoEndpointCandidate, ...],
                      best: AutoEndpointCandidate | None,
                      rounds: int, evaluations: int, stagnant: int,
                      *, complete: bool) -> None:
    def export(candidate: AutoEndpointCandidate) -> dict[str, object]:
        return {"replay": encode_complex_replay(candidate.frames),
                "frame": candidate.evaluation.frame,
                "score": repr(candidate.evaluation.objective_key),
                "feasible": candidate.evaluation.feasible}
    data = {"kind": "nv14-auto-round", "identity": identity,
            "rounds": rounds, "evaluations": evaluations, "stagnant": stagnant,
            "population": [export(c) for c in population],
            "best": export(best) if best is not None else None,
            "complete": complete}
    body = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))
    checksum = hashlib.sha256(body.encode()).hexdigest()
    envelope = json.dumps({"payload": data, "sha256": checksum},
                          sort_keys=True, separators=(",", ":")) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(envelope)
            file.flush()
            os.fsync(file.fileno())
        if path.exists():
            # Keep the latest two valid completed-round snapshots. This backup
            # is the last *complete* one, not an in-flight worker result.
            os.replace(path, path.with_suffix(path.suffix + ".prev"))
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_auto_round(path: Path, identity: dict[str, object],
                     level: Level, goal: EndpointGoal,
                     ) -> tuple[tuple[AutoEndpointCandidate, ...],
                                AutoEndpointCandidate | None, int, int, int, bool]:
    document = json.loads(path.read_text(encoding="utf-8"))
    data = document["payload"]
    serialized = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))
    if hashlib.sha256(serialized.encode()).hexdigest() != document["sha256"]:
        raise ValueError("Auto checkpoint integrity checksum differs")
    if data["kind"] != "nv14-auto-round" or data["identity"] != identity:
        raise ValueError("Auto checkpoint level, physics, source, goal, workers or build differs")
    def restore(record: dict[str, object]) -> AutoEndpointCandidate:
        frames = tuple(editable_frames(decode_complex_replay(record["replay"]).frames))
        evaluation = verify_endpoint(level, frames, goal)
        if (evaluation.frame != record["frame"] or
                evaluation.feasible != record["feasible"] or
                repr(evaluation.objective_key) != record["score"]):
            raise ValueError("Auto checkpoint candidate failed physical re-verification")
        return AutoEndpointCandidate(frames, evaluation)
    population = tuple(restore(item) for item in data["population"])
    best = restore(data["best"]) if data["best"] is not None else None
    for key in ("rounds", "evaluations", "stagnant"):
        if type(data[key]) is not int or data[key] < 0:
            raise ValueError(f"Auto checkpoint invalid {key}")
    return population, best, data["rounds"], data["evaluations"], data["stagnant"], data["complete"]


def optimise_auto_endpoint_campaign(
    level: Level, source_frames: Sequence[InputFrame], goal: EndpointGoal,
    config: AutoEndpointConfig, *, workers: int = 1, runs: int = 1,
    best_callback: Callable[[AutoEndpointCandidate], None] | None = None,
    progress: Callable[[str], None] | None = None,
    frontier_callback: Callable[[tuple[AutoEndpointCandidate, ...]], None] | None = None,
    frontier_limit: int = 0,
    stagnation_rounds: int = 0,
    checkpoint_path: str | Path | None = None,
    resume: bool = False,
    best_update_interval: float = 0.75,
    initial_population: Sequence[Sequence[InputFrame]] = (),
    population_callback: Callable[[tuple[AutoEndpointCandidate, ...]], None] | None = None,
) -> tuple[AutoEndpointCandidate, AutoEndpointCandidate | None, int]:
    """Run seeded Auto-style endpoint beams in independent processes.

    Rounds inherit a bounded, diverse feasible/infeasible survivor population
    from every worker, rather than restarting only from the global best.
    Incomplete endpoints never enter the complete-run coordinator.
    """
    if (not isinstance(best_update_interval, (int, float))
            or not math.isfinite(best_update_interval) or best_update_interval < 0):
        raise ValueError("best_update_interval must be a nonnegative finite number")
    if workers < 1 or type(runs) is not int or runs < 0:
        raise ValueError("endpoint workers must be positive and runs nonnegative")
    if type(stagnation_rounds) is not int or stagnation_rounds < 0:
        raise ValueError("endpoint stagnation_rounds must be nonnegative")
    if runs == 0 and stagnation_rounds == 0:
        raise ValueError("unlimited endpoint rounds require a stagnation limit")
    initial = tuple(editable_frames(source_frames))
    # Evaluate the reference exactly once in the parent, before launching
    # workers, so all rounds compare against a genuine baseline.  Evaluating
    # with zero proposals uses the same completion policy and endpoint path.
    baseline, _, _ = optimise_auto_endpoint(
        level, initial, goal, replace(config, iterations=0),
    )
    best: AutoEndpointCandidate | None = (
        baseline if baseline.evaluation.feasible else None
    )
    total = 0
    current = initial
    export_limit = (min(frontier_limit, config.beam_width)
                    if frontier_callback is not None else 0)
    survivors: dict[bytes, AutoEndpointCandidate] = {}
    inherited_population: tuple[AutoEndpointCandidate, ...] = ()
    if initial_population and resume:
        raise ValueError("cannot warm-start Auto from a population and a checkpoint simultaneously")
    if initial_population:
        start = config.range_start
        end = min(goal.target_frame, len(initial) - 1,
                  len(initial) - 1 if config.range_end is None else config.range_end)
        evaluator = EndpointEvaluator(level, goal, source_frames=initial,
                                      prefix_frame=start)
        seen = {_key(initial)}
        donors = []
        for donor in initial_population:
            frames = tuple(editable_frames(donor))
            if frames == initial:
                continue
            if (len(frames) != len(initial) or frames[:start] != initial[:start]
                    or frames[end + 1:] != initial[end + 1:]):
                raise ValueError("hybrid Auto donor changes immutable replay frames")
            identity = _key(frames)
            if identity in seen:
                continue
            seen.add(identity)
            result = evaluator.evaluate(frames)
            if result.feasible or not result.dead:
                donors.append(AutoEndpointCandidate(frames, result, False))
        source_key = _key(initial)
        ranked = sorted(_ranked_candidate(c, source_key) for c in donors)
        inherited_population = tuple(entry.candidate for entry in
                                     _select_ranked_endpoint_beam(ranked, config.beam_width))
    # Request a small frontier from each worker when there will be a next
    # round, or when Hybrid wants to transfer the beam to Local.
    carry_limit = (config.beam_width if population_callback is not None else
                   min(config.beam_width, 16) if runs == 0 or runs > 1 else 0)
    worker_frontier_limit = max(export_limit, carry_limit)
    round_donors: dict[bytes, AutoEndpointCandidate] = {}
    round_improved = False
    # Worker survivors are *proposals*, never trusted completed checkpoints.
    # Verify only the short list selected for inheritance/export. Replaying
    # every worker's donors on the coordinator each short splice round kept
    # the coordinator busy while search workers waited for the next round.
    verified_survivors: dict[bytes, AutoEndpointCandidate] = {}

    def verified_survivor(candidate: AutoEndpointCandidate) -> AutoEndpointCandidate:
        identity = _key(candidate.frames)
        previous = verified_survivors.get(identity)
        if previous is not None:
            if (previous.evaluation.objective_key != candidate.evaluation.objective_key
                    or previous.evaluation.state_key != candidate.evaluation.state_key
                    or previous.evaluation.feasible != candidate.evaluation.feasible):
                raise ValueError("worker survivor disagrees with previously verified physics")
            return previous
        checked = verify_endpoint(level, candidate.frames, goal,
                                  expected=candidate.evaluation)
        result = AutoEndpointCandidate(candidate.frames, checked, candidate.complete)
        # Bound the cache independently of an unlimited stagnation campaign.
        if len(verified_survivors) >= 256:
            verified_survivors.clear()
        verified_survivors[identity] = result
        return result

    stagnant = 0
    round_label = str(runs) if runs else "until stagnant"
    checkpoint_file = Path(checkpoint_path) if checkpoint_path is not None else None
    identity = (_auto_round_identity(level, initial, goal, config, workers)
                if checkpoint_file is not None else None)
    first_round = 0
    if resume:
        if checkpoint_file is None:
            raise ValueError("Auto resume requires a checkpoint file")
        # Atomic replacement can be interrupted after rotating the previous
        # checkpoint. Recover the newest *verified* of the last two snapshots.
        saved = None
        errors = []
        for filename in (checkpoint_file,
                         checkpoint_file.with_suffix(checkpoint_file.suffix + ".prev")):
            if filename.exists():
                try:
                    saved = _read_auto_round(filename, identity, level, goal)
                    break
                except (ValueError, KeyError, TypeError, UnicodeError, OSError) as exc:
                    errors.append(f"{filename}: {exc}")
        if saved is None and errors:
            raise ValueError("no valid Auto round checkpoint: " + "; ".join(errors))
        if saved is not None:
            (inherited_population, saved_best, first_round, total, stagnant,
             complete) = saved
            if complete:
                first_round = 0
                total = stagnant = 0
                inherited_population = ()
            else:
                if saved_best is not None and (best is None or
                     saved_best.evaluation.objective_key < best.evaluation.objective_key):
                    best = saved_best
                    current = saved_best.frames
                if progress:
                    progress(f"[auto:resume] loaded completed round {first_round}, "
                             f"{len(inherited_population)} inherited candidates; "
                             f"stagnant {stagnant}/{stagnation_rounds}")

    def absorb_frontier(candidates: Sequence[AutoEndpointCandidate]) -> None:
        if not worker_frontier_limit:
            return
        for candidate in candidates:
            # Death *after* an earlier qualifying arrival is repairable at
            # the next waypoint. Death at the measured endpoint is fatal
            # unless the same tick is a feasible level completion.
            if candidate.evaluation.dead and not candidate.evaluation.feasible:
                continue
            identity = _key(candidate.frames)
            if identity == _key(initial):
                continue
            # Stage an untrusted worker candidate. The bounded survivors and
            # inherited population are independently verified *after* niche
            # selection, before any candidate crosses into the next round or
            # the caller. Verifying all workers' rejected candidates here is
            # prohibitively expensive for small multi-splicer search rounds.
            if export_limit:
                survivors[identity] = candidate
            if carry_limit:
                round_donors[identity] = candidate
        # Keep the optional cross-campaign export pool bounded too.
        if export_limit and len(survivors) > export_limit * 2:
            ranked = sorted(_ranked_candidate(c, _key(initial), identity)
                            for identity, c in survivors.items())
            chosen = _select_ranked_endpoint_beam(ranked, export_limit)
            survivors.clear()
            survivors.update((entry.identity, entry.candidate) for entry in chosen)
    def secondary_status(result: EndpointEvaluation) -> str:
        if goal.secondary_objective is None or not result.feasible:
            return ""
        return (f"; secondary {goal.secondary_objective}="
                f"{result.secondary_value:.15g}")

    if progress is not None:
        result = baseline.evaluation
        distance = endpoint_exit_edge_distance(level, goal, result)
        distance_text = (f" (distance to exit {distance:.2f})"
                         if distance is not None else "")
        progress(
            f"baseline: source {'feasible' if result.feasible else 'infeasible'}; "
            f"frame {result.frame}{distance_text}; score {result.score:.12g}; "
            f"position ({result.x:.12g}, {result.y:.12g}); "
            f"velocity ({result.vx:.12g}, {result.vy:.12g}); "
            f"objective {goal.objective}; policy {config.completion_policy}"
            f"{secondary_status(result)}"
        )

    def best_status() -> str:
        if best is None:
            return "no feasible endpoint yet"
        result = best.evaluation
        suffix = " (baseline)" if best is baseline else ""
        distance = endpoint_exit_edge_distance(level, goal, result)
        distance_text = (f" (distance to exit {distance:.2f})"
                         if distance is not None else "")
        return (f"best frame {result.frame}{distance_text}, score {result.score:.12g}"
                f"{secondary_status(result)}{suffix}")

    def absorb(candidate: AutoEndpointCandidate | None) -> bool:
        nonlocal best, round_improved
        if candidate is None:
            return False
        # Discard dominated worker winners before a second, full reference
        # simulation. They can never trigger a best callback or checkpoint.
        if not candidate.evaluation.feasible:
            raise ValueError("worker supplied an infeasible endpoint")
        if best is not None and candidate.evaluation.objective_key >= best.evaluation.objective_key:
            return False
        # Revalidate every potentially publishable winner independently.
        checked = verify_endpoint(level, candidate.frames, goal, expected=candidate.evaluation)
        if not checked.feasible:
            raise ValueError("worker supplied an infeasible endpoint")
        if config.completion_policy == "complete":
            full = evaluate_replay_with_sentinel(level, candidate.frames)
            if not full.valid or full.finish_tick != len(candidate.frames):
                raise ValueError("worker supplied a non-completing endpoint")
        candidate = AutoEndpointCandidate(candidate.frames, checked, candidate.complete)
        # Only real goal improvements are checkpoints.  Lexicographic input
        # tie-breaks are useful for beam diversity, but not for announcing or
        # writing a supposed new best with an identical endpoint score.
        if best is None or checked.objective_key < best.evaluation.objective_key:
            round_improved = True
            best = candidate
            if shared_best is not None:
                shared_best['best'] = candidate
            if best_callback:
                best_callback(best)
            return True
        return False

    # Endpoint goals use long independent searches just like full-run Auto.
    # Unlike the earlier endpoint implementation, status is emitted while the
    # workers search, even if none finds a new feasible improvement.
    manager = None
    pool = None
    shared_best = None
    try:
        for round_index in (() if stagnation_rounds and stagnant >= stagnation_rounds
                            else itertools.count(first_round) if runs == 0
                            else range(first_round, runs)):
            round_improved = False
            round_donors.clear()
            if shared_best is not None:
                shared_best.clear()
                if best is not None:
                    shared_best['best'] = best
            if progress:
                progress(
                    f"round {round_index + 1}/{round_label}: starting {workers} worker(s) "
                    f"x {config.iterations:,} proposals "
                    f"({workers * config.iterations:,} total budget); "
                    f"{len(inherited_population)} inherited candidates"
                )
            started = time.monotonic()
            last_status = started

            if workers == 1:
                worker_config = replace(config, seed=config.seed + round_index * 1000003)

                def serial_progress(proposals: int, evaluations: int,
                                    _worker_best: AutoEndpointCandidate | None) -> None:
                    nonlocal last_status
                    now = time.monotonic()
                    if progress and (now - last_status >= 5.0 or
                                     proposals == config.iterations):
                        elapsed = max(0.001, now - started)
                        progress(
                            f"round {round_index + 1}/{round_label}: worker 1/1; "
                            f"{proposals:,}/{config.iterations:,} proposals "
                            f"({100 * proposals / max(1, config.iterations):.0f}%); "
                            f"{evaluations:,} distinct evaluations; "
                            f"{best_status()}; "
                            f"{proposals / elapsed:,.1f} proposals/s; "
                            f"{elapsed:.1f}s elapsed"
                        )
                        last_status = now

                run_baseline, winner, evaluated = optimise_auto_endpoint(
                    level, current, goal, worker_config,
                    best_callback=absorb,
                    progress=serial_progress if progress else None,
                    frontier_callback=absorb_frontier if worker_frontier_limit else None,
                    frontier_limit=worker_frontier_limit,
                    initial_population=inherited_population,
                    stats_callback=(lambda stat: progress(
                        f"performance serial: {stat.proposals:,} proposals; "
                        f"{stat.distinct:,} unique; {stat.duplicates:,} duplicates; "
                        f"{stat.single_frame_packs:,} single-frame packs; "
                        f"{stat.beam_rejections:,} beam fast rejects; "
                        f"{stat.local_rejections:,} Local fast rejects; "
                        f"{stat.evaluation_seconds:.3f}s evaluate; "
                        f"{stat.packing_seconds:.3f}s pack; "
                        f"{stat.mutation_seconds:.3f}s mutate; "
                        f"{stat.population_seconds:.3f}s populations; "
                        f"{stat.total_seconds:.3f}s total")
                        if config.performance_stats and progress is not None else None),
                )
                total += evaluated
                absorb(winner)
            else:
                from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
                from multiprocessing import get_context
                import queue
                source_string = getattr(level, "source_level_string", None)
                if not source_string:
                    raise ValueError("parallel endpoint search requires original level data")
                context = get_context("spawn")
                # Keep the executor alive across outer rounds; worker progress is
                # cheap and contains no heavyweight replay/native state.
                if pool is None:
                    manager = context.Manager()
                    updates = manager.Queue()
                    if config.shared_refinement_proposals:
                        shared_best = manager.dict()
                    pool = ProcessPoolExecutor(max_workers=workers, mp_context=context)
                tasks = [
                    (source_string, level.simulate_enemies, current, goal,
                     replace(config, seed=config.seed + round_index * 1000003
                             + worker_index * 104729), updates, worker_index,
                     worker_frontier_limit, inherited_population, shared_best,
                     best_update_interval)
                    for worker_index in range(workers)
                ]
                futures = {pool.submit(_endpoint_worker, task): index
                           for index, task in enumerate(tasks)}
                worker_status: dict[int, _EndpointWorkerProgress] = {}
                finished: dict[int, int] = {}

                def drain_updates() -> None:
                    while True:
                        try:
                            update = updates.get_nowait()
                        except queue.Empty:
                            break
                        if isinstance(update, _EndpointWorkerProgress):
                            if update.worker_index not in finished:
                                old = worker_status.get(update.worker_index)
                                if old is None or update.proposals >= old.proposals:
                                    worker_status[update.worker_index] = update
                        elif isinstance(update, _EndpointWorkerStats):
                            if progress and config.performance_stats:
                                progress(
                                    f"performance worker {update.worker_index + 1}: "
                                    f"{update.proposals:,} proposals; "
                                    f"{update.distinct:,} unique; {update.duplicates:,} duplicates; "
                                    f"{update.single_frame_packs:,} single-frame packs; "
                                    f"{update.beam_rejections:,} beam fast rejects; "
                                    f"{update.local_rejections:,} Local fast rejects; "
                                    f"{update.evaluation_seconds:.3f}s evaluate; "
                                    f"{update.packing_seconds:.3f}s pack; "
                                    f"{update.mutation_seconds:.3f}s mutate; "
                                    f"{update.population_seconds:.3f}s populations; "
                                    f"{update.total_seconds:.3f}s total")
                        elif isinstance(update, tuple) and update[0] == 'shared-refinement':
                            if progress:
                                progress(f"worker {update[1] + 1} supplemental shared "
                                         f"search: {update[2]:,} extra proposals, "
                                         f"{update[3]:,} distinct evaluations")
                        else:
                            absorb(update)

                def report_status(force: bool = False) -> None:
                    nonlocal last_status
                    if not progress:
                        return
                    now = time.monotonic()
                    if not force and now - last_status < 5.0:
                        return
                    elapsed = max(0.001, now - started)
                    proposals = sum(finished.values()) + sum(
                        worker.proposals for index, worker in worker_status.items()
                        if index not in finished
                    )
                    distinct = sum(finished_evaluations.values()) + sum(
                        worker.evaluations for index, worker in worker_status.items()
                        if index not in finished
                    )
                    progress(
                        f"round {round_index + 1}/{round_label}: "
                        f"{len(finished)}/{workers} workers finished; "
                        f"{proposals:,}/{workers * config.iterations:,} proposals "
                        f"({100 * proposals / max(1, workers * config.iterations):.0f}%); "
                        f"{distinct:,} distinct evaluations; "
                        f"{best_status()}; "
                        f"{proposals / elapsed:,.1f} proposals/s; "
                        f"{elapsed:.1f}s elapsed"
                    )
                    last_status = now

                finished_evaluations: dict[int, int] = {}
                while futures:
                    done, _ = wait(tuple(futures), timeout=0.25,
                                   return_when=FIRST_COMPLETED)
                    drain_updates()
                    for future in done:
                        index = futures.pop(future)
                        result = future.result()
                        run_baseline, winner, evaluated = result[:3]
                        if worker_frontier_limit:
                            absorb_frontier(result[3])
                        total += evaluated
                        finished[index] = config.iterations
                        finished_evaluations[index] = evaluated
                        absorb(winner)
                        if progress:
                            progress(
                                f"round {round_index + 1}/{round_label}: "
                                f"worker {index + 1}/{workers} finished; "
                                f"{evaluated:,} distinct evaluations"
                            )
                    report_status()
                drain_updates()
                report_status(force=True)

            if best is not None:
                current = best.frames
            if carry_limit and (population_callback is not None or
                                runs == 0 or round_index + 1 < runs):
                # Preserve the current winner plus diverse survivors from all
                # workers and earlier rounds. Select with the same feasible /
                # near-miss niche policy used inside each worker's beam.
                carry = {_key(c.frames): c for c in inherited_population}
                carry.update(round_donors)
                if best is not None:
                    carry[_key(best.frames)] = best
                ranked = sorted(_ranked_candidate(c, _key(initial), key)
                                for key, c in carry.items()
                                if c.evaluation.feasible or not c.evaluation.dead)
                chosen = _select_ranked_endpoint_beam(ranked, config.beam_width)
                inherited_population = tuple(verified_survivor(entry.candidate)
                                             for entry in chosen)
            stagnant = 0 if round_improved else stagnant + 1
            if checkpoint_file is not None:
                _write_auto_round(checkpoint_file, identity, inherited_population,
                                  best, round_index + 1, total, stagnant,
                                  complete=False)
            if progress:
                progress(f"round {round_index + 1}/{round_label} complete: "
                         f"{total:,} distinct evaluations total; "
                         f"{len(inherited_population)} candidates available for next round"
                         + (f"; stagnant {stagnant}/{stagnation_rounds}"
                            if stagnation_rounds else ""))
            if stagnation_rounds and stagnant >= stagnation_rounds:
                break
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
        if manager is not None:
            manager.shutdown()
    if checkpoint_file is not None:
        _write_auto_round(checkpoint_file, identity, inherited_population,
                          best, round_index + 1 if 'round_index' in locals() else first_round,
                          total, stagnant, complete=True)
    if population_callback is not None:
        # Replays have been independently verified before beam inheritance.
        # This is not the public winner/frontier API.
        population_callback(inherited_population)
    if export_limit:
        ranked = sorted(_ranked_candidate(c, _key(initial), identity)
                        for identity, c in survivors.items())
        chosen = _select_ranked_endpoint_beam(ranked, export_limit)
        frontier_callback(tuple(verified_survivor(entry.candidate)
                                for entry in chosen))
    return baseline, best, total
