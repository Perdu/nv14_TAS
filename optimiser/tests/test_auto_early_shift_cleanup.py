"""Whole-run Auto must clean actual mutation parents, not just output files."""
from dataclasses import replace

import nv14_auto as auto
from nv14_auto_parallel import optimise_autonomous_campaign
from nv14_engine import InputFrame
from nv14_replay import _same_physics_trace
from tests.test_completed_shift_cleanup import _completed_hold, _assert_equivalent


def _search(level, body, **kwargs):
    config = auto.AutoConfig(iterations=10, **kwargs)
    prepared = auto._prepare_autonomous_search(level, body, config, None)
    return auto._AutonomousSearch(level, config, prepared, None, None)


def _candidate(level, body, *, padding=0):
    return auto.AutoCandidate(
        body + (InputFrame(),) * (padding + 1),
        auto.evaluate_replay_with_sentinel(level, body), 'test',
    )


def test_source_is_clean_before_retime_and_jump_planning():
    level, dirty, expected = _completed_hold()
    search = _search(level, dirty)
    assert search.source_body == expected
    assert search.baseline.frames == expected
    assert search.reference_working == expected + (InputFrame(),)
    assert search.baseline_eval.jump_edges == (2,)
    assert search.baseline.input_transitions == auto.input_transition_frames(expected)
    assert auto._jump_pulses(search.source_body) == ((2, 32),)
    assert search.counters['macro_evaluations'] == 0
    assert any('source Shift cleanup: removed 39' in line for line in search.diagnostics)
    _assert_equivalent(level, dirty, expected)


def test_cleaned_source_protects_immutable_range_and_preserves_workspace():
    level, dirty, expected = _completed_hold()
    protected = _search(level, dirty, range_start=3)
    assert protected.source_body == dirty
    highscore = _search(level, dirty, objective='highscore', max_extra_ticks=80)
    assert highscore.source_working == expected + (InputFrame(),) * 81
    assert highscore.baseline.frames == expected
    assert highscore.baseline_eval.finish_tick == len(dirty)


def test_reference_and_live_best_are_cleaned_before_promotion():
    level, dirty, expected = _completed_hold()
    search = _search(level, (InputFrame(),) * 5 + dirty)
    callbacks = []
    search.best_callback = callbacks.append
    result = search._consider(dirty + (InputFrame(),), origin='test',
                              parent=search.baseline, description='faster', phase='beam')
    assert result.frames == expected
    assert search.best.frames == expected
    assert search.reference_working == expected + (InputFrame(),)
    assert callbacks[0].frames == expected
    assert callbacks[0].evaluation.jump_edges == (2,)
    assert callbacks[0].replay_key == auto._frame_key(callbacks[0].working_frames)
    assert search.counters['macro_evaluations'] == 1
    _assert_equivalent(level, dirty, expected)


def test_ordinary_candidate_only_cleaned_when_selected_and_cached(monkeypatch):
    level, dirty, expected = _completed_hold()
    search = _search(level, expected)
    original = auto._clean_shift_with_evaluation
    calls = []
    def counted(*args, **kwargs):
        calls.append(args[1])
        return original(*args, **kwargs)
    monkeypatch.setattr(auto, '_clean_shift_with_evaluation', counted)
    candidate = search._consider(dirty + (InputFrame(),), origin='test',
                                 parent=search.baseline, description='same score', phase='beam')
    assert candidate.frames == dirty
    assert not calls
    search.beam = [candidate]
    cleaned = search._clean_selected_parent(candidate)
    assert cleaned.frames == expected
    assert search.beam[0] is cleaned
    assert cleaned.evaluation.jump_edges == (2,)
    assert cleaned.input_transitions == auto.input_transition_frames(expected)
    assert cleaned.replay_key == auto._frame_key(cleaned.working_frames)
    assert search._clean_selected_parent(cleaned) is cleaned
    assert search._clean_search_parent(candidate).frames == expected
    assert len(calls) == 1
    assert search.counters['macro_evaluations'] == 1


