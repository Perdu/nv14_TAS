"""Strict absolute stage and completion records survive replay reloads."""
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
def test_every_strict_gain_is_a_record(delta):
    previous = (218, 7.18394506)
    candidate = (218, previous[1] - delta)
    assert record_improves(candidate, previous)
    assert record_improves((candidate,), (previous,))
    assert not record_improves(previous, candidate)
    assert not record_improves(candidate, candidate)
    color = cli._AutoSavedBestColor(previous)
    assert color.new_absolute_best(candidate)
    assert not color.new_absolute_best(candidate)
    assert not color.new_absolute_best(previous)
    assert record_improves((218, previous[1] - 1e-6), previous)
    assert record_improves((217, 1000), previous)
    assert not record_improves((219, 0), previous)


def test_primary_improvement_is_not_overruled_by_a_secondary_loss():
    import math
    previous = (7.18394506, 0.0)
    candidate = (math.nextafter(previous[0], -math.inf), 100.0)
    assert record_improves(candidate, previous)
    assert record_improves((candidate,), (previous,))
    assert not record_improves(previous, candidate)
    assert record_improves(candidate, None)


def _delayed(direct, ticks):
    return (InputFrame(),) * ticks + direct


@pytest.mark.parametrize('padding', [0, 3])
def test_incompatible_saved_completion_cannot_block_current_route(monkeypatch, padding):
    level, fast, _ = _baseline()
    source, candidate = _delayed(fast, 2), _delayed(fast, 1)
    original_controls = us._control_preserved
    # Model a different valid route's historical switch set. A physical
    # completion alone cannot establish the current route's best record.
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
    assert result.frames == candidate
    assert final[-1] == candidate
    assert fast not in final
    assert any('source route-control verification' in line for line in logs)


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


@pytest.mark.parametrize('direction', [1, 0, -1])
def test_hybrid_uses_strict_stage_and_completion_scores(monkeypatch, direction):
    from tests.test_completed_shift_cleanup import _completed_hold
    level, dirty, clean = _completed_hold()
    goal = EndpointGoal(len(dirty) - 1, 'max-x')
    stage = us.UserSpliceStage('end', goal, 0, goal.target_frame)
    original_stage = us._SpliceScoringEndpoint.evaluate
    original_verify = us.verify_trimmed_replay
    # Both replays are independently verified. Inject tiny exact score
    # differences at the comparisons, not in the native physics engine.
    def stage_score(self, frames):
        scored = original_stage(self, frames)
        if tuple(editable_frames(frames))[:len(clean)] == clean:
            delta = direction * 6.53699e-13
            return replace(scored, score=scored.score + delta, x=scored.x + delta)
        return scored
    def verify(world, frames, **kwargs):
        scored = original_verify(world, frames, **kwargs)
        if tuple(editable_frames(frames)) == clean:
            return replace(scored, pre_finish_exit_distance=scored.pre_finish_exit_distance - direction * 2.90967e-11)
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
    if direction > 0:
        assert result.improvements == 1
        assert result.frames == clean
        assert stage_saves and session_saves and final_saves == [clean]
        assert any('new absolute best' in line for line in logs)
        assert any('improved verified final replay' in line for line in logs)
    else:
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


def _two_control_routes():
    """Two real completions, one of which activates an additional exit switch."""
    from nv14_engine import APP_NUM_GRIDCOLS, APP_NUM_GRIDROWS, parse_level_string
    from nv14_random_splice import _control_preserved
    cells = ['0'] * (APP_NUM_GRIDCOLS * APP_NUM_GRIDROWS)
    for x in range(APP_NUM_GRIDCOLS):
        cells[x * APP_NUM_GRIDROWS + 5] = '1'
    level = parse_level_string(''.join(cells) +
                               '|5^60,134!11^140,134,60,134!11^300,134,30,134')
    fast = (InputFrame(right=True),) * 29
    compatible = (InputFrame(left=True),) * 20 + (InputFrame(right=True),) * 36
    source = _delayed(compatible, 4)
    evaluations = [verify_trimmed_replay(level, body) for body in (fast, compatible, source)]
    assert [e.finish_tick for e in evaluations] == [29, 56, 60]
    assert not _control_preserved(evaluations[2], evaluations[0])
    assert _control_preserved(evaluations[2], evaluations[1])
    return level, fast, compatible, source


