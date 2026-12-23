"""Terminal Auto exports must not bypass verified Shift canonicalisation."""
from types import SimpleNamespace
import sys

import pytest

import nv14_cli as cli
from nv14_auto import AutoCandidate, evaluate_replay_with_sentinel, verify_trimmed_replay
from nv14_engine import InputFrame
from nv14_replay import (
    clean_ineffective_air_jumps, decode_complex_replay, editable_frames,
    encode_complex_replay, parse_combined_level_replay,
)
from tests.test_auto import _running_exit_level
from tests.test_multisplicer_inter_round_auto import _args


def _completed_hold():
    level = _running_exit_level(exit_x=280)
    workspace = tuple(InputFrame(right=True, jump=i >= 2) for i in range(160))
    dirty = workspace[:evaluate_replay_with_sentinel(level, workspace).finish_tick]
    expected = tuple(InputFrame(right=True, jump=2 <= i < 33) for i in range(len(dirty)))
    assert len(dirty) == 72
    assert verify_trimmed_replay(level, dirty).successful_jumps == (2,)
    return level, dirty, expected


def _assert_equivalent(level, dirty, clean):
    from dataclasses import replace
    a, b = (verify_trimmed_replay(level, frames) for frames in (dirty, clean))
    assert a.finish_tick == b.finish_tick
    assert a.pre_finish_exit_distance == b.pre_finish_exit_distance
    assert a.successful_jumps == b.successful_jumps
    assert a.route_control_events == b.route_control_events
    assert a.final_gold_mask == b.final_gold_mask
    assert a.gold_bonus_ticks == b.gold_bonus_ticks
    assert [replace(p, previous_jump_held=False) for p in a.trace] == [
        replace(p, previous_jump_held=False) for p in b.trace]


def _write_input(path, level, frames):
    path.write_text(f'$test#author##{level.source_level_string}#'
                    f'{encode_complex_replay(frames)}#\n')
    return path


def _read_output(path):
    return tuple(editable_frames(decode_complex_replay(
        parse_combined_level_replay(path.read_text()).replay_string).frames))


def test_terminal_hold_cleaned_only_for_verified_completed_run():
    level, dirty, expected = _completed_hold()
    assert clean_ineffective_air_jumps(level, dirty) == dirty
    clean = clean_ineffective_air_jumps(level, dirty, completed_run=True)
    assert clean == expected
    _assert_equivalent(level, dirty, clean)
    assert clean_ineffective_air_jumps(level, clean, completed_run=True) == clean
    assert clean_ineffective_air_jumps(level, dirty[:-1], completed_run=True) == dirty[:-1]
    # Nor may a completed-run cleanup touch a hold spanning an immutable range.
    assert clean_ineffective_air_jumps(level, dirty, completed_run=True,
                                       editable_ranges=((3, 71),)) == dirty
    assert clean_ineffective_air_jumps(level, dirty + (InputFrame(),),
                                       completed_run=True) == dirty + (InputFrame(),)


def test_completed_run_removes_separate_failed_air_presses():
    level = _running_exit_level(exit_x=280)
    workspace = tuple(InputFrame(right=True, jump=i in (2, 6, 9, 10, 12, 16, 20, 30))
                      for i in range(160))
    dirty = workspace[:evaluate_replay_with_sentinel(level, workspace).finish_tick]
    clean = clean_ineffective_air_jumps(level, dirty, completed_run=True)
    assert [i for i, frame in enumerate(clean) if frame.jump] == [2]
    _assert_equivalent(level, dirty, clean)


