"""Absolute stage and completion records survive noise and replay reloads."""
from dataclasses import replace

import pytest

import nv14_cli as cli
import nv14_user_splice as us
from nv14_auto import evaluate_replay_with_sentinel, verify_trimmed_replay
from nv14_endpoint import EndpointGoal
from nv14_engine import InputFrame
from nv14_random_splice import RandomSpliceConfig
from nv14_replay import editable_frames, encode_complex_replay
from nv14_score import record_improves
from tests.test_random_splice import _baseline


@pytest.mark.parametrize('delta', [6.53699e-13, 2.90967e-11, 5e-10])
def test_noise_is_not_a_record(delta):
    previous = (218, 7.18394506)
    candidate = (218, previous[1] - delta)
    assert not record_improves(candidate, previous)
    assert not record_improves((candidate,), (previous,))
    assert not record_improves(previous, candidate)
    assert not cli._AutoSavedBestColor(previous).new_absolute_best(candidate)
    assert record_improves((218, previous[1] - 1e-6), previous)
    assert record_improves((217, 1000), previous)
    assert not record_improves((219, 0), previous)


def _delayed(direct, ticks):
    return (InputFrame(),) * ticks + direct


@pytest.mark.parametrize('padding', [0, 3])
def test_saved_completion_protects_record_even_with_new_input_controls(monkeypatch, padding):
    level, fast, _ = _baseline()
    source, candidate = _delayed(fast, 2), _delayed(fast, 1)
    original_controls = us._control_preserved
    # Model a different valid route's historical switch set. The current
    # input's controls still constrain new candidates, not the old record.
    def controls(reference, proposed):
        if proposed.finish_tick == len(fast):
            return False
        return original_controls(reference, proposed)
    monkeypatch.setattr(us, '_control_preserved', controls)
    monkeypatch.setattr(us, '_search_stage', lambda *a, **k: (((candidate, 10),), 1, 1))
    final, logs = [], []
    result = us.optimise_user_splices(
        level, source, [us.UserSpliceStage('end', EndpointGoal(10, 'max-x'), 0, 10)],
        RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        single_input_seed=True, completion_policy='complete',
        saved_final_frames=fast + (InputFrame(),) * padding,
        best_callback=final.append, progress=logs.append)
    assert result.frames == fast
    assert result.improvements == 0
    assert final == []
    assert not any('improved verified final replay' in line for line in logs)


def test_padded_saved_completion_and_companion_recovery(tmp_path):
    level, fast, _ = _baseline()
    slow = _delayed(fast, 1)
    companion = tmp_path / 'best.txt'
    companion.write_text(encode_complex_replay(fast) + '\n')
    assert cli._recover_saved_completion(level, slow, None, companion) == fast
    assert cli._recover_saved_completion(level, fast + (InputFrame(),) * 4,
                                         None, None) == fast
    assert cli._recover_saved_completion(level, fast[:4], None, companion) == fast


def test_real_ltm_neutral_coasting_record_is_recovered(tmp_path):
    from nv14_ltm import LtmMovie
    from tests.test_auto import _running_exit_level
    from tests.test_ltm import _basic_config, _write_ltm

    level = _running_exit_level(exit_x=280)
    workspace = tuple(InputFrame(right=i < 60, jump=2 <= i < 33) for i in range(160))
    finish = evaluate_replay_with_sentinel(level, workspace).finish_tick
    fast = workspace[:finish]
    assert finish == 72 and not fast[-1].right and not fast[-1].jump
    verify_trimmed_replay(level, fast)
    rows = ['|', '|K20|'] + [
        '|Kffe1:ff53|' if f.jump and f.right else '|Kffe1|' if f.jump
        else '|Kff53|' if f.right else '|' for f in fast
    ] + ['|Mpost:0|', '|Mpost:1|', '|Mpost:2|']
    path = _write_ltm(tmp_path / '00-0.ltm', ('\n'.join(rows) + '\n').encode(),
                      config=_basic_config(frame_count=len(rows)))
    movie = LtmMovie.load(path)
    assert len(movie.replay_frames) == 60
    assert cli._recover_saved_completion(level, movie.replay_frames, movie, None) == fast