def test_real_incompatible_end_checkpoint_and_frontier_not_reused(monkeypatch):
    level, fast, compatible, source = _two_control_routes()
    stages = [us.UserSpliceStage('end', EndpointGoal(45, 'max-x'), 0, 45)]
    seen, saves, logs = [], [], []

    def search(_level, body, *args, **kwargs):
        seen.append(tuple(body))
        return (((compatible, 45),), 1, 1)

    monkeypatch.setattr(us, '_search_stage', search)
    result = us.optimise_user_splices(
        level, source, stages, RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        completion_policy='complete', single_input_seed=True,
        saved_final_frames=source, saved_stage_candidates={'end': [fast]},
        saved_stage_frontiers={'end': [fast]},
        best_callback=saves.append, progress=logs.append)
    assert result.frames == compatible
    assert saves == [compatible]
    assert seen and all(body[:len(fast)] != fast for body in seen)
    assert any("saved 'end' completion fails" in line for line in logs)
    assert any('ignored completed checkpoint failing source route controls' in line for line in logs)


def test_real_incompatible_saved_final_not_promoted_as_seed(monkeypatch):
    level, fast, compatible, source = _two_control_routes()
    seen, saves = [], []
    stages = [us.UserSpliceStage('helper', EndpointGoal(20, 'max-x'), 0, 20)]
    def search(_level, body, *args, **kwargs):
        seen.append(tuple(body))
        return (), 0, 1
    monkeypatch.setattr(us, '_search_stage', search)
    result = us.optimise_user_splices(
        level, source, stages, RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        saved_final_frames=fast, saved_stage_candidates={'helper': [fast]},
        saved_stage_frontiers={'helper': [fast]}, best_callback=saves.append)
    assert result.frames == source
    assert saves == [source]
    assert seen and all(body[:len(fast)] != fast for body in seen)


def test_real_recovery_filters_both_replay_formats_before_ranking(tmp_path):
    level, fast, compatible, source = _two_control_routes()
    refs = cli._completed_route_references(level, [source])
    companion = tmp_path / 'record.txt'
    rejected = []
    companion.write_text(encode_complex_replay(fast))
    assert cli._recover_saved_completion(
        level, compatible, None, companion, route_references=refs,
        on_incompatible=lambda: rejected.append(True)) == compatible
    assert rejected
    companion.write_text(encode_complex_replay(compatible))
    assert cli._recover_saved_completion(level, fast, None, companion,
                                         route_references=refs) == compatible
    # An explicitly supplied alternate source has its own control contract.
    both = cli._completed_route_references(level, [source, fast])
    assert cli._recover_saved_completion(level, fast, None, companion,
                                         route_references=both) == fast


