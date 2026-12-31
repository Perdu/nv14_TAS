"""Conjunction of multiple successful jump requirements in one endpoint goal."""
from dataclasses import replace
from pathlib import Path
import pytest

from nv14_cli import parse_arguments
from nv14_endpoint import EndpointEvaluator, EndpointGoal, RequiredJump, verify_endpoint
from nv14_engine import InputFrame
from tests.test_required_jump_region import ALL, ORIGIN, floor_level, replay

JUMPS = (RequiredJump(ORIGIN, (5, 5)), RequiredJump(ORIGIN, (60, 60)))


def test_two_actual_jumps_both_required_in_earliest_goal():
    level, source = floor_level(), replay()
    goal = EndpointGoal(79, 'earliest-arrival', target_region=ALL, required_jumps=JUMPS)
    evaluator = EndpointEvaluator(level, goal, source, prefix_frame=5)
    result = evaluator.evaluate(source)
    assert result == evaluator.evaluate_reference(source)
    assert result.feasible and result.frame == 60
    assert result.jump_events == ((5, 396, 134), (60, 396, 134))
    assert result.missing_jump_indices == ()
    verify_endpoint(level, source, goal, expected=result, python_resimulate=True)
    incomplete = evaluator.evaluate(replay(jumps=(5,)))
    assert not incomplete.feasible
    assert incomplete.missing_jump_indices == (1,)
    assert incomplete.jump_events[0] == (5, 396, 134)
    assert incomplete.jump_events[1] is None


def test_fixed_frame_and_overlap():
    source = replay()
    overlapping = (RequiredJump(ORIGIN, (0, 10)), RequiredJump(ALL, (0, 10)))
    goal = EndpointGoal(79, required_jumps=overlapping)
    result = EndpointEvaluator(floor_level(), goal).evaluate(source)
    assert result.feasible
    assert result.jump_events == ((5, 396, 134), (5, 396, 134))
    # To demand distinct jumps, use non-overlapping intervals.
    assert not EndpointEvaluator(floor_level(), replace(goal, required_jumps=JUMPS)).evaluate(replay(jumps=(5,))).feasible


def test_arrival_eligibility_cannot_use_future_jump():
    goal = EndpointGoal(5, 'earliest-arrival', target_region=ALL,
                        required_jumps=(RequiredJump(ORIGIN, (5, 5)), RequiredJump(ORIGIN, (5, 5))))
    result = EndpointEvaluator(floor_level(), goal).evaluate(replay())
    assert result.feasible and result.frame == 5  # one actual jump matches both predicates
    goal = EndpointGoal(79, 'earliest-arrival', target_region=ALL,
                        required_jumps=(RequiredJump(ORIGIN, (5, 5)), RequiredJump(ORIGIN, (60, 60))),
                        arrival_start=0)
    result = EndpointEvaluator(floor_level(), goal).evaluate(replay())
    assert result.frame == 60


def test_prefix_cannot_change_and_python_verification_catches_mismatched_event():
    frames = replay()
    goal = EndpointGoal(79, required_jumps=JUMPS)
    evaluator = EndpointEvaluator(floor_level(), goal, frames, prefix_frame=10)
    assert evaluator.evaluate(frames).feasible
    changed = list(frames)
    changed[5] = InputFrame()
    with pytest.raises(ValueError, match='immutable'):
        evaluator.evaluate(changed)
    expected = EndpointEvaluator(floor_level(), goal).evaluate(frames)
    with pytest.raises(ValueError, match='verification mismatch'):
        verify_endpoint(floor_level(), replay(jumps=(5,)), goal, expected=expected)


@pytest.mark.parametrize('kwargs', [
    {'required_jumps': (RequiredJump(ORIGIN, (-1, 5)),)},
    {'required_jumps': (RequiredJump(ORIGIN, (5, 80)),)},
    {'required_jumps': (RequiredJump((5, 1, 0, 10), (5, 6)),)},
    {'required_jumps': (RequiredJump(ORIGIN, (5, 10)),), 'require_jump_region': ORIGIN},
])
def test_invalid_multiple_jumps(kwargs):
    with pytest.raises(ValueError):
        EndpointGoal(79, **kwargs)


def test_local_splice_toml_and_auto_goal_config(tmp_path):
    splice = tmp_path / 'splice.toml'
    splice.write_text('''[local]
search = "population"
target-frame = 79
range = ":79"
objective = "earliest-arrival"
target-region = "0:750,0:600"
[[local.require-jumps]]
region = "396:396,134:134"
frames = "5:5"
[[local.require-jumps]]
region = [396, 396, 134, 134]
frames = [60, 60]
''')
    args = parse_arguments(['local', 'run.txt', '--config', str(splice)])
    assert args._mode_configs.local.required_jumps == JUMPS
    common = tmp_path / 'defaults.toml'
    common.write_text('[auto]\nobjective="speedrun"\niterations=10\nbeam=8\nruns=1\n')
    args = parse_arguments(['auto', 'run.txt', '--config', str(common), '--goal-config', str(splice)])
    assert args.auto_objective == 'earliest-arrival'
    assert args.auto_require_jumps == list(JUMPS)
    assert args.iterations == 10
    assert args.beam == 8


