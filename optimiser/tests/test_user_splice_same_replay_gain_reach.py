"""Patch 181: persistent ancestry and full-physics propagation through all stages."""
from __future__ import annotations

from nv14_cli import (_load_user_splice_provenance, _load_user_splice_seed_trials,
                      _user_splice_provenance_path, _user_splice_trials_path,
                      _atomic_write_text)
from nv14_engine import InputFrame
from nv14_endpoint import EndpointGoal
from nv14_random_splice import RandomSpliceConfig
from nv14_user_splice import (UserSpliceStage, _checkpoint_prefix_id,
                              _replay_control_prefix, optimise_user_splices)
from tests.test_random_splice import _baseline
import hashlib
import json


def _summary(lines, name):
    return next(row for row in lines if '[auto:user-splice:summary:' in row
                and f'{name!r}:' in row)


def _stage(name, frame, objective):
    return UserSpliceStage(name, EndpointGoal(frame, objective), frame-4, frame)


def test_propagation_stops_at_later_checkpoint_that_loses_earlier_score():
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'max-x')]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [improved], 'b': [source]},
                          summary_only=True, progress=log.append)
    row = _summary(log, 'a')
    assert "propagation: +0f (better goal score) through 'a'" in row
    assert "stops 'b' (+0f (weaker score)" in row
    assert 'prefix:' not in row
    assert 'downstream gain:' not in row


def test_origin_is_kept_even_when_goal_is_lost_after_editing():
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'max-x')]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [improved], 'b': [source]},
                          saved_stage_provenance={'b': {
                              'source': 'splice a frontier 1',
                              'ancestors': {'a': _checkpoint_prefix_id(improved, 10)}
                          }},
                          summary_only=True, progress=log.append)
    row = _summary(log, 'a')
    assert "stops 'b'" in row
    assert 'origin retained; gain lost' in row
    assert 'winner from splice a frontier 1' in row
    end_row = _summary(log, 'b')
    assert 'source splice a frontier 1' in end_row


def test_no_provenance_does_not_invent_an_origin():
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'max-x')]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [improved], 'b': [source]},
                          summary_only=True, progress=log.append)
    assert 'source unrecorded' in _summary(log, 'a')


def test_attempt_without_adoption_is_reported_across_restarts():
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'max-x')]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [improved], 'b': [source]},
                          saved_stage_trials={'b': {'observed': True,
                              'sources': {'a': _checkpoint_prefix_id(improved, 10)}}},
                          summary_only=True, progress=log.append)
    assert 'tried; not adopted' in _summary(log, 'a')


def test_propagation_reaches_furthest_and_reports_first_gap():
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'max-x'),
              _stage('c', 25, 'max-x'), _stage('d', 30, 'max-x'),
              _stage('e', 35, 'max-x')]
    log = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=2, workers=1),
                          saved_stage_candidates={'a': [improved], 'b': [improved],
                                                  'c': [improved], 'd': [source],
                                                  'e': [improved]},
                          summary_only=True, progress=log.append)
    row = _summary(log, 'a')
    assert "through 'c'" in row
    assert "also retained at 'e' (nonconsecutive)" in row
    assert "stops 'd'" in row


def test_exact_prefix_identity_handles_implicit_neutral_tail_and_trigger():
    a = (InputFrame(right=True), InputFrame(jump=True))
    b = (InputFrame(right=True, jump_trigger=False),
         InputFrame(jump=True, jump_trigger=True), InputFrame(), InputFrame())
    assert _replay_control_prefix(a, 3) == _replay_control_prefix(b, 3)
    assert _checkpoint_prefix_id(a, 3) == _checkpoint_prefix_id(b, 3)


def test_provenance_sidecar_bound_to_actual_saved_movie_bytes(tmp_path):
    movie = tmp_path / '21-0_499.ltm'
    movie.write_bytes(b'old movie')
    path = _user_splice_provenance_path(movie)
    data = {'version': 1, 'source': 'splice 465 frontier 1',
            'ancestors': {'465': 'a' * 64},
            'movie_sha256': hashlib.sha256(movie.read_bytes()).hexdigest()}
    _atomic_write_text(path, json.dumps(data))
    outputs = {'499': (movie, None)}
    assert _load_user_splice_provenance(outputs)['499'] == data
    movie.write_bytes(b'updated by merge')
    assert '499' not in _load_user_splice_provenance(outputs)


def test_trial_records_remain_available_when_checkpoint_changes(tmp_path):
    movie = tmp_path / '21-0_end.ltm'
    record = {'version': 1, 'observed': True,
              'sources': {'499': 'c' * 64}}
    _atomic_write_text(_user_splice_trials_path(movie), json.dumps(record))
    assert _load_user_splice_seed_trials({'end': (movie, None)})['end'] == record


def test_known_descendant_keeps_score_after_modifying_earlier_inputs():
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    descendant = list(improved)
    descendant[1] = InputFrame(left=True)
    descendant = tuple(descendant)
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'min-x')]
    lines = []
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=1, workers=1),
                          saved_stage_candidates={'a': [improved], 'b': [descendant]},
                          saved_stage_provenance={'b': {
                              'source': 'splice a frontier 1',
                              'ancestors': {'a': _checkpoint_prefix_id(improved, 10)}
                          }},
                          progress=lines.append, summary_only=True)
    row = _summary(lines, 'a')
    assert "through 'b'" in row
    assert 'retained (modified)' in row
    assert 'stops' not in row


def test_search_records_actual_seed_and_descendants_after_edited_candidate(monkeypatch):
    import nv14_user_splice as us
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    descendant = list(improved)
    descendant[1] = InputFrame(left=True)
    descendant = tuple(descendant)
    stages = [_stage('a', 10, 'min-x'), _stage('b', 20, 'min-x')]
    tried = []
    metadata = []

    def quick_search(_level, branch, stage, _config, _rng, **kwargs):
        if stage.name == 'b' and branch[0].left:
            callback = kwargs.get('candidate_callback')
            if callback:
                callback(descendant, stage.goal.target_frame)
            return ((descendant, 0),), 1, 1
        return (), 0, 1

    monkeypatch.setattr(us, '_search_stage', quick_search)
    optimise_user_splices(level, source, stages,
                          RandomSpliceConfig(rounds=1, iterations=1, workers=1),
                          from_best='a', start_at='b',
                          saved_stage_candidates={'a': [improved]},
                          completion_policy='checkpoint',
                          stage_provenance_callback=lambda name, rec:
                              metadata.append((name, rec)),
                          stage_seed_callback=lambda name, parent, digest:
                              tried.append((name, parent, digest)))
    records = [rec for name, rec in metadata if name == 'b']
    assert records
    assert records[-1]['ancestors']['a'] == _checkpoint_prefix_id(improved, 10)
    assert 'splice a' in records[-1]['source']
    assert ('b', 'a', _checkpoint_prefix_id(improved, 10)) in tried


def test_frame_gain_survives_even_if_the_pixel_tiebreak_worsens():
    from types import SimpleNamespace
    from nv14_user_splice import _checkpoint_gain_survives
    evaluation = lambda frame, score: SimpleNamespace(
        feasible=True, frame=frame, objective_key=(frame, score))
    input_run = evaluation(100, 0)
    previous = evaluation(97, 0)
    assert _checkpoint_gain_survives(input_run, previous, evaluation(97, 20))
    assert not _checkpoint_gain_survives(input_run, previous, evaluation(98, -20))
    # Pixel-only improvements still require the scored objective to survive.
    previous = evaluation(100, -2)
    assert not _checkpoint_gain_survives(input_run, previous, evaluation(100, -1))
