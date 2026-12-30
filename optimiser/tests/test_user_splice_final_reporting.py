import pytest

from nv14_auto import evaluate_replay_with_sentinel
from nv14_engine import InputFrame
from nv14_endpoint import EndpointGoal, EndpointEvaluator
from nv14_random_splice import RandomSpliceConfig
from nv14_user_splice import UserSpliceStage, optimise_user_splices
from tests.test_random_splice import _baseline


def test_final_gain_report_does_not_compare_against_temporary_stage_best(monkeypatch):
    import nv14_user_splice as us
    level, source, _ = _baseline()
    def completed(delay):
        frames = (InputFrame(left=True),)*delay + (InputFrame(right=True),)*80
        finish = evaluate_replay_with_sentinel(level, frames).finish_tick
        return frames[:finish]
    old = completed(3)
    improved = completed(0)
    goal = EndpointGoal(10, 'max-x')
    assert EndpointEvaluator(level, goal).evaluate(improved).objective_key < EndpointEvaluator(level, goal).evaluate(old).objective_key
    monkeypatch.setattr(us, '_search_stage', lambda *args, **kwargs: (((improved, 10),), 1, 1))
    messages = []
    optimise_user_splices(level, old, [UserSpliceStage('end', goal, 0, 10)],
                          RandomSpliceConfig(rounds=1, iterations=2),
                          completion_policy='complete', progress=messages.append)
    gains = [msg for msg in messages if 'improved verified final replay' in msg]
    assert gains and f'verified game completion frame: {len(old)} -> {len(improved)}' in gains[0]
    assert 'final-goal comparison' in gains[0]


@pytest.mark.parametrize("old_finish", [29, 31])
def test_padded_end_checkpoint_reports_actual_exit_not_workspace_length(monkeypatch, old_finish):
    import nv14_user_splice as us
    from nv14_cli import _format_user_splice_report
    from nv14_objectives import resolve_interaction_target

    level, fast, _ = _baseline()
    # Both replays contain inputs long after the actual completion; this is
    # a legitimate standalone Hybrid checkpoint, not a canonical completion.
    if old_finish == 29:
        # A pure pre-finish distance gain, like the reported 233 -> 233 bug.
        old = fast[:27] + (InputFrame(),) + fast[28:] + (InputFrame(),) * 8
    else:
        old = (InputFrame(),) * 2 + fast + (InputFrame(),) * 6
    improved = fast + (InputFrame(),) * 8
    assert len(old) == len(improved) == 37
    assert evaluate_replay_with_sentinel(level, old).finish_tick == old_finish
    assert evaluate_replay_with_sentinel(level, improved).finish_tick == 29
    goal = EndpointGoal(
        36, 'earliest-interaction',
        interaction_target=resolve_interaction_target(level, 'exit:0.door'),
        secondary_objective='min-exit-distance')
    endpoint = EndpointEvaluator(level, goal)
    assert endpoint.evaluate(improved).frame == 29
    assert endpoint.evaluate(improved).objective_key < endpoint.evaluate(old).objective_key
    monkeypatch.setattr(us, '_search_stage',
                        lambda *a, **k: (((improved, 29),), 1, 1))
    messages, saves = [], []
    result = optimise_user_splices(
        level, old, [UserSpliceStage('end', goal, 0, 36)],
        RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        completion_policy='checkpoint', single_input_seed=True,
        best_callback=saves.append, progress=messages.append)
    assert result.frames == improved[:30] + old[30:] and saves == [result.frames]
    assert evaluate_replay_with_sentinel(level, result.frames).finish_tick == 29
    gain, = [msg for msg in messages if 'improved verified final replay' in msg]
    assert 'checkpoint-ranked save (full-run completion not required)' in gain
    assert f'verified game completion frame: {old_finish} -> 29' in gain
    assert 'final-goal comparison (checkpoint ranking): frame ' + (
        '29;' if old_finish == 29 else '31 -> 29;') in gain
    assert '37 -> 37' not in gain
    rendered = _format_user_splice_report(gain, level_identifier='82-0')
    assert f'\n  verified game completion frame: {old_finish} -> 29;' in rendered
    assert '\n  final-goal comparison (checkpoint ranking):' in rendered


def test_incomplete_checkpoint_gain_does_not_claim_game_completion(monkeypatch):
    import nv14_user_splice as us

    level, _, _ = _baseline()
    old = (InputFrame(),) * 15
    improved = (InputFrame(right=True),) * 15
    assert evaluate_replay_with_sentinel(level, old).finish_tick is None
    assert evaluate_replay_with_sentinel(level, improved).finish_tick is None
    goal = EndpointGoal(10, 'max-x')
    monkeypatch.setattr(us, '_search_stage',
                        lambda *a, **k: (((improved, 10),), 1, 1))
    messages = []
    result = optimise_user_splices(
        level, old, [UserSpliceStage('end', goal, 0, 10)],
        RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        completion_policy='checkpoint', progress=messages.append)
    assert result.frames == improved
    gain, = [msg for msg in messages if 'improved verified final replay' in msg]
    assert 'verified game completion frame: not reached -> not reached' in gain
    assert 'final-goal comparison (checkpoint ranking): frame 10' in gain


def test_final_replay_and_stage_report_same_pre_finish_door_gap(monkeypatch):
    from dataclasses import replace
    import nv14_user_splice as us
    from tests.test_population_exit_distance import completed_variants
    from nv14_auto import pre_finish_exit_edge_distance

    level, far, close, implicit_goal = completed_variants()
    goal = replace(implicit_goal, secondary_objective="min-exit-distance")
    old, new = (evaluate_replay_with_sentinel(level, frames) for frames in (far, close))
    old_gap, new_gap = (pre_finish_exit_edge_distance(level, e) for e in (old, new))
    monkeypatch.setattr(us, '_search_stage', lambda *a, **k: (((close, 29),), 1, 1))
    messages = []
    result = optimise_user_splices(
        level, far, [UserSpliceStage('end', goal, 0, 29)],
        RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        completion_policy='complete', progress=messages.append)
    assert result.frames == close
    gain, = [msg for msg in messages if 'improved verified final replay' in msg]
    assert f'verified pre-finish exit distance {old_gap:.12g} -> {new_gap:.12g} px' in gain
    assert f'min-exit-distance {old_gap:.9g} -> {new_gap:.9g}' in gain
    endpoint = EndpointEvaluator(level, implicit_goal)
    old_endpoint = endpoint.evaluate(far + (InputFrame(),))
    new_endpoint = endpoint.evaluate(close + (InputFrame(),))
    assert f'exit proximity {old_gap:.9g} -> {new_gap:.9g}' in (
        us._stage_improvement_text(implicit_goal, old_endpoint, new_endpoint, level=level))
    assert f'exit proximity {new_gap:.9g}' in (
        us._stage_summary_text(implicit_goal, new_endpoint, level=level))


def test_signed_exit_gap_and_missing_exit_are_not_raw_centre_distance():
    from dataclasses import replace
    from tests.test_population_exit_distance import completed_variants
    from nv14_auto import pre_finish_exit_edge_distance_text

    level, far, _, _ = completed_variants()
    evaluation = evaluate_replay_with_sentinel(level, far)
    overlap = replace(evaluation, pre_finish_exit_distance=20.0)
    assert pre_finish_exit_edge_distance_text(level, overlap) == "-2"
    assert pre_finish_exit_edge_distance_text(
        level, replace(overlap, completed_exit_index=None)) == "unavailable"
