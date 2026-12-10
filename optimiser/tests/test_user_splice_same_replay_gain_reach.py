"""Compact named-splice input-prefix inheritance, without downstream scoring."""
from __future__ import annotations

import nv14_user_splice as us
from nv14_engine import InputFrame
from nv14_endpoint import EndpointGoal
from nv14_random_splice import RandomSpliceConfig
from nv14_user_splice import UserSpliceStage, optimise_user_splices
from tests.test_random_splice import _baseline


def _summary(lines, name):
    return next(row for row in lines if '[auto:user-splice:summary:' in row
                and f'{name!r}:' in row)


def test_saved_checkpoint_prefix_reports_later_mismatch_not_goal_gain():
    level, source, _ = _baseline()
    saved = (InputFrame(left=True),) + source[1:]
    stages = [UserSpliceStage('a', EndpointGoal(10, 'min-x'), 0, 10),
              UserSpliceStage('b', EndpointGoal(20, 'min-x'), 11, 20),
              UserSpliceStage('c', EndpointGoal(25, 'max-x'), 21, 25)]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [saved], 'c': [source]},
                          saved_final_frames=source, summary_only=True,
                          progress=log.append)
    row = _summary(log, 'a')
    assert "prefix: best different; later 0/1 exact; first mismatch 'c' @frame 0" in row
    assert 'downstream gain:' not in row


def test_no_later_saved_checkpoint_does_not_claim_propagation():
    level, source, _ = _baseline()
    saved = (InputFrame(left=True),) + source[1:]
    stages = [UserSpliceStage('a', EndpointGoal(10, 'min-x'), 0, 10),
              UserSpliceStage('b', EndpointGoal(20, 'max-x'), 11, 20)]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [saved]},
                          saved_final_frames=source, summary_only=True,
                          progress=log.append)
    row = _summary(log, 'a')
    assert 'prefix: best different' in row
    assert 'later ' not in row
    assert 'downstream gain:' not in row


def test_matching_later_checkpoint_need_not_win_its_goal():
    level, source, _ = _baseline()
    saved = (InputFrame(left=True),) + source[1:]
    stages = [UserSpliceStage('a', EndpointGoal(10, 'min-x'), 0, 10),
              UserSpliceStage('b', EndpointGoal(20, 'max-x'), 11, 20),
              UserSpliceStage('c', EndpointGoal(25, 'min-x'), 21, 25)]
    logs = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [saved], 'b': [source],
                                                  'c': [saved]},
                          saved_final_frames=source, summary_only=True,
                          progress=logs.append)
    row = _summary(logs, 'a')
    assert "later 1/2 exact (last 'c')" in row
    assert "first mismatch 'b' @frame 0" in row


def test_arrival_frame_not_configured_edit_end_controls_exact_inheritance():
    level, source, _ = _baseline()
    # The earliest arrival is frame 12, but the edit interval continues to 22.
    # Changing frame 15 for the next splice must not break earlier inheritance.
    modified = list(source)
    modified[15] = InputFrame(left=True)
    modified = tuple(modified)
    stages = [UserSpliceStage('a', EndpointGoal(22, 'earliest-arrival',
                                              target_region=(70, 74, 130, 140)), 0, 22),
              UserSpliceStage('b', EndpointGoal(25, 'min-x'), 13, 25)]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [source], 'b': [modified]},
                          saved_final_frames=source, summary_only=True,
                          progress=log.append)
    row = _summary(log, 'a')
    assert 'splice: frame 12;' in row
    assert "later 1/1 exact (last 'b')" in row
    assert 'first mismatch' not in row
    assert 'in best (same input prefix)' in row


def test_implicit_tail_and_jump_trigger_metadata_do_not_create_false_mismatch():
    reference = (InputFrame(right=True), InputFrame(jump=True))
    longer = (InputFrame(right=True, jump_trigger=False),
              InputFrame(jump=True, jump_trigger=True), InputFrame(), InputFrame())
    assert us._replay_control_prefix(reference, 3) == us._replay_control_prefix(longer, 3)
    changed = list(longer)
    changed[2] = InputFrame(right=True)
    assert us._first_control_difference(us._replay_control_prefix(reference, 3),
                                        us._replay_control_prefix(changed, 3)) == 2


def test_live_known_search_parent_is_derived_even_if_prefix_changes(monkeypatch):
    level, source, _ = _baseline()
    saved = (InputFrame(left=True),) + source[1:]
    stages = [UserSpliceStage('a', EndpointGoal(10, 'min-x'), 0, 10),
              UserSpliceStage('b', EndpointGoal(20, 'min-x'), 11, 20)]

    def fake_search(_level, branch, stage, _config, _rng, **kwargs):
        if stage.name == 'a':
            return ((saved, 0),), 1, 1
        if stage.name != 'b' or not branch[0].left:
            return (), 0, 1
        modified = list(branch)
        modified[1] = InputFrame(left=True)
        candidate = tuple(modified)
        callback = kwargs.get('candidate_callback')
        if callback is not None:
            callback(candidate, stage.goal.target_frame)
        return ((candidate, 0),), 1, 1

    monkeypatch.setattr(us, '_search_stage', fake_search)
    logs = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          completion_policy='checkpoint',
                          saved_stage_candidates={'a': [saved]},
                          progress=logs.append)
    row = next(row for row in reversed(logs)
               if '[auto:user-splice:summary:' in row and "'a':" in row)
    assert 'later 0/1 exact, 1 derived' in row
    assert "first mismatch 'b' @frame 1" in row
    assert 'downstream gain:' not in row
