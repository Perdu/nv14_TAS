"""Door distances use the verified exit score, or a pre-finish raw diagnostic."""
import math
import sys

import pytest

import nv14_user_splice as us
from nv14_cli import main
from nv14_engine import InputFrame, StaticColliderKind, parse_level_string
from nv14_endpoint import EndpointEvaluator, EndpointGoal
from nv14_random_splice import RandomSpliceConfig
from nv14_registered_baseline import registered_path, write_registered_run
from nv14_replay import encode_complex_replay
from tests.test_auto import _empty_map, _running_exit_level
from tests.test_local_exit_distance_secondary import exit_goal
from tests.test_population_exit_distance import completed_variants
from tests.test_user_splice_list_summary import _setup
from tests.test_user_splice_mixed_enemy_worlds import _guarded_level


def reference_gap(level, frames):
    """Independent calculation as in the external demo archive."""
    state = level.initial_state()
    for frame in frames:
        state.step(frame, level.tiles)
    player = state.player
    return min(math.hypot(player.pos.x - door.x, player.pos.y - door.y)
               - player.r - door.r
               for door in level.static_world.by_ref.values()
               if door.kind == StaticColliderKind.EXIT_DOOR)


def test_signed_gap_ignores_recorded_completion_tick_and_padding():
    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    gap = us._replay_distance_to_door(level, frames)
    assert gap == reference_gap(level, frames)
    assert gap > 0
    # The post-completion state actually overlaps the door, but the
    # diagnostic must report the same pre-finish gap as the canonical body.
    assert reference_gap(level, frames + (InputFrame(),)) < 0
    assert us._replay_distance_to_door(level, frames + (InputFrame(),)) == gap
    assert us._replay_distance_to_door(level, frames + (InputFrame(),) * 8) == gap
    assert us._replay_distance_to_door(level, ()) is None


def test_completed_raw_diagnostic_uses_the_reached_door_not_nearest_closed_one():
    original = _running_exit_level()
    level = parse_level_string(original.source_level_string + "!11^118,134,500,500")
    frames = (InputFrame(right=True),) * 29
    # Another, still-closed door is nearer than the one the replay completes.
    assert reference_gap(level, frames) < 0
    expected = us._replay_distance_to_door(original, frames)
    assert expected > 0
    assert us._replay_distance_to_door(level, frames) == expected
    assert us._replay_distance_to_door(level, frames + (InputFrame(),) * 3) == expected


def test_nearest_exit_and_no_exit():
    level = parse_level_string(f'{_empty_map()}|5^100,100!11^200,100,100,100!11^125,100,100,100')
    frames = (InputFrame(),)
    gap = us._replay_distance_to_door(level, frames)
    assert gap == reference_gap(level, frames)
    assert gap < 10
    no_exit = parse_level_string(f'{_empty_map()}|5^100,100')
    assert us._replay_distance_to_door(no_exit, frames) is None