@pytest.mark.parametrize('final_pass', [False, True])
def test_global_auto_cleans_saved_and_propagated_winner(tmp_path, monkeypatch, final_pass):
    level, dirty, expected = _completed_hold()
    slow = (InputFrame(),) * 5 + dirty
    verify_trimmed_replay(level, slow)
    src = _write_input(tmp_path / 'source.txt', level, slow)
    source = cli._load_source(src, levels_file_path=None, explicit_level_id=None, ltm_postroll=None)
    output, packed = tmp_path / 'best.txt', tmp_path / 'best.replay.txt'
    promoted = []

    def campaign(world, frames, config, **kwargs):
        assert frames == slow
        candidate = AutoCandidate((*dirty, InputFrame()),
                                  verify_trimmed_replay(world, dirty), 'dirty winner')
        kwargs['best_callback'](candidate)
        # Verify the live on-disk checkpoint, not just the final return value.
        assert _read_output(output) == expected
        assert tuple(editable_frames(decode_complex_replay(packed.read_text().strip()).frames)) == expected
        kwargs['best_callback'](candidate)
        return SimpleNamespace(result=SimpleNamespace(best=candidate),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    winner = cli._run_inter_round_multisplicer_auto(
        level, [slow], args=_args('--iterations', '1', '--workers', '1'), source=source,
        output_path=output, replay_output_path=packed, level_identifier='test',
        color=False, round_number=1, final_pass=final_pass,
        stage_promotion=lambda frames: promoted.append(frames) or ('end',))
    assert winner == expected
    assert promoted == [expected]
    _assert_equivalent(level, dirty, winner)


@pytest.mark.parametrize('protected', [False, True])
def test_standalone_auto_final_export_cleans_only_editable_holds(tmp_path, monkeypatch, protected):
    level, dirty, expected = _completed_hold()
    src = _write_input(tmp_path / 'source.txt', level, dirty)
    output = tmp_path / 'best.txt'
    real_campaign = cli.optimise_autonomous_campaign

    def campaign(*args, **kwargs):
        result = real_campaign(*args, **kwargs)
        # Exercise the live export as well as the final writer, with the
        # exact same verified dirty candidate and explicit range settings.
        kwargs['best_callback'](result.result.best)
        assert _read_output(output) == (dirty if protected else expected)
        return result

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', 'auto', str(src), '--iterations', '0', '--workers', '1',
        '--output', str(output), *(['--range', '3:'] if protected else []),
    ])
    cli.main()
    assert _read_output(output) == (dirty if protected else expected)
    _assert_equivalent(level, dirty, _read_output(output))


def test_named_splice_completed_final_export_uses_terminal_cleanup(tmp_path, monkeypatch):
    import nv14_user_splice as us
    level, dirty, expected = _completed_hold()
    slow = (InputFrame(),) * 5 + dirty
    src = _write_input(tmp_path / 'source.txt', level, slow)
    output = tmp_path / 'best.txt'
    goals = tmp_path / 'goals'
    goals.mkdir()
    (goals / 'end.txt').write_text('[local]\nobjective="max-x"\ntarget-frame=60\nrange="0:60"\n')
    cfg = tmp_path / 'config.toml'
    cfg.write_text('[auto]\nsplice-files=["end"]\nsplice-iterations=1\nsplice-rounds=1\nruns=1\n')

    def search(world, frames, stages, config, **kwargs):
        kwargs['best_callback'](dirty)
        assert _read_output(output) == expected
        return us.UserSpliceResult(dirty, 1, 1, 1)

    monkeypatch.setattr(us, 'optimise_user_splices', search)
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', 'auto', str(src), '--config', str(cfg),
        '--auto-splice-directory', str(goals), '--output', str(output),
        '--workers', '1', '--no-inter-round-auto',
    ])
    cli.main()
    assert _read_output(output) == expected
    _assert_equivalent(level, dirty, _read_output(output))


@pytest.mark.parametrize('mode', ['auto', 'local'])
def test_endpoint_exports_clean_pre_goal_hold_and_preserve_suffix(tmp_path, monkeypatch, mode):
    from nv14_endpoint import EndpointGoal, verify_endpoint
    from nv14_population import PopulationCandidate, PopulationResult
    from tests.test_trailing_shift_cleanup import _held_jump_tail
    level, held = _held_jump_tail()
    # A second hold is intentionally after the goal and must be left alone.
    dirty = held + (InputFrame(jump=True),) * 5 + (InputFrame(),)
    expected = tuple(InputFrame(jump=2 <= i < 33) for i in range(len(held))) + dirty[len(held):]
    goal = EndpointGoal(60, 'min-x')
    scored = verify_endpoint(level, dirty, goal)
    assert scored.feasible
    src = _write_input(tmp_path / 'source.txt', level, dirty)
    output = tmp_path / 'best.txt'
    candidate = PopulationCandidate(frames=dirty, evaluation=scored)
    if mode == 'auto':
        def search(*args, best_callback, **kwargs):
            best_callback(candidate)
            assert _read_output(output) == expected
            return candidate, candidate, 1
        monkeypatch.setattr(cli, 'optimise_auto_endpoint_campaign', search)
        extra = []
    else:
        import nv14_population
        def search(*args, best_callback, **kwargs):
            assert best_callback(candidate)
            assert _read_output(output) == expected
            return PopulationResult(candidates=(candidate,), baseline=scored,
                rounds=1, evaluations=1, stagnant_rounds=0, worker_count=1, seed=1)
        monkeypatch.setattr(nv14_population, 'optimise_local_population', search)
        extra = ['--search', 'population']
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', mode, str(src), '--objective', 'min-x',
        '--target-frame', '60', '--range', '0:60', '--iterations', '1',
        '--workers', '1', '--output', str(output), *extra,
    ])
    cli.main()
    assert _read_output(output) == expected
    assert verify_endpoint(level, expected, goal, expected=scored).feasible


