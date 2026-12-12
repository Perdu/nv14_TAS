"""Independent inclusive acquisition intervals for one or more drones."""
from dataclasses import replace

import pytest

from nv14_cli import parse_arguments, _drone_goal_kwargs
from nv14_endpoint import EndpointEvaluator, EndpointGoal, verify_endpoint
from nv14_engine import InputFrame
from nv14_population import PopulationConfig, optimise_local_population
from tests.test_no_drone_detection import scene


def test_independent_windows_and_native_reference_agree():
    level, frames = scene()
    goal = EndpointGoal(37, required_drone_events=((6, (20, 27)), (6, (27, 30))))
    evaluator = EndpointEvaluator(level, goal, frames, prefix_frame=30)
    result = evaluator.evaluate(frames)
    assert result.feasible and result.drone_detection_frames == (27, 27)
    assert result == evaluator.evaluate_reference(frames)
    verify_endpoint(level, frames, goal, result, python_resimulate=True)
    changed = list(frames)
    changed[27] = InputFrame() if frames[27] != InputFrame() else InputFrame(right=True)
    with pytest.raises(ValueError, match='immutable'):
        evaluator.evaluate(changed)
    missed = replace(goal, required_drone_events=((6, (27, 27)), (6, (28, 37))))
    evaluator = EndpointEvaluator(level, missed)
    result = evaluator.evaluate(frames)
    assert not result.feasible and result.drone_detection_frames == (27, None)
    assert result.missing_drone_indices == (1,)
    assert result == evaluator.evaluate_reference(frames)


def test_earliest_and_local_prefix():
    level, frames = scene()
    goal = EndpointGoal(37, 'earliest-arrival', target_region=(0, 800, 0, 600),
                        required_drone_events=((6, (20, 27)), (6, (27, 27))))
    evaluator = EndpointEvaluator(level, goal)
    result = evaluator.evaluate(frames)
    assert result.feasible and result.frame == 27
    assert result == evaluator.evaluate_reference(frames)
    config = PopulationConfig(iterations=1, rounds=1, workers=1, repair_steps=0, beam=4, seed=17)
    result = optimise_local_population(level, frames, goal=replace(goal, objective='max-x'),
                                       frame_ranges=((20, 37),), config=config)
    assert result.baseline.feasible and result.baseline.drone_detection_frames == (27, 27)


def test_splice_table_local_auto_and_cli(tmp_path):
    level, _ = scene()
    splice = tmp_path / 'splice.toml'
    splice.write_text('''[local]
search = "population"
target-frame = 37
objective = "max-x"
[[local.require-drone-detection]]
drone = "drone:0"
frames = "20:27"
[[local.require-drone-detection]]
drones = ["drone:0"]
frames = [27, 30]
''')
    local = parse_arguments(['local', 'run.txt', '--config', str(splice)])
    auto = parse_arguments(['auto', 'run.txt', '--goal-config', str(splice)])
    cli = parse_arguments(['local', 'run.txt', '--search', 'population', '--target-frame', '37',
                           '--require-drone-detection', 'drone:0@20:27',
                           '--require-drone-detection', 'drone:0@27:30'])
    for selectors in (local._mode_configs.local.require_drone_detection,
                      auto.auto_require_drone_detection, cli.require_drone_detection):
        assert _drone_goal_kwargs(level, selectors, None) == {
            'required_drone_events': ((6, (20, 27)), (6, (27, 30)))}
    with pytest.raises(ValueError, match='cannot combine'):
        _drone_goal_kwargs(level, cli.require_drone_detection, (0, 37))
    with pytest.raises(ValueError):
        EndpointGoal(37, required_drone_events=((6, (28, 38)),))


def test_two_actual_acquisitions_by_same_drone():
    level, frames = scene()
    goal = EndpointGoal(210, 'earliest-arrival', target_region=(0, 800, 0, 600),
                        required_drone_events=((6, (27, 27)), (6, (196, 196))))
    evaluator = EndpointEvaluator(level, goal)
    result = evaluator.evaluate(frames)
    assert result.feasible and result.frame == 196
    assert result.drone_detection_frames == (27, 196)
    assert result == evaluator.evaluate_reference(frames)
    verify_endpoint(level, frames, goal, result, python_resimulate=True)


def test_two_distinct_drones_different_intervals():
    from nv14_engine import parse_level_string
    level, frames = scene()
    level = parse_level_string(level.source_level_string + '!6^660,324,2,0,1,3',
                               simulate_enemies=True)
    goal = EndpointGoal(37, **_drone_goal_kwargs(level, ['drone:0@27:27', 'drone:1@19:19'], None))
    evaluator = EndpointEvaluator(level, goal)
    result = evaluator.evaluate(frames)
    assert result.feasible and result.drone_detection_frames == (27, 19)
    assert result == evaluator.evaluate_reference(frames)
    verify_endpoint(level, frames, goal, result, python_resimulate=True)


def test_local_and_auto_use_timed_splice_end_to_end(tmp_path):
    import subprocess
    import sys
    from nv14_replay import encode_complex_replay, parse_combined_level_replay, decode_complex_replay
    level, frames = scene()
    source = tmp_path / 'source.txt'
    source.write_text(f'$Drones#test##{level.source_level_string}#{encode_complex_replay(frames)}#\n')
    splice = tmp_path / 'splice.toml'
    splice.write_text('''[local]
search = "population"
simulate-enemies = true
objective = "max-x"
target-frame = 37
range = "20:37"
[[local.require-drone-detection]]
drone = "drone:0"
frames = "20:27"
[[local.require-drone-detection]]
drone = "drone:0"
frames = "27:27"
''')
    goal = EndpointGoal(37, required_drone_events=((6, (20, 27)), (6, (27, 27))))
    for mode in ('local', 'auto'):
        output = tmp_path / f'{mode}.txt'
        options = (['--config', str(splice), '--rounds', '1', '--repair-steps', '0'] if mode == 'local'
                   else ['--goal-config', str(splice), '--auto-runs', '1'])
        proc = subprocess.run([sys.executable, 'optimize_replay.py', mode, str(source), *options,
                               '--iterations', '4', '--beam', '4', '--seed', '17',
                               '--workers', '1', '--output', str(output)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        packed = tuple(decode_complex_replay(parse_combined_level_replay(output.read_text()).replay_string).frames)
        assert verify_endpoint(level, packed, goal, python_resimulate=True).feasible


def test_named_splice_stage_and_shared_goal_table(tmp_path):
    from nv14_cli import _load_named_splice_stages
    level, frames = scene()
    body = '''objective = "max-x"
target-frame = 37
simulate-enemies = true
'''
    requirements = '''
[[local.require-drone-detection]]
drone = "drone:0"
frames = "20:27"
[[local.require-drone-detection]]
drone = "drone:0"
frames = "27:27"
'''
    (tmp_path / '37.toml').write_text('[local]\n' + body + 'range = "20:37"\n' + requirements)
    args = parse_arguments(['auto', 'run.txt', '--auto-splice-files', '37'])
    stage, = _load_named_splice_stages(level, frames, args, tmp_path, ('37',))
    assert stage.goal.required_drone_events == ((6, (20, 27)), (6, (27, 27)))
    assert EndpointEvaluator(level, stage.goal).evaluate(frames).feasible
    shared = tmp_path / 'shared.toml'
    shared.write_text('[goal]\n' + body + requirements.replace('local.', 'goal.'))
    args = parse_arguments(['auto', 'run.txt', '--config', str(shared)])
    assert _drone_goal_kwargs(level, args.auto_require_drone_detection, None) == {
        'required_drone_events': stage.goal.required_drone_events}
