"""Winning and dying on the same physics tick is a valid terminal completion."""
from dataclasses import replace

import pytest

from nv14_auto import evaluate_replay_with_sentinel, verify_trimmed_replay
from nv14_endpoint import EndpointEvaluator, EndpointGoal, verify_endpoint
from nv14_engine import InputFrame, parse_level_string
from nv14_objectives import resolve_interaction_target, resolve_interaction_avoidance
from nv14_random_splice import RandomSpliceConfig, _local_search
from nv14_user_splice import (
    UserSpliceStage, _materialise_splice_tail, optimise_user_splices,
)
from tests.test_auto import _empty_map


def _routes():
    # Entirely synthetic layout: a vertical drop past a mine next to the
    # exit. Movement to the right avoids the mine but costs one extra tick;
    # leftward movement dies before reaching the door.
    level = parse_level_string(
        f"{_empty_map()}|5^60,60!12^47,101!11^60,120,60,60",
        simulate_enemies=True,
    )
    fast = (InputFrame(),) * 22
    slow = (InputFrame(right=True),) * 3 + (InputFrame(),) * 20
    dead = (InputFrame(left=True),) + (InputFrame(),) * 22
    goal = EndpointGoal(
        30, "earliest-interaction",
        interaction_target=resolve_interaction_target(level, "exit:0.door"),
        secondary_objective="min-exit-distance",
    )
    assert verify_trimmed_replay(level, fast).dead_tick == len(fast)
    assert verify_trimmed_replay(level, slow).dead_tick is None
    assert evaluate_replay_with_sentinel(level, dead).finish_tick is None
    return level, fast, slow, dead, goal


def test_native_and_reference_accept_only_actual_completion_tick_death():
    level, fast, slow, dead, goal = _routes()
    evaluator = EndpointEvaluator(level, goal)
    good = _materialise_splice_tail(fast, goal.target_frame)
    accepted = evaluator.evaluate(good)
    assert accepted.feasible and accepted.frame == 22
    assert accepted.dead and accepted.terminal_dead  # physics is unchanged
    assert accepted.completed_exit_index == 0
    assert accepted.interaction_events[0].label == "exit:0.door"
    assert accepted.pre_finish_exit_distance is not None
    assert verify_endpoint(level, good, goal, accepted, python_resimulate=True) == accepted
    assert accepted.objective_key < evaluator.evaluate(
        _materialise_splice_tail(slow, goal.target_frame)).objective_key
    rejected = evaluator.evaluate(_materialise_splice_tail(dead, goal.target_frame))
    assert not rejected.feasible and rejected.terminal_dead
    assert evaluate_replay_with_sentinel(level, fast).fatal_death_tick is None
    actual_death = evaluate_replay_with_sentinel(level, dead)
    assert actual_death.fatal_death_tick == actual_death.dead_tick == 21
    # The exception cannot bypass an arrival deadline or route constraint.
    for forbidden in (
        replace(goal, arrival_start=23),
        replace(goal, avoided_interactions=(resolve_interaction_avoidance(level, "switch:0"),)),
    ):
        result = EndpointEvaluator(level, forbidden).evaluate(good)
        assert not result.feasible
        verify_endpoint(level, good, forbidden, result)


def test_same_tick_win_satisfies_survival_but_prior_death_does_not():
    level, fast, _, dead, goal = _routes()
    good = _materialise_splice_tail(fast, goal.target_frame)
    # A completion in the subsequent survival window is sufficient, even if
    # the winning tick also records a mine death.
    prior = EndpointGoal(19, "max-x", survive_after_goal=8)
    assert EndpointEvaluator(level, prior).evaluate(good).feasible
    assert not EndpointEvaluator(level, prior).evaluate(
        _materialise_splice_tail(dead, goal.target_frame)).feasible
    assert EndpointEvaluator(level, replace(goal, survive_after_goal=8)).evaluate(good).feasible


@pytest.mark.parametrize("backend", ["local", "endpoint-auto"])
def test_population_retains_feasible_same_tick_exit_donor(backend):
    level, fast, slow, _, goal = _routes()
    initial = _materialise_splice_tail(slow, goal.target_frame)
    improved = _materialise_splice_tail(fast, goal.target_frame)
    found, _ = _local_search(
        level, initial, goal, start=0, editable_end=goal.target_frame,
        config=RandomSpliceConfig(search_backend=backend, iterations=1,
                                  workers=1, beam=8),
        iterations=1, rounds=1, seed=3, include_partial=True,
        initial_population=(improved,),
    )
    evaluator = EndpointEvaluator(level, goal)
    assert any(evaluator.evaluate(body).feasible and
               evaluator.evaluate(body).frame == len(fast) and
               evaluator.evaluate(body).dead
               for body, _ in found)


def test_new_winning_stage_and_completed_run_replace_slower_records(monkeypatch):
    import nv14_user_splice as us
    level, fast, slow, _, goal = _routes()
    saved, full, logs = [], [], []
    def search(_level, _branch, _stage, *_args, **_kwargs):
        return ((fast, len(fast)),), 1, 1
    monkeypatch.setattr(us, "_search_stage", search)
    result = optimise_user_splices(
        level, slow, [UserSpliceStage("end", goal, 0, goal.target_frame)],
        RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        completion_policy="complete", saved_final_frames=slow,
        saved_stage_candidates={"end": [slow]},
        stage_best_callback=lambda *args: saved.append(args),
        best_callback=full.append, progress=logs.append,
    )
    assert result.frames == fast and full == [fast]
    assert ("end", fast) in saved
    assert any("[auto:user-splice:summary:propagated] 'end'" in line for line in logs)


def test_merge_propagates_same_tick_win_to_end(monkeypatch):
    import nv14_user_splice as us
    level, fast, slow, _, goal = _routes()
    stages = [
        UserSpliceStage("earlier", EndpointGoal(10, "min-x"), 0, 10),
        UserSpliceStage("end", goal, 10, goal.target_frame),
    ]
    saved, full = [], []
    monkeypatch.setattr(us, "verified_suffix_grafts", lambda *_a, **_k: ())
    monkeypatch.setattr(us, "_search_stage", lambda *_a, **_k: pytest.fail("unexpected search"))
    result = optimise_user_splices(
        level, slow, stages, RandomSpliceConfig(iterations=1, workers=1),
        completion_policy="complete", saved_final_frames=slow,
        saved_stage_candidates={"earlier": [fast], "end": [slow]},
        merge_stage_bests=True, merge_only=True,
        stage_best_callback=lambda *args: saved.append(args),
        best_callback=full.append,
    )
    assert result.frames == fast and full == [fast]
    assert any(name == "end" and verify_trimmed_replay(level, body).dead_tick == len(fast)
               for name, body in saved)


def test_old_native_binary_requires_rebuild(monkeypatch):
    import nv14_endpoint as ep
    from nv14_native import require_native
    level, *_ = _routes()
    native_level = require_native().parse_level_string(
        level.source_level_string, simulate_enemies=True)
    class OldNative:
        @staticmethod
        def backend_info():
            return {"population_endpoint_api": 7}
    monkeypatch.setattr(ep, "require_native", lambda: OldNative())
    with pytest.raises(RuntimeError, match="loaded endpoint API 7, needs 8"):
        EndpointEvaluator(native_level, EndpointGoal(10))