def test_repeatable_cli_and_incompatible_modes(tmp_path):
    args = parse_arguments(['local', 'run.txt', '--search', 'population', '--target-frame', '79',
                            '--require-jumps', '396:396,134:134@5:5',
                            '--require-jumps', '396:396,134:134@60:60'])
    assert tuple(args.require_jumps) == JUMPS
    with pytest.raises(SystemExit):
        parse_arguments(['local', 'run.txt', '--require-jumps', '396:396,134:134@5:5'])
    with pytest.raises(SystemExit):
        parse_arguments(['auto', 'run.txt', '--require-jumps', '396:396,134:134@5:5'])
    with pytest.raises(SystemExit):
        parse_arguments(['local', 'run.txt', '--search', 'population', '--require-jumps', 'not-a-region'])


def test_local_auto_cli_use_same_splice_file(tmp_path):
    import subprocess
    import sys
    from nv14_replay import encode_complex_replay, parse_combined_level_replay, decode_complex_replay
    level = floor_level()
    source = tmp_path / 'source.txt'
    source.write_text(f'$Jumps#test##{level.source_level_string}#{encode_complex_replay(replay())}#\n')
    splice = tmp_path / 'splice.toml'
    splice.write_text('''[local]
search="population"
target-frame=79
range="5:79"
objective="earliest-arrival"
target-region="0:750,0:600"
[[local.require-jumps]]
region="396:396,134:134"
frames="5:5"
[[local.require-jumps]]
region="396:396,134:134"
frames="60:60"
''')
    auto_default = tmp_path/'auto.toml'
    auto_default.write_text('[auto]\nobjective="speedrun"\nruns=1\niterations=12\nbeam=8\nseed=17\n')
    goal = EndpointGoal(79, 'earliest-arrival', target_region=ALL,
                        arrival_start=5, required_jumps=JUMPS)
    for mode in ('auto','local'):
        output = tmp_path / f'{mode}.txt'
        options = (['--config', str(auto_default), '--goal-config', str(splice)] if mode == 'auto'
                   else ['--config', str(splice), '--iterations', '12', '--beam', '8',
                         '--rounds', '1', '--repair-steps', '0'])
        proc = subprocess.run([sys.executable, 'optimize_replay.py', mode, str(source),
                               *options, '--workers', '1', '--output', str(output)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        packed = tuple(decode_complex_replay(parse_combined_level_replay(output.read_text()).replay_string).frames)
        assert verify_endpoint(level, packed, goal, python_resimulate=True).feasible


def test_checkpoint_resume_retains_multiple_jump_history(tmp_path):
    from nv14_population import PopulationConfig, optimise_local_population
    goal = EndpointGoal(79, 'earliest-arrival', target_region=ALL, arrival_start=5,
                        required_jumps=JUMPS)
    source = replay()
    cfg = PopulationConfig(iterations=12, beam=8, rounds=1, workers=1, seed=17,
                           repair_steps=0, checkpoint_path=tmp_path/'checkpoint.json')
    first = optimise_local_population(floor_level(), source, goal=goal,
                                      frame_ranges=((5,79),), config=cfg)
    again = optimise_local_population(floor_level(), source, goal=goal,
                                      frame_ranges=((5,79),), config=replace(cfg,resume=True))
    assert first.candidates == again.candidates


@pytest.mark.parametrize('objective', ['max-x', 'earliest-arrival'])
@pytest.mark.parametrize('requirements', [JUMPS, JUMPS[:1], (JUMPS[0], JUMPS[0])])
def test_multiple_jump_goals_use_native_scan_without_reference(monkeypatch, objective, requirements):
    frames = replay()
    goal = EndpointGoal(79, objective, required_jumps=requirements,
                        **({'target_region': ALL} if objective == 'earliest-arrival' else {}))
    evaluator = EndpointEvaluator(floor_level(), goal, frames, prefix_frame=10)
    expected = evaluator.evaluate_reference(frames)
    assert expected.feasible

    def no_fallback(*args, **kwargs):
        pytest.fail('ordinary multiple-jump goal should use the native endpoint scanner')

    monkeypatch.setattr(evaluator, 'evaluate_reference', no_fallback)
    assert evaluator.evaluate(frames) == expected


def test_native_multiple_jumps_and_drone_history(monkeypatch):
    from tests.test_no_drone_detection import scene
    level, frames = scene()
    goal = EndpointGoal(210, 'earliest-arrival', target_region=(0, 800, 0, 600),
                        required_jumps=(RequiredJump((90, 93, 325, 327), (11, 11)),
                                        RequiredJump((549, 551, 325, 327), (194, 194))),
                        required_drone_events=((6, (27, 27)), (6, (196, 196))),
                        forbidden_drone_detections=(6,), no_drone_detection_frames=(0, 26))
    evaluator = EndpointEvaluator(level, goal, frames, prefix_frame=25)
    expected = evaluator.evaluate_reference(frames)
    assert expected.feasible and expected.frame == 196
    assert tuple(event[0] for event in expected.jump_events) == (11, 194)
    assert expected.drone_detection_frames == (27, 196)
    monkeypatch.setattr(evaluator, 'evaluate_reference',
                        lambda *_: pytest.fail('combined jump/drone goal fell back to Python'))
    assert evaluator.evaluate(frames) == expected
    verify_endpoint(level, frames, goal, expected, python_resimulate=True)


def test_native_multiple_jump_randomized_full_evaluation_parity():
    import random
    rng = random.Random(7462)
    level = floor_level()
    source = replay(count=120)
    requirements = (RequiredJump((380, 410, 130, 140), (5, 25)),
                    RequiredJump((450, 480, 130, 140), (45, 80)),
                    RequiredJump((300, 330, 125, 145), (70, 105)))
    goals = (EndpointGoal(119, required_jumps=requirements),
             EndpointGoal(119, 'earliest-arrival', target_region=(460, 470, 110, 150),
                          arrival_start=8, required_jumps=requirements))
    evaluators = [EndpointEvaluator(level, goal, source, prefix_frame=5) for goal in goals]
    for _ in range(100):
        frames = list(source)
        for _ in range(10):
            start = rng.randrange(5, 115)
            end = min(start + rng.randrange(1, 15), len(frames))
            direction = rng.randrange(3)
            frames[start:end] = [InputFrame(left=direction == 1, right=direction == 2,
                                           jump=rng.random() < .15) for _ in range(end-start)]
        for evaluator in evaluators:
            assert evaluator.evaluate(frames) == evaluator.evaluate_reference(frames)


def test_earliest_near_miss_preserves_history_at_selected_tick(monkeypatch):
    # The first missed deadline makes all later states exhausted. A second
    # jump at 60 cannot appear in the history of the best earlier near miss.
    frames = replay(jumps=(60,))
    goal = EndpointGoal(79, 'earliest-arrival', target_region=ALL, required_jumps=JUMPS)
    evaluator = EndpointEvaluator(floor_level(), goal)
    expected = evaluator.evaluate_reference(frames)
    assert not expected.feasible and expected.frame < 5
    assert expected.jump_events == (None, None) and expected.terminal_frame == 79
    monkeypatch.setattr(evaluator, 'evaluate_reference',
                        lambda *_: pytest.fail('ordinary near miss fell back to Python'))
    assert evaluator.evaluate(frames) == expected


@pytest.mark.parametrize('extra, expected_calls', [
    (dict(require_region=ALL, require_region_frames=(0, 3)), [True]),
    (dict(survive_after_goal=4), [True]),
    (dict(objective='max-vy', velocity_frames=(60, 75)), []),
])
def test_multiple_jump_goals_use_reference_only_when_needed(monkeypatch, extra, expected_calls):
    frames = replay(count=90)
    goal = EndpointGoal(79, required_jumps=JUMPS, **extra)
    evaluator = EndpointEvaluator(floor_level(), goal)
    original = evaluator.evaluate_reference
    expected = original(frames)
    calls = []

    def reference(value):
        calls.append(True)
        return original(value)

    monkeypatch.setattr(evaluator, 'evaluate_reference', reference)
    assert evaluator.evaluate(frames) == expected
    assert calls == expected_calls


def test_missing_drone_does_not_make_equal_jump_metrics_ambiguous(monkeypatch):
    from tests.test_no_drone_detection import scene
    level, frames = scene()
    goal = EndpointGoal(210, 'earliest-arrival', target_region=(0, 800, 0, 600),
                        required_jumps=(RequiredJump((90, 93, 325, 327), (11, 11)),
                                        RequiredJump((549, 551, 325, 327), (194, 194))),
                        required_drone_events=((6, (197, 200)),))
    evaluator = EndpointEvaluator(level, goal)
    expected = evaluator.evaluate_reference(frames)
    assert not expected.feasible and expected.frame == 194
    assert expected.missing_drone_indices == (0,) and not expected.missing_jump
    monkeypatch.setattr(evaluator, 'evaluate_reference',
                        lambda *_: pytest.fail('missing drone has no positional penalty'))
    assert evaluator.evaluate(frames) == expected
