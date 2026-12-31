"""Native velocity scans must retain the reference's exact checkpoint semantics."""
from dataclasses import replace
import random

import pytest

from nv14_endpoint import EndpointEvaluator, EndpointGoal
from nv14_engine import InputFrame, parse_level_string
from nv14_objectives import AxisWindow
from nv14_replay import decode_complex_replay
from tests.test_laser_drone import HALLOWED_LEVEL, HALLOWED_REPLAY
from tests.test_random_splice import _baseline


def _enemy_fixture():
    level = parse_level_string(HALLOWED_LEVEL, simulate_enemies=True)
    frames = decode_complex_replay(HALLOWED_REPLAY).frames
    # Second acquisition is on tick 196; score a later four-tick interval.
    goal = EndpointGoal(222, "min-vy", velocity_frames=(207, 210),
                        required_drone_events=((6, (196, 196)),))
    peak = EndpointEvaluator(level, goal).evaluate_reference(frames)
    assert peak.feasible and peak.drone_detection_frames == (196,)
    goal = replace(goal, target_region=(peak.x - 20, peak.x + 20,
                                        peak.y - 10, peak.y + 10),
                   vy_window=AxisWindow(float("-inf"), peak.vy + .1))
    return level, frames, goal


def test_velocity_interval_with_timed_drone_uses_native_scanner(monkeypatch):
    level, frames, goal = _enemy_fixture()
    evaluator = EndpointEvaluator(level, goal, frames, prefix_frame=112)
    expected = evaluator.evaluate_reference(frames)
    assert expected.feasible and expected.terminal_frame == 222
    assert 207 <= expected.frame <= 210
    assert expected.drone_detection_frames == (196,)

    def fail(_frames):
        pytest.fail("ordinary velocity interval must not use the per-tick reference")

    monkeypatch.setattr(evaluator, "evaluate_reference", fail)
    assert evaluator.evaluate(frames) == expected

    # A missing detection is still infeasible, and the nearest checkpoint
    # may be outside the allowed scoring interval, as in the old scorer.
    missed = EndpointEvaluator(level, replace(goal, required_drone_events=((6, (197, 197)),)),
                               frames, prefix_frame=112)
    expected = missed.evaluate_reference(frames)
    assert not expected.feasible and expected.missing_drone_indices == (0,)
    monkeypatch.setattr(missed, "evaluate_reference", fail)
    assert missed.evaluate(frames) == expected


def test_mutated_enemy_replays_match_reference():
    level, frames, goal = _enemy_fixture()
    rng = random.Random(201)
    objectives = [
        goal,
        replace(goal, objective="max-vx", target_region=None, vy_window=None),
        replace(goal, objective="min-vx", required_drone_events=((6, (197, 197)),)),
        replace(goal, objective="max-vy", velocity_frames=(182, 185)),
        replace(goal, required_drone_events=((6, (27, 27)), (6, (196, 196)))),
        replace(goal, survive_after_goal=15),
        replace(goal, target_region=(0, 1, 0, 1)),
    ]
    evaluators = [EndpointEvaluator(level, g, frames, prefix_frame=112) for g in objectives]
    candidates = [frames]
    for _ in range(35):
        candidate = list(frames)
        for _ in range(rng.randint(1, 15)):
            candidate[rng.randrange(112, 223)] = InputFrame(
                left=bool(rng.getrandbits(1)), right=bool(rng.getrandbits(1)),
                jump=bool(rng.getrandbits(1)))
        candidates.append(tuple(candidate))
    for evaluator in evaluators:
        for candidate in candidates:
            assert evaluator.evaluate(candidate) == evaluator.evaluate_reference(candidate)


def test_equal_velocity_prefers_first_eligible_but_equal_near_miss_prefers_later():
    level = parse_level_string("0" * (31 * 23) + "|5^100,100")
    frames = (InputFrame(),) * 90
    goal = EndpointGoal(40, "max-vx", velocity_frames=(20, 23))
    evaluator = EndpointEvaluator(level, goal)
    actual = evaluator.evaluate(frames)
    assert actual.feasible and actual.frame == 20
    assert actual.terminal_frame == 40
    assert actual == evaluator.evaluate_reference(frames)
    # No eligible frame ever reaches this x window. Velocity remains zero,
    # penalty is unchanged, and the original infeasible ranking prefers 40.
    evaluator = EndpointEvaluator(level, replace(goal, x_window=AxisWindow(200, 300)))
    actual = evaluator.evaluate(frames)
    assert not actual.feasible and actual.frame == 40
    assert actual == evaluator.evaluate_reference(frames)


def test_legacy_jump_history_cached_for_velocity_interval():
    level, frames, _ = _baseline()
    goal = EndpointGoal(25, "max-vx", velocity_frames=(15, 20),
                        require_jump_region=(0, 1000, 0, 600),
                        require_jump_frames=(0, 25))
    evaluator = EndpointEvaluator(level, goal, frames, prefix_frame=10)
    assert evaluator.evaluate(frames) == evaluator.evaluate_reference(frames)


def test_old_native_binary_requires_rebuild_for_velocity_interval(monkeypatch):
    import nv14_endpoint
    native = nv14_endpoint.require_native()

    class OldNative:
        def __getattr__(self, name):
            return getattr(native, name)

        def backend_info(self):
            return {"population_endpoint_api": 8}

    level, frames, _ = _baseline()
    monkeypatch.setattr(nv14_endpoint, "require_native", lambda: OldNative())
    with pytest.raises(RuntimeError, match="loaded endpoint API 8, needs 9"):
        EndpointEvaluator(level, EndpointGoal(25, "max-vx", velocity_frames=(4, 20)))