def test_global_auto_ltm_stage_companion_keeps_neutral_completion_tail(tmp_path, monkeypatch):
    import nv14_user_splice as us
    from nv14_ltm import LtmMovie, LEVEL_DATABASE_NAME
    from tests.test_ltm import _basic_config, _write_ltm

    level = _running_exit_level(exit_x=280)
    workspace = tuple(InputFrame(right=i < 60, jump=i >= 2) for i in range(160))
    dirty = workspace[:evaluate_replay_with_sentinel(level, workspace).finish_tick]
    expected = tuple(InputFrame(right=i < 60, jump=2 <= i < 33)
                     for i in range(len(dirty)))
    assert len(dirty) == 72 and not expected[-1].right and not expected[-1].jump
    _assert_equivalent(level, dirty, expected)
    slow = (InputFrame(),) * 5 + dirty
    verify_trimmed_replay(level, slow)
    rows = ['|', '|K20|'] + [
        '|Kffe1:ff53|' if f.jump and f.right else '|Kffe1|' if f.jump
        else '|Kff53|' if f.right else '|' for f in slow
    ] + ['|Mpost:0|', '|Mpost:1|', '|Mpost:2|']
    src = _write_ltm(tmp_path / '00-0.ltm', ('\n'.join(rows) + '\n').encode(),
                     config=_basic_config(frame_count=len(rows)))
    database = tmp_path / LEVEL_DATABASE_NAME
    database.write_text(f'$00-0 Test#tests##{level.source_level_string}#\n')
    goals = tmp_path / 'goals'
    goals.mkdir()
    (goals / 'first.txt').write_text('[local]\nobjective="max-x"\ntarget-frame=10\nrange="0:10"\n')
    (goals / 'end.txt').write_text('[local]\nobjective="max-x"\ntarget-frame=60\nrange="0:60"\n')
    cfg = tmp_path / 'config.toml'
    cfg.write_text('[auto]\nsplice-files=["first","end"]\nsplice-iterations=1\nsplice-rounds=1\nruns=1\n')
    output, packed = tmp_path / 'optim.ltm', tmp_path / '00-0.txt'
    monkeypatch.setattr(us, 'optimise_user_splices',
                        lambda _level, frames, stages, config, **kwargs:
                        us.UserSpliceResult(tuple(frames), 0, 0, 0))

    def campaign(world, frames, config, **kwargs):
        assert frames == slow
        winner = AutoCandidate((*dirty, InputFrame()),
                               verify_trimmed_replay(world, dirty), 'dirty winner')
        kwargs['best_callback'](winner)
        return SimpleNamespace(result=SimpleNamespace(best=winner),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', 'auto', str(src), '--config', str(cfg),
        '--levels-file', str(database), '--auto-splice-directory', str(goals),
        '--output', str(output), '--replay-output', str(packed), '--workers', '1',
    ])
    cli.main()
    for movie_path, text_path in ((output, packed),
                                  (tmp_path / 'optim_end.ltm', tmp_path / '00-0_end.txt')):
        movie = LtmMovie.load(movie_path)
        # Raw LTM inference cannot distinguish coasting from post-roll.
        assert len(movie.replay_frames) == 60
        assert tuple(editable_frames(cli._probe_auto_ltm_completion_tail(level, movie))) == expected
        saved = tuple(editable_frames(decode_complex_replay(text_path.read_text().strip()).frames))
        assert saved == expected
        _assert_equivalent(level, dirty, saved)