def test_cli_lists_exact_recorded_bodies_and_registered_distance_only_at_end(tmp_path, monkeypatch, capsys):
    level, source, _saved, output, packed, argv = _setup(tmp_path)
    # Deliberately noncanonical trigger bits: the optimiser still scores
    # editable held inputs, but the display must match the recorded demo.
    raw_input = (InputFrame(right=True),) * 5 + (
        InputFrame(right=True, jump=True, jump_trigger=False),) * 24
    raw_early = raw_input[:7]
    raw_end = raw_input[:9]  # shorter than target frame 10; scoring pads it
    raw_final = (InputFrame(right=True),) * 29
    input_path = tmp_path / 'source.txt'
    for path, frames in ((input_path, raw_input), (output, raw_final)):
        path.write_text(f'$test#author#{level.source_level_string}#'
                        f'{encode_complex_replay(frames, canonicalise_jump_triggers=False)}#\n')
    for name, body in (('230', raw_early), ('end', raw_end)):
        (tmp_path / f'97-1_{name}.txt').write_text(
            encode_complex_replay(body, canonicalise_jump_triggers=False) + '\n')
    registered = (InputFrame(right=True),) * 28
    write_registered_run(registered_path(output), level_id=None,
                         level_string=level.source_level_string, branch=0, frames=registered)
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setattr(us, '_search_stage', lambda *a, **kw: pytest.fail('started search'))
    monkeypatch.setattr(sys, 'argv', [*argv, '-l'])
    main()
    text = capsys.readouterr().out
    # Explicit False bits on the recorded jump must not become derived True.
    # Frames without held jump have the same physics regardless of their bit.
    before_end, end_row = text.split("] 'end':", 1)
    assert "] '230':" in before_end
    assert 'distance to door' not in before_end
    assert text.count('distance to door') == 1
    assert f'input run: {reference_gap(level, raw_input)} px' in end_row
    assert f'full run: {reference_gap(level, raw_final)} px' in end_row
    assert f'registered run: {reference_gap(level, registered)} px' in end_row
    assert f'\n  distance to door (pre-finish or last input): {reference_gap(level, raw_end)} px' in end_row
    assert {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


@pytest.mark.parametrize("input_reaches_exit", [True, False])
def test_cli_scored_end_uses_pre_finish_goal_values(tmp_path, monkeypatch, capsys,
                                                 input_reaches_exit):
    level, far, close, _ = completed_variants()
    _level, _source, _saved, output, _packed, argv = _setup(tmp_path)
    goal = exit_goal(level)
    far_score = EndpointEvaluator(level, goal).evaluate(far + (InputFrame(),))
    close_score = EndpointEvaluator(level, goal).evaluate(close + (InputFrame(),))
    assert far_score.feasible and close_score.feasible
    assert far_score.secondary_value > close_score.secondary_value > 0
    raw_input = far + (InputFrame(),) * 3 if input_reaches_exit else far[:4]
    raw_stage = close + (InputFrame(),) * 5
    # The old diagnostic calculated an overlapping position from this body.
    assert reference_gap(level, raw_stage) < 0
    for path, body in ((tmp_path / 'source.txt', raw_input), (output, close)):
        path.write_text(f'$test#author#{level.source_level_string}#'
                        f'{encode_complex_replay(body)}#\n')
    (tmp_path / 'goals' / 'end.txt').write_text(
        '[local]\nobjective="earliest-interaction"\n'
        'target_object="exit:0.door"\nsecondary_objective="min-exit-distance"\n'
        'target-frame=35\nrange="10:35"\n')
    (tmp_path / '97-1_end.txt').write_text(encode_complex_replay(raw_stage) + '\n')
    write_registered_run(registered_path(output), level_id=None,
                         level_string=level.source_level_string, branch=0, frames=far)
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setattr(us, '_search_stage', lambda *a, **kw: pytest.fail('started search'))
    monkeypatch.setattr(us, '_replay_distance_to_door',
                        lambda *a: pytest.fail('end has an authoritative scored distance'))
    monkeypatch.setattr(sys, 'argv', [*argv, '-l'])
    main()
    text = capsys.readouterr().out
    before_end, end_row = text.split("] 'end':", 1)
    assert 'distance to door' not in before_end
    assert text.count('distance to door') == 1
    assert f'min-exit-distance {close_score.secondary_value:.9g}' in end_row
    assert f'\n  distance to door (pre-finish): {close_score.secondary_value} px' in end_row
    expected_input = f'{far_score.secondary_value} px' if input_reaches_exit else 'unavailable'
    assert f'input run: {expected_input},' in end_row
    assert f'full run: {close_score.secondary_value} px' in end_row
    assert f'registered run: {far_score.secondary_value} px' in end_row
    assert {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_scored_end_uses_full_run_enemy_setting(monkeypatch):
    level = parse_level_string(_running_exit_level().source_level_string,
                               simulate_enemies=False)
    frames = (InputFrame(right=True),) * 29
    goal = exit_goal(level)
    stage = us.UserSpliceStage('end', goal, 0, 29, simulate_enemies=True)
    messages = []
    monkeypatch.setattr(us, '_replay_distance_to_door',
                        lambda *a: pytest.fail('scored end must not simulate raw inputs'))
    us.optimise_user_splices(
        level, frames, [stage], RandomSpliceConfig(rounds=1, iterations=1),
        completion_policy='checkpoint', summary_only=True, progress=messages.append,
        saved_stage_candidates={'end': [frames + (InputFrame(),)]})
    distance_rows = [m for m in messages if 'distance to door' in m]
    assert len(distance_rows) == 1
    assert '(enemies off;' in distance_rows[0]


def test_listing_distance_always_simulates_enemies_and_caches_equal_bodies(monkeypatch):
    level = parse_level_string(_guarded_level(), simulate_enemies=False)
    enabled = parse_level_string(_guarded_level(), simulate_enemies=True)
    frames = (InputFrame(right=True),) * 29
    assert reference_gap(enabled, frames) != reference_gap(level, frames)
    stages = [us.UserSpliceStage(name, EndpointGoal(2, 'min-x'), 0, 2)
              for name in ('early', 'end')]
    calls = []
    original = us._replay_distance_to_door

    def checked(world, replay):
        calls.append(world.simulate_enemies)
        return original(world, replay)

    monkeypatch.setattr(us, '_replay_distance_to_door', checked)
    messages = []
    us.optimise_user_splices(
        level, frames, stages, RandomSpliceConfig(rounds=1, iterations=1),
        completion_policy='checkpoint', summary_only=True, progress=messages.append,
        saved_stage_candidates={'early': [frames[:2]], 'end': [frames]},
        registered_comparison_frames=frames)
    # Only the one distinct end/input/full/registered body is simulated.
    assert calls == [True]
    distance_rows = [m for m in messages if 'distance to door' in m]
    assert len(distance_rows) == 1
    assert "] 'end':" in distance_rows[0]
    assert f'distance to door (pre-finish or last input): {reference_gap(enabled, frames)} px' in distance_rows[0]


def test_listing_without_end_does_not_simulate_door_distance(monkeypatch):
    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    stage = us.UserSpliceStage('early', EndpointGoal(2, 'min-x'), 0, 2)
    monkeypatch.setattr(us, '_replay_distance_to_door',
                        lambda *a: pytest.fail('distance simulated without end splice'))
    messages = []
    us.optimise_user_splices(
        level, frames, [stage], RandomSpliceConfig(rounds=1, iterations=1),
        completion_policy='checkpoint', summary_only=True, progress=messages.append,
        saved_stage_candidates={'early': [frames]})
    assert not any('distance to door' in m for m in messages)


def test_empty_end_shows_only_full_run_distances():
    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    stage = us.UserSpliceStage('end', EndpointGoal(2, 'min-x'), 0, 2)
    messages = []
    us.optimise_user_splices(
        level, frames, [stage], RandomSpliceConfig(rounds=1, iterations=1),
        completion_policy='checkpoint', summary_only=True, progress=messages.append)
    distance_rows = [m for m in messages if 'distance to door' in m]
    assert len(distance_rows) == 1
    assert "] 'end': no saved stage gain; distance to door (pre-finish or last input): unavailable" in distance_rows[0]
    assert f'full run: {reference_gap(level, frames)} px' in distance_rows[0]


def test_normal_search_does_not_run_door_distance(monkeypatch):
    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    stage = us.UserSpliceStage('end', EndpointGoal(2, 'min-x'), 0, 2)
    monkeypatch.setattr(us, '_replay_distance_to_door',
                        lambda *a: pytest.fail('display metric entered normal search'))
    monkeypatch.setattr(us, '_search_stage', lambda *a, **kw: ((), 0, 0))
    us.optimise_user_splices(level, frames, [stage],
                            RandomSpliceConfig(rounds=1, iterations=1),
                            completion_policy='checkpoint', progress=lambda m: None)
