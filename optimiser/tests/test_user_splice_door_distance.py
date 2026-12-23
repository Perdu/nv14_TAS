"""The listing uses recorded replay bodies, not padded scoring workspaces."""
import math
import sys

import pytest

import nv14_user_splice as us
from nv14_cli import main
from nv14_engine import InputFrame, StaticColliderKind, parse_level_string
from nv14_endpoint import EndpointGoal
from nv14_random_splice import RandomSpliceConfig
from nv14_registered_baseline import registered_path, write_registered_run
from nv14_replay import encode_complex_replay
from tests.test_auto import _empty_map, _running_exit_level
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


def test_signed_gap_does_not_apply_completion_sentinel():
    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    gap = us._replay_distance_to_door(level, frames)
    assert gap == reference_gap(level, frames)
    assert gap > 0
    assert us._replay_distance_to_door(level, frames + (InputFrame(),)) < 0
    assert us._replay_distance_to_door(level, ()) is None


def test_nearest_exit_and_no_exit():
    level = parse_level_string(f'{_empty_map()}|5^100,100!11^200,100,100,100!11^125,100,100,100')
    frames = (InputFrame(),)
    gap = us._replay_distance_to_door(level, frames)
    assert gap == reference_gap(level, frames)
    assert gap < 10
    no_exit = parse_level_string(f'{_empty_map()}|5^100,100')
    assert us._replay_distance_to_door(no_exit, frames) is None


def test_cli_lists_exact_recorded_bodies_and_registered_distance(tmp_path, monkeypatch, capsys):
    level, source, _saved, output, packed, argv = _setup(tmp_path)
    # Deliberately noncanonical trigger bits: the optimiser still scores
    # editable held inputs, but the display must match the recorded demo.
    raw_input = (InputFrame(right=True),) * 5 + (
        InputFrame(right=True, jump=True, jump_trigger=False),) * 24
    raw_stage = raw_input[:9]  # shorter than target frame 10; scoring pads it
    raw_final = (InputFrame(right=True),) * 29
    input_path = tmp_path / 'source.txt'
    for path, frames in ((input_path, raw_input), (output, raw_final)):
        path.write_text(f'$test#author#{level.source_level_string}#'
                        f'{encode_complex_replay(frames, canonicalise_jump_triggers=False)}#\n')
    (tmp_path / '97-1_230.txt').write_text(
        encode_complex_replay(raw_stage, canonicalise_jump_triggers=False) + '\n')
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
    assert f'input run: {reference_gap(level, raw_input)} px' in text
    assert f'full run: {reference_gap(level, raw_final)} px' in text
    assert f'registered run: {reference_gap(level, registered)} px' in text
    assert f'\n  distance to door (last input): {reference_gap(level, raw_stage)} px' in text
    assert {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_listing_distance_always_simulates_enemies_and_caches_equal_bodies(monkeypatch):
    level = parse_level_string(_guarded_level(), simulate_enemies=False)
    enabled = parse_level_string(_guarded_level(), simulate_enemies=True)
    frames = (InputFrame(right=True),) * 29
    assert reference_gap(enabled, frames) != reference_gap(level, frames)
    stage = us.UserSpliceStage('early', EndpointGoal(2, 'min-x'), 0, 2)
    calls = []
    original = us._replay_distance_to_door

    def checked(world, replay):
        calls.append(world.simulate_enemies)
        return original(world, replay)

    monkeypatch.setattr(us, '_replay_distance_to_door', checked)
    messages = []
    us.optimise_user_splices(
        level, frames, [stage], RandomSpliceConfig(rounds=1, iterations=1),
        completion_policy='checkpoint', summary_only=True, progress=messages.append,
        saved_stage_candidates={'early': [frames]}, registered_comparison_frames=frames)
    assert calls == [True]
    assert any(f'distance to door (last input): {reference_gap(enabled, frames)} px' in m
               for m in messages)


def test_normal_search_does_not_run_door_distance(monkeypatch):
    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    stage = us.UserSpliceStage('early', EndpointGoal(2, 'min-x'), 0, 2)
    monkeypatch.setattr(us, '_replay_distance_to_door',
                        lambda *a: pytest.fail('display metric entered normal search'))
    monkeypatch.setattr(us, '_search_stage', lambda *a, **kw: ((), 0, 0))
    us.optimise_user_splices(level, frames, [stage],
                            RandomSpliceConfig(rounds=1, iterations=1),
                            completion_policy='checkpoint', progress=lambda m: None)