def test_terminal_goal_can_clean_hold_crossing_exit_without_editing_suffix():
    level, dirty, expected = _completed_hold()
    finish = len(dirty)
    tail = (InputFrame(right=True, jump=True),) * 8
    padded = dirty + tail
    assert evaluate_replay_with_sentinel(level, padded).finish_tick == finish
    clean = clean_ineffective_air_jumps(
        level, padded, editable_ranges=((0, finish),),
        terminal_goal_frame=finish)
    expected_padded = expected + (InputFrame(right=True),) + tail[1:]
    assert clean == expected_padded
    assert clean[finish + 1:] == padded[finish + 1:]
    _assert_equivalent(level, dirty, clean[:finish])
    # Canonical terminal body, even if the last serialized key is held.
    assert clean_ineffective_air_jumps(
        level, dirty, editable_ranges=((0, finish),),
        terminal_goal_frame=finish) == expected
    # A range that starts inside the pulse is still protected.
    assert clean_ineffective_air_jumps(
        level, padded, editable_ranges=((3, finish),),
        terminal_goal_frame=finish) == padded
    # An earlier live splice may not rewrite crossing pulses.
    assert clean_ineffective_air_jumps(
        level, padded, editable_ranges=((0, 60),),
        terminal_goal_frame=60) == padded


def test_standalone_hybrid_cleans_final_and_named_end_outputs(tmp_path, monkeypatch):
    import nv14_user_splice as us
    from nv14_endpoint import EndpointGoal, EndpointEvaluator
    from nv14_objectives import resolve_interaction_target

    level, dirty, expected = _completed_hold()
    finish = len(dirty)
    padded = dirty + (InputFrame(right=True, jump=True),) * 8
    slow = (InputFrame(),) * 2 + padded[:-2]
    assert evaluate_replay_with_sentinel(level, slow).finish_tick == finish + 2
    goal_path = tmp_path / 'end.txt'
    goal_path.write_text('[local]\nobjective="earliest-interaction"\n'
                         'target-object="exit:0.door"\n'
                         'secondary-objective="min-exit-distance"\n'
                         'target-frame=79\nrange="0:79"\n')
    goal = EndpointGoal(79, 'earliest-interaction',
                        interaction_target=resolve_interaction_target(level, 'exit:0.door'),
                        secondary_objective='min-exit-distance')
    assert EndpointEvaluator(level, goal).evaluate(padded).frame == finish
    source_path = _write_input(tmp_path / 'source.txt', level, slow)
    output = tmp_path / 'best.txt'
    monkeypatch.setattr(us, '_search_stage',
                        lambda *a, **k: (((padded, finish),), 1, 1))
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', 'hybrid', str(source_path),
        '--goal-config', str(goal_path), '--output', str(output),
        '--workers', '1', '--iterations', '1',
    ])
    cli.main()
    for path in (output, tmp_path / 'best_end.txt', tmp_path / 'best_end.session.txt'):
        saved = _read_output(path)
        # All three publications keep the user's tail and remove only the
        # verified inert portion of Shift before / at actual completion.
        assert saved[:finish] == expected
        assert not saved[finish].jump
        assert saved[finish + 1:] == slow[finish + 1:]
        assert evaluate_replay_with_sentinel(level, saved).finish_tick == finish


def test_terminal_endpoint_output_allows_only_shift_latch_to_differ():
    from dataclasses import replace
    from nv14_endpoint import EndpointGoal, verify_endpoint
    from nv14_objectives import resolve_interaction_target

    level, dirty, expected = _completed_hold()
    finish = len(dirty)
    padded = dirty + (InputFrame(right=True, jump=True),) * 8
    goal = EndpointGoal(
        79, 'earliest-interaction',
        interaction_target=resolve_interaction_target(level, 'exit:0.door'),
        secondary_objective='min-exit-distance')
    evaluation = verify_endpoint(level, padded, goal)
    cleaned, checked = cli._clean_verified_endpoint_output(
        level, padded, goal, evaluation, editable_ranges=((0, 79),),
        python_resimulate=True)
    assert cleaned[:finish] == expected
    assert not cleaned[finish].jump
    assert cleaned[finish + 1:] == padded[finish + 1:]
    assert checked.objective_key == evaluation.objective_key
    # Ordinary strict verification still rejects the altered held-key state.
    with pytest.raises(ValueError, match='state_key'):
        verify_endpoint(level, cleaned, goal, expected=evaluation)
    # Even explicitly allowed terminal cleanup may not change ANY other byte.
    key = bytearray(evaluation.state_key)
    key[16] ^= 1  # player x (first serialized double)
    with pytest.raises(ValueError, match='state_key'):
        verify_endpoint(level, cleaned, goal, expected=replace(evaluation, state_key=bytes(key)),
                        allow_terminal_shift_history_change=True)