def test_hybrid_does_not_save_numerical_only_gains(monkeypatch):
    from tests.test_completed_shift_cleanup import _completed_hold
    level, dirty, clean = _completed_hold()
    goal = EndpointGoal(len(dirty) - 1, 'max-x')
    stage = us.UserSpliceStage('end', goal, 0, goal.target_frame)
    original_stage = us._SpliceScoringEndpoint.evaluate
    original_verify = us.verify_trimmed_replay
    # Both replays are independently verified; inject observed-size numerical
    # differences at the record comparison, not in the native physics engine.
    def stage_score(self, frames):
        scored = original_stage(self, frames)
        if tuple(editable_frames(frames)) == clean:
            return replace(scored, score=scored.score + 6.53699e-13)
        return scored
    def verify(world, frames, **kwargs):
        scored = original_verify(world, frames, **kwargs)
        if tuple(editable_frames(frames)) == clean:
            return replace(scored, pre_finish_exit_distance=scored.pre_finish_exit_distance - 2.90967e-11)
        return scored
    monkeypatch.setattr(us._SpliceScoringEndpoint, 'evaluate', stage_score)
    monkeypatch.setattr(us, 'verify_trimmed_replay', verify)
    monkeypatch.setattr(us, '_search_stage', lambda *a, **k: (((clean, goal.target_frame),), 1, 1))
    stage_saves, session_saves, final_saves, logs = [], [], [], []
    result = us.optimise_user_splices(
        level, dirty, [stage], RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        single_input_seed=True, completion_policy='complete',
        saved_final_frames=dirty, saved_stage_candidates={'end': [dirty]},
        stage_best_callback=lambda *args: stage_saves.append(args),
        session_best_callback=lambda *args: session_saves.append(args),
        best_callback=final_saves.append, progress=logs.append)
    assert result.improvements == 0
    assert not stage_saves and not session_saves and not final_saves
    assert not any('new absolute best' in line or 'improved verified final replay' in line for line in logs)


def test_end_checkpoint_recovers_historical_218_frame_completion(monkeypatch):
    level, direct, _ = _baseline()
    saved = _delayed(direct, 189)
    candidate = _delayed(direct, 190)
    source = _delayed(direct, 191)
    assert [verify_trimmed_replay(level, r).finish_tick for r in (saved, candidate, source)] == [218, 219, 220]
    goal = EndpointGoal(210, 'max-x')
    stage = us.UserSpliceStage('end', goal, 0, 210)
    monkeypatch.setattr(us, '_search_stage', lambda *a, **k: (((candidate, 210),), 1, 1))
    final, logs = [], []
    result = us.optimise_user_splices(
        level, source, [stage], RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        single_input_seed=True, completion_policy='complete',
        saved_final_frames=source, saved_stage_candidates={'end': [saved]},
        best_callback=final.append, progress=logs.append)
    assert result.frames == saved
    assert result.improvements == 0
    assert final == [saved]  # repair the old WIP, never publish the 219f run
    assert any("restored verified saved 'end' completion (218 frames)" in line for line in logs)
    assert not any('improved verified final replay' in line for line in logs)


def test_hybrid_cli_reloads_completed_ltm_without_losing_record(tmp_path, monkeypatch):
    from nv14_ltm import LtmMovie, LEVEL_DATABASE_NAME
    from tests.test_auto import _running_exit_level
    from tests.test_ltm import _basic_config, _write_ltm

    level = _running_exit_level(exit_x=280)
    dirty = tuple(InputFrame(right=i < 60, jump=i >= 2) for i in range(72))
    clean = tuple(InputFrame(right=i < 60, jump=2 <= i < 33) for i in range(72))
    source = _delayed(dirty, 2)
    for r in (source, clean):
        verify_trimmed_replay(level, r)

    def write_movie(path, frames):
        rows = ['|', '|K20|'] + [
            '|Kffe1:ff53|' if f.jump and f.right else '|Kffe1|' if f.jump
            else '|Kff53|' if f.right else '|' for f in frames
        ] + ['|Mpost:0|', '|Mpost:1|', '|Mpost:2|']
        return _write_ltm(path, ('\n'.join(rows) + '\n').encode(),
                          config=_basic_config(frame_count=len(rows)))

    input_path = write_movie(tmp_path / '00-0.ltm', source)
    output = write_movie(tmp_path / 'best.ltm', clean)
    assert len(LtmMovie.load(output).replay_frames) == 60
    packed = tmp_path / 'best.txt'
    packed.write_text(encode_complex_replay(clean) + '\n')
    original = output.read_bytes(), packed.read_bytes()
    database = tmp_path / LEVEL_DATABASE_NAME
    database.write_text(f'$00-0 Test#tests##{level.source_level_string}#\n')
    goal = tmp_path / 'end.txt'
    goal.write_text('[local]\nobjective="max-x"\ntarget-frame=60\nrange="0:60"\n')
    observed = []
    real_optimise = us.optimise_user_splices
    def optimise(*args, **kwargs):
        assert kwargs['saved_final_frames'] == clean
        result = real_optimise(*args, **kwargs)
        observed.append(result)
        return result
    monkeypatch.setattr(us, 'optimise_user_splices', optimise)
    monkeypatch.setattr(us, '_search_stage', lambda *a, **k: ((), 0, 1))
    monkeypatch.setattr('sys.argv', ['optimize_replay.py', 'hybrid', str(input_path),
        '--goal-config', str(goal), '--levels-file', str(database), '--output', str(output),
        '--replay-output', str(packed), '--workers', '1', '--auto-runs', '1', '--no-propagation', '--no-inter-round-auto'])
    cli.main()
    assert observed and observed[0].frames == clean and observed[0].improvements == 0
    assert (output.read_bytes(), packed.read_bytes()) == original