@pytest.mark.parametrize('final_pass', [False, True])
def test_global_auto_rejects_real_incompatible_seeds_and_winners(tmp_path, monkeypatch, final_pass):
    from types import SimpleNamespace
    from nv14_auto import AutoCandidate
    from tests.test_multisplicer_inter_round_auto import _args
    from tests.test_user_splice_list_summary import _write_combined
    level, fast, compatible, source = _two_control_routes()
    input_path, output, companion = [tmp_path / name for name in ('input.txt', 'output.txt', 'packed.txt')]
    _write_combined(input_path, level, source)
    _write_combined(output, level, fast)
    companion.write_text(encode_complex_replay(fast) + '\n')
    old_output, old_companion = output.read_bytes(), companion.read_bytes()
    loaded = cli._load_source(input_path, levels_file_path=None,
                              explicit_level_id=None, ltm_postroll=None)
    promoted, seen = [], []

    def campaign(world, body, config, **kwargs):
        seen.append(body)
        rejected = AutoCandidate((*fast, InputFrame()), verify_trimmed_replay(world, fast), 'wrong route')
        accepted = AutoCandidate((*compatible, InputFrame()), verify_trimmed_replay(world, compatible), 'right route')
        kwargs['best_callback'](rejected)
        kwargs['best_callback'](accepted)
        return SimpleNamespace(result=SimpleNamespace(best=rejected), completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    winner = cli._run_inter_round_multisplicer_auto(
        level, [fast, source], args=_args(), source=loaded, output_path=output,
        replay_output_path=companion, level_identifier='test', color=False,
        round_number=1, final_pass=final_pass, route_inputs=(source,),
        stage_promotion=lambda body: promoted.append(body) or ())
    assert seen == [source]
    assert winner == compatible and promoted == [compatible]
    assert tuple(editable_frames(cli.decode_complex_replay(companion.read_text()).frames)) == compatible
    assert next(tmp_path.glob('output.txt.incompatible-route.*.bak')).read_bytes() == old_output
    assert next(tmp_path.glob('packed.txt.incompatible-route.*.bak')).read_bytes() == old_companion


def test_cli_restores_compatible_record_without_new_search_gain(tmp_path, monkeypatch, capsys):
    from tests.test_user_splice_list_summary import _write_combined
    level, fast, compatible, source = _two_control_routes()
    input_path, output, companion = [tmp_path / name for name in ('input.txt', 'output.txt', 'packed.txt')]
    _write_combined(input_path, level, source)
    _write_combined(output, level, fast)
    companion.write_text(encode_complex_replay(compatible) + '\n')
    initial = output.read_bytes(), companion.read_bytes()
    goal = tmp_path / 'end.txt'
    goal.write_text('[local]\nobjective="max-x"\ntarget-frame=45\nrange="0:45"\n')
    monkeypatch.setattr(us, '_search_stage', lambda *args, **kw: ((), 0, 1))
    monkeypatch.setattr('sys.argv', ['optimize_replay.py', 'hybrid', str(input_path),
        '--goal-config', str(goal), '--output', str(output), '--replay-output', str(companion),
        '--workers', '1', '--auto-runs', '1', '--no-propagation', '--no-inter-round-auto'])
    cli.main()
    assert tuple(editable_frames(cli.decode_complex_replay(
        cli.parse_combined_level_replay(output.read_text()).replay_string).frames)) == compatible
    assert next(tmp_path.glob('output.txt.incompatible-route.*.bak')).read_bytes() == initial[0]
    assert next(tmp_path.glob('packed.txt.incompatible-route.*.bak')).read_bytes() == initial[1]
    assert 'not a new improvement' in capsys.readouterr().out


def test_partial_route_phase_keeps_original_completed_control_contract(monkeypatch):
    level, fast, compatible, source = _two_control_routes()
    stages = [us.UserSpliceStage('helper', EndpointGoal(45, 'max-x'), 0, 45)]
    refs = cli._completed_route_references(level, [source])
    seen, saves = [], []
    def search(_level, body, *args, **kwargs):
        seen.append(tuple(body))
        return (((compatible, 45),), 1, 1)
    monkeypatch.setattr(us, '_search_stage', search)
    result = us.optimise_user_splices(
        level, source[:20], stages, RandomSpliceConfig(rounds=1, iterations=1, workers=1),
        completion_policy='checkpoint', completion_route_references=refs,
        saved_final_frames=fast, saved_stage_candidates={'helper': [fast]},
        best_callback=saves.append)
    assert result.frames == compatible
    assert saves == [compatible]
    assert seen and all(body[:len(fast)] != fast for body in seen)