def test_incomplete_repair_parent_is_not_cleaned(monkeypatch):
    level, dirty, expected = _completed_hold()
    search = _search(level, expected)
    incomplete = _candidate(level, dirty[:40])
    assert not incomplete.output_valid
    def forbidden(*args, **kwargs):
        raise AssertionError('incomplete frontier must keep its repair inputs')
    monkeypatch.setattr(auto, '_clean_shift_with_evaluation', forbidden)
    assert search._clean_selected_parent(incomplete) is incomplete


def test_highscore_parent_cleanup_preserves_padding():
    level, dirty, expected = _completed_hold()
    search = _search(level, expected, objective='highscore', max_extra_ticks=80)
    parent = _candidate(level, dirty, padding=80)
    cleaned = search._clean_search_parent(parent)
    assert cleaned.frames == expected
    assert cleaned.working_frames == expected + (InputFrame(),) * 81
    assert cleaned.evaluation.finish_tick == len(expected)


def test_parallel_founders_and_survivors_are_canonicalised():
    level, dirty, expected = _completed_hold()
    config = auto.AutoConfig(iterations=1, beam_width=2, seed=3,
                             max_retime=1, repair_local_limit=1,
                             repair_campaign_local_limit=1)
    result = optimise_autonomous_campaign(level, dirty, config,
                                           workers=2, runs=2)
    checked = auto.verify_trimmed_replay(level, result.result.frames)
    assert checked.valid
    assert len(result.result.frames) <= len(expected)
    # Any later successful jump mutation is allowed, but useless holds are not.
    from nv14_replay import clean_ineffective_air_jumps
    assert clean_ineffective_air_jumps(level, result.result.frames,
                                      completed_run=True) == result.result.frames


def test_native_fast_trace_comparison_matches_materialised_reference():
    level, dirty, clean = _completed_hold()
    original = auto.verify_trimmed_replay(level, dirty)
    checked = auto.verify_trimmed_replay(level, clean)
    for preserve in (False, True):
        kwargs = dict(body_length=len(dirty), preserve_boundary=preserve)
        assert _same_physics_trace(original, checked, **kwargs) == _same_physics_trace(
            replace(original, trace=tuple(original.trace)),
            replace(checked, trace=tuple(checked.trace)), **kwargs)
        assert _same_physics_trace(original, checked, **kwargs) is (not preserve)


def test_failed_air_presses_removed_before_initial_repair_plans():
    from tests.test_auto import _running_exit_level
    level = _running_exit_level(exit_x=280)
    workspace = tuple(InputFrame(right=True, jump=i in (2, 6, 9, 10, 12, 16, 20, 30))
                      for i in range(160))
    evaluation = auto.evaluate_replay_with_sentinel(level, workspace)
    dirty = workspace[:evaluation.finish_tick]
    search = _search(level, dirty)
    assert auto._jump_pulses(search.source_body) == ((2, 2),)
    assert search.baseline_eval.missed_jump_edges == ()
    assert len(auto._jump_pulses(dirty)) > 1
    _assert_equivalent(level, dirty, search.source_body)


def test_beam_mutation_receives_clean_parent_and_deduplicates(monkeypatch):
    level, dirty, expected = _completed_hold()
    search = _search(level, expected)
    dirty_parent = _candidate(level, dirty)
    search.best = dirty_parent
    search.beam = [search.baseline, dirty_parent]
    calls = []
    def mutate(parent, kind):
        calls.append(parent)
        search.counters['macro_evaluations'] += 1
        return True
    monkeypatch.setattr(search, '_run_beam_iteration', mutate)
    search._run_beam_phase()
    assert calls and all(parent.frames == expected for parent in calls)
    assert search.beam == [search.baseline]
    assert search.best.frames == expected
    assert search._shift_cleanup_checks == 1
