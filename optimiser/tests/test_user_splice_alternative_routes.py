"""Alternative route searches only the divergent branch stages."""
from __future__ import annotations

import sys

import pytest

import nv14_user_splice as us
import nv14_cli as cli
from nv14_cli import (main, parse_arguments, _expand_named_splice_alt_route,
                     _start_selects_alternate_route)
from tests.test_user_splice_list_summary import _setup


@pytest.fixture(autouse=True)
def _skip_unrelated_whole_run_auto(monkeypatch):
    # This module tests route selection and branch merges, not the global Auto
    # campaign. Dedicated inter/final-round tests exercise that campaign.
    monkeypatch.setattr(cli, '_run_inter_round_multisplicer_auto',
                        lambda *_args, **_kwargs: None)


def _make_routes(tmp_path):
    level, source, saved, output, packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    (goals / '240.txt').write_text(
        '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","end"]\n'
                      'alt-route=["230","240","end"]\n')
    return level, source, output, argv + ['--splice-config', str(routes)]


def test_alt_route_toml_cli_and_validation(tmp_path):
    _level, _source, _output, argv = _make_routes(tmp_path)
    args = parse_arguments(argv[1:])
    assert args.auto_splice_files == ('230', 'end')
    assert args.auto_splice_alt_route == ('230', '240', 'end')
    args = parse_arguments(argv[1:] + ['--splice-alt-route', '230,end'])
    assert args.auto_splice_alt_route == ('230', 'end')
    args = parse_arguments(argv[1:] + ['--start-at-splice', 'end'])
    assert args.auto_splice_start == 'end'
    args = parse_arguments(argv[1:] + ['--stop-at-splice', 'end'])
    assert args.auto_splice_stop == 'end'


def test_skip_alt_route_cli_uses_primary_only_and_allows_primary_controls(tmp_path):
    _level, _source, _output, argv = _make_routes(tmp_path)
    args = parse_arguments(argv[1:] + ['--splice-skip-alt-route',
                                        '--splice-stop', 'end'])
    assert args.auto_splice_skip_alt_route is True
    assert args.auto_splice_files == ('230', 'end')
    assert args.auto_splice_alt_route == ()
    # The flag is also supported through the original --auto-splice- prefix.
    prefixed = parse_arguments(argv[1:] + ['--auto-splice-skip-alt-route'])
    assert prefixed.auto_splice_alt_route == ()


def test_skip_alt_route_config_and_cli_override(tmp_path):
    _level, _source, _output, argv = _make_routes(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'skip-alt-route=true\n')
    disabled = parse_arguments(argv[1:])
    assert disabled.auto_splice_skip_alt_route is True
    assert disabled.auto_splice_alt_route == ()
    # A CLI opt-in restores the declared route without modifying TOML.
    enabled = parse_arguments(argv[1:] + ['--no-splice-skip-alt-route'])
    assert enabled.auto_splice_skip_alt_route is False
    assert enabled.auto_splice_alt_route == ('230', '240', 'end')
    # A false value in the splice file is also accepted.
    routes.write_text(routes.read_text().replace('skip-alt-route=true',
                                                 'skip-alt-route=false'))
    assert parse_arguments(argv[1:]).auto_splice_alt_route == ('230', '240', 'end')
    # The command line takes precedence over that explicit false value.
    assert parse_arguments(argv[1:] + ['--splice-skip-alt-route']).auto_splice_alt_route == ()


def test_skip_alt_route_skips_missing_alt_goal_and_search(tmp_path, monkeypatch, capsys):
    _level, _source, _output, argv = _make_routes(tmp_path)
    (tmp_path / 'goals' / '240.txt').unlink()
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append(tuple(stage.name for stage in stages))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--splice-skip-alt-route',
                                           '--auto-runs', '1'])
    main()
    assert calls == [('230', 'end')]
    log = capsys.readouterr().out
    assert 'alternate-branch' not in log
    assert 'skip-alt-route enabled: using primary route only' in log


def test_skip_alt_route_allows_invalid_unused_short_branch(tmp_path):
    _level, _source, _output, argv = _make_routes(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","end"]\n'
                      'alt-route=["not-in-primary","240","bad-rejoin"]\n'
                      'skip-alt-route=true\n')
    assert parse_arguments(argv[1:]).auto_splice_alt_route == ()
    with pytest.raises(SystemExit, match='short alt-route'):
        parse_arguments(argv[1:] + ['--no-splice-skip-alt-route'])


def test_skip_alt_route_toml_skips_alternate_branch(tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'skip-alt-route=true\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append(tuple(stage.name for stage in stages))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1'])
    main()
    assert calls == [('230', 'end')]


def test_cli_searches_both_orders_and_shares_verified_best(tmp_path, monkeypatch, capsys):
    _level, source, output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs.get('saved_final_frames'), kwargs.get('resume_state'),
                      kwargs.get('backend_checkpoint_path')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--ls-splice'])
    main()
    assert len(calls) == 2
    assert calls[0][0] == ('230', 'end')
    assert calls[1][0] == ('230', '240', 'end')
    assert calls[1][2] is None
    assert callable(calls[1][3])
    assert not output.exists()
    assert 'alternate branch:' in capsys.readouterr().out


def test_alt_route_rejects_absent_goal_files(tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    (tmp_path / 'goals' / '240.txt').unlink()
    monkeypatch.setattr(sys, 'argv', argv + ['--ls-splice'])
    with pytest.raises((ValueError, SystemExit, FileNotFoundError)):
        main()


def test_normal_runs_share_verified_primary_completed_replay(tmp_path, monkeypatch):
    _level, source, _output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs.get('saved_final_frames'),
                      kwargs.get('save_resume_state')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1'])
    main()
    assert [item[0] for item in calls] == [
        ('230',), ('240',), ('end',), ('end',)]
    assert calls[0][2] is not None  # phase-specific resume-state callback
    assert calls[1][2] is not None  # distinct checkpoints; no primary state is reused


def test_two_rounds_finish_both_routes_and_suffix_before_repeating(
        tmp_path, monkeypatch, capsys):
    """--auto-runs counts full-route passes, not rounds per route segment."""
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), config.rounds,
                      kwargs.get('resume_outer_round'), config.seed,
                      kwargs.get('merge_only', False)))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '2', '--no-inter-round-auto',
        '--splice-merge-bests'])
    main()
    phases = [call for call in calls if not call[-1]]
    round_stages = [
        ('230',), ('239',), ('240',), ('250',), ('250',), ('end',)]
    assert [call[0] for call in phases] == round_stages * 2
    assert [(call[1], call[2]) for call in phases] == ([(1, 0)] * 6 + [(2, 1)] * 6)
    # New rounds must not repeat the same RNG sequence on the same seed.
    assert {call[3] for call in phases[:6]} == {0}
    assert {call[3] for call in phases[6:]} == {1}
    # Merge once before the campaign and once after *both* complete passes.
    assert [call[0] for call in calls if call[-1]] == [
        ('230', '239', '240', '250', 'end')] * 2
    assert calls[-1][-1] is True
    log = capsys.readouterr().out
    assert 'full route round 1/2' in log
    assert 'full route round 2/2' in log
    assert log.index('round 1/2 shared-suffix') < log.index('round 2/2 shared-prefix')


def test_interleaved_resume_after_complete_round_retries_only_remaining_round(
        tmp_path, monkeypatch):
    """Persist the full-route boundary, not the prefix phase's boundary."""
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []
    interrupt = [True]

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs['resume_outer_round']))
        if interrupt[0] and config.rounds == 2:
            interrupt[0] = False
            raise KeyboardInterrupt()
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '2', '--no-inter-round-auto'])
    with pytest.raises(SystemExit) as interrupted:
        main()
    assert interrupted.value.code == 130
    assert [stage for stage, i in calls if i == 0] == [
        ('230',), ('240',), ('end',), ('end',)]
    # Resume with the same campaign. It must not repeat round one.
    main()
    assert [stage for stage, i in calls if i == 0] == [
        ('230',), ('240',), ('end',), ('end',)]
    assert [stage for stage, i in calls if i == 1] == [
        ('230',), ('230',), ('240',), ('end',), ('end',)]


def test_unlimited_primary_cannot_silently_starve_alt_route(tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '0'])
    with pytest.raises(SystemExit, match='requires finite --auto-runs'):
        main()


def test_actual_native_search_checks_both_routes(tmp_path, monkeypatch, capsys):
    """Exercise the real search, not just route-dispatch mocks."""
    _level, _source, _output, argv = _make_routes(tmp_path)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '1', '--auto-splice-search', 'local',
        '--auto-splice-iterations', '4'])
    main()
    messages = capsys.readouterr().out
    assert "shared-prefix: 230" in messages
    assert "alternate-branch: 240" in messages
    assert "primary-rejoin: end" in messages
    assert "alternate-rejoin: end" in messages
    assert "stage 1/1 '240'" in messages


def test_native_search_round_two_starts_after_alternate_rejoin(
        tmp_path, monkeypatch, capsys):
    """Use the real stage search to check the round index and route order."""
    _level, _source, _output, argv = _make_routes(tmp_path)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '2', '--no-inter-round-auto', '--auto-splice-search', 'local',
        '--auto-splice-iterations', '4'])
    main()
    messages = capsys.readouterr().out
    assert messages.index('round 1/2 alternate-rejoin: end') < messages.index(
        'round 2/2 shared-prefix: 230')
    assert 'round 2/2 stage 1/1' in messages


def test_alt_route_runs_only_unique_branch_before_rejoin(tmp_path, monkeypatch):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    (goals / '240.txt').write_text("""[local]
objective=\"min-x\"
target-frame=10
range=\"0:10\"
""")
    (goals / '250.txt').write_text("""[local]
objective=\"min-x\"
target-frame=10
range=\"0:10\"
""")
    routes = tmp_path / 'routes.toml'
    routes.write_text("""[multi-splicer]
splice-files=[\"230\",\"250\",\"end\"]
alt-route=[\"230\",\"240\",\"250\",\"end\"]
""")
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append(tuple(stage.name for stage in stages))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--splice-config', str(routes), '--auto-runs', '1'])
    main()
    assert calls == [('230',), ('240',), ('250',), ('250',), ('end',)]


def test_short_alt_route_expands_seams_in_original_order():
    primary = ("48", "85", "103", "137", "207", "275", "358",
               "403", "479", "527", "599", "655", "728", "795",
               "870", "955", "1031", "1071", "1109", "end")
    short = ("403", "482", "485", "527")
    expected = primary[:8] + ("482", "485") + primary[9:]
    assert _expand_named_splice_alt_route(primary, short) == expected
    # The original full-route format remains accepted verbatim.
    assert _expand_named_splice_alt_route(primary, expected) == expected


def test_short_alt_route_can_diverge_from_the_very_start():
    primary = ("77", "100", "121", "156", "185", "226", "254", "285",
               "318", "363", "381", "427", "512", "end")
    assert _expand_named_splice_alt_route(primary, ("42", "82", "100")) == (
        "42", "82", *primary[1:])
    # A branch with a single different opening stage also works.
    assert _expand_named_splice_alt_route(primary, ("42", "100")) == (
        "42", *primary[1:])
    # A shared start seam still retains the prefix preceding it.
    assert _expand_named_splice_alt_route(primary, ("100", "111", "156")) == (
        "77", "100", "111", *primary[3:])


@pytest.mark.parametrize(('short', 'error'), [
    (("403", "527"), "at least one divergent"),
    (("403", "482", "528"), "must end"),
    (("404", "482", "528"), "must end"),
    (("527", "482", "403"), "must follow"),
    (("403", "479", "527"), "must not duplicate"),
    (("404", "479", "527"), "must not duplicate"),
    (("403", "482", "482", "527"), "duplicate names"),
])
def test_short_alt_route_rejects_invalid_seams(short, error):
    primary = ("403", "479", "527", "end")
    with pytest.raises(ValueError, match=error):
        _expand_named_splice_alt_route(primary, short)


def test_short_alt_route_toml_and_cli_only_search_divergent_stages(tmp_path, monkeypatch):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    args = parse_arguments(argv[1:] + ['--splice-config', str(routes)])
    assert args.auto_splice_alt_route == ('230', '240', '250', 'end')
    # Explicit CLI overrides use the same short notation.
    cli_args = parse_arguments(argv[1:] + ['--splice-config', str(routes),
                                          '--splice-alt-route', '230,240,250'])
    assert cli_args.auto_splice_alt_route == args.auto_splice_alt_route
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append(tuple(stage.name for stage in stages))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--splice-config', str(routes), '--auto-runs', '1'])
    main()
    assert calls == [('230',), ('240',), ('250',), ('250',), ('end',)]


def test_start_at_first_primary_divergence_skips_seam_but_runs_alt_branch(
    tmp_path, monkeypatch, capsys,
):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs.get('start_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1', '--start-at-splice', '239'])
    main()
    assert calls == [
        (('239',), None), (('240',), None), (('250',), None),
        (('250',), None), (('end',), None)]
    assert "alternate-branch: 240" in capsys.readouterr().out


def test_start_at_rejoin_skips_earlier_alt_branch(tmp_path, monkeypatch, capsys):
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs.get('start_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '1', '--start-at-splice', 'end'])
    main()
    assert calls == [(('230', 'end'), 'end')]
    assert "alternate branch skipped" in capsys.readouterr().out


def test_interleaved_rejoin_saves_other_route_and_reuses_both(tmp_path, monkeypatch):
    """A slower branch must survive as an independently reloadable checkpoint."""
    from nv14_engine import InputFrame
    from nv14_replay import decode_complex_replay, editable_frames
    from nv14_cli import _load_user_splice_frontiers, _user_splice_output_paths
    level, source, _saved, output, packed, argv = _setup(tmp_path)
    alternate = (InputFrame(left=True),) + tuple(source[1:])
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        names = tuple(stage.name for stage in stages)
        calls.append((names, tuple(frames), kwargs.get('initial_seeds', ())))
        candidate = alternate if names == ('240',) else tuple(frames)
        if kwargs.get('stage_result_callback') is not None:
            kwargs['stage_result_callback'](names[-1], candidate)
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--start-at-splice', '239'])
    main()
    assert [names for names, _, _ in calls] == [
        ('239',), ('240',), ('250',), ('250',), ('end',)]
    # Alternate won the seam (lower min-x), primary is saved independently.
    assert tuple(editable_frames(decode_complex_replay(
        (tmp_path / '97-1_250.txt').read_text()).frames)) == alternate
    other_path = tmp_path / '97-1_250_other_route.txt'
    assert other_path.is_file()
    assert tuple(editable_frames(decode_complex_replay(other_path.read_text()).frames)) == tuple(source)
    assert (tmp_path / 'optim_250_other_route.txt').is_file()
    assert tuple(calls[-1][1]) == alternate
    assert tuple(calls[-1][2][0]) == tuple(source)
    stage_outputs = _user_splice_output_paths(('250',), output, packed)
    from nv14_cli import _load_named_splice_stages, parse_arguments
    args = parse_arguments(argv[1:] + ['--splice-config', str(routes)])
    stage = _load_named_splice_stages(level, source, args, goals, ('250',))
    archived = _load_user_splice_frontiers(level, stage, stage_outputs)['250']
    assert alternate in archived and tuple(source) in archived


def test_interleaved_rejoin_old_other_route_remains_best_on_rerun(tmp_path, monkeypatch):
    from nv14_engine import InputFrame
    from nv14_replay import decode_complex_replay, editable_frames
    _level, source, _saved, _output, _packed, argv = _setup(tmp_path)
    best_alt = (InputFrame(left=True),) + tuple(source[1:])
    stronger_main = (InputFrame(),) + tuple(source[1:])
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    main_candidate = [stronger_main]

    def fake_search(_level, frames, stages, config, **kwargs):
        names = tuple(stage.name for stage in stages)
        candidate = (best_alt if names == ('240',)
                     else main_candidate[0] if names == ('239',)
                     else tuple(frames))
        cb = kwargs.get('stage_result_callback')
        if cb is not None:
            cb(names[-1], candidate)
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--start-at-splice', '239'])
    main()
    other_path = tmp_path / '97-1_250_other_route.txt'
    assert tuple(editable_frames(decode_complex_replay(other_path.read_text()).frames)) == stronger_main
    # Second run has a worse primary candidate. Preserve its historical best.
    main_candidate[0] = tuple(source)
    main()
    assert tuple(editable_frames(decode_complex_replay(other_path.read_text()).frames)) == stronger_main


def test_reconvergence_initial_seeds_survive_small_frontier(monkeypatch):
    from nv14_engine import InputFrame
    from nv14_endpoint import EndpointGoal
    from nv14_random_splice import RandomSpliceConfig
    from nv14_user_splice import UserSpliceStage, optimise_user_splices
    from tests.test_random_splice import _baseline

    level, source, _ = _baseline()
    alternate = (InputFrame(left=True),) + tuple(source[1:])
    stages = (UserSpliceStage('end', EndpointGoal(10, 'min-x'), 0, 10),)
    seen = []

    def no_mutations(_level, frames, *_args, **_kwargs):
        seen.append(tuple(frames))
        return [], 0, 1

    monkeypatch.setattr(us, '_search_stage', no_mutations)
    observed = []
    optimise_user_splices(
        level, source, stages,
        RandomSpliceConfig(iterations=4, workers=1, rounds=1, frontier=1),
        completion_policy='checkpoint', initial_seeds=(alternate,),
        stage_result_callback=lambda name, frames: observed.append((name, frames)))
    assert seen == [tuple(source), alternate]
    assert observed[-1] == ('end', alternate)


def test_interleaved_merges_consider_both_routes_before_and_after_search(
        tmp_path, monkeypatch):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs.get('merge_only', False),
                      kwargs.get('merge_repair_only', False)))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--start-at-splice', '239', '--splice-merge-bests'])
    main()
    assert calls == [
        (('230', '239', '240', '250', 'end'), True, False),
        (('239',), False, False),
        (('240',), False, False),
        (('250',), False, False),
        (('250',), False, False),
        (('end',), False, False),
        (('230', '239', '240', '250', 'end'), True, False),
    ]


def test_alt_summary_displays_all_route_lines_without_writes(tmp_path, monkeypatch, capsys):
    """A summary includes divergent stages AND the shared prefix/rejoin."""
    from nv14_replay import encode_complex_replay
    _level, source, output, argv = _make_routes(tmp_path)
    (tmp_path / '97-1_240.txt').write_text(encode_complex_replay(source) + '\n')
    original = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setattr(us, '_search_stage', lambda *_a, **_kw:
                        pytest.fail('summary invoked search'))
    monkeypatch.setattr(sys, 'argv', argv + ['--ls-splice'])
    main()
    stdout = capsys.readouterr().out
    assert '[auto:user-splice:summary:route] alternate: 230 -> 240 -> end' in stdout
    assert "source [auto:user-splice:summary:propagated] '240':" in stdout or (
        "source [auto:user-splice:summary:pending] '240':" in stdout)
    assert "source [auto:user-splice:summary:empty] 'end':" in stdout
    assert '[alternate route]' in stdout
    assert {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == original
    assert not output.exists()



def _setup_alt_start_dispatch(tmp_path, monkeypatch, primary, alt):
    """Build a real CLI fixture; mock only the native completion probe."""
    from types import SimpleNamespace
    import nv14_cli as cli
    from nv14_engine import InputFrame
    from nv14_replay import encode_complex_replay
    from tests.test_auto import _running_exit_level

    level = _running_exit_level()
    frames = (InputFrame(right=True),) * 29
    source = tmp_path / 'source.txt'
    source.write_text(f'$test#author#{level.source_level_string}#'
                      f'{encode_complex_replay(frames)}#\n')
    goals = tmp_path / 'goals'
    goals.mkdir()
    for name in set((*primary, *alt)):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    cfg = tmp_path / 'config.toml'
    cfg.write_text('[auto]\nsplice-search="both"\nsplice-iterations=4\n'
                   'runs=1\nseed=0\n')
    routes = tmp_path / 'routes.toml'
    import json
    routes.write_text('[multi-splicer]\n'
                      'splice-files=' + json.dumps(list(primary)) + '\n'
                      'alt-route=' + json.dumps(list(alt)) + '\n')
    monkeypatch.setattr(cli, 'evaluate_replay_with_sentinel',
                        lambda _level, replay, **_kw: SimpleNamespace(
                            valid=True, finish_tick=len(replay)))
    return ['optimize_replay.py', 'auto', str(source), '--config', str(cfg),
            '--auto-splice-directory', str(goals),
            '--output', str(tmp_path / 'best.txt'),
            '--replay-output', str(tmp_path / 'best-replay.txt'),
            '--splice-config', str(routes), '--auto-runs', '1']


def test_start_at_alternate_exclusive_stage_searches_its_route_suffix(
    tmp_path, monkeypatch, capsys,
):
    """Reproduce --start-at-splice 211 with the user's exact short branch."""
    primary = ('98', '159', '236', '272', 'end')
    alternate = ('98', '211', '246', '272')
    argv = _setup_alt_start_dispatch(tmp_path, monkeypatch, primary, alternate)
    parsed = parse_arguments(argv[1:] + ['--start-at-splice', '211'])
    assert parsed.auto_splice_alt_route == ('98', '211', '246', '272', 'end')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs.get('start_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--start-at-splice', '211', '--splice-speed', 'fast'])
    main()
    assert calls == [(('98', '211', '246', '272', 'end'), '211')]
    output = capsys.readouterr().out
    assert "'211' selects the alternate route" in output
    assert 'alternate-branch:' not in output


def test_start_at_second_alternate_stage_keeps_shared_rejoin_and_end(
    tmp_path, monkeypatch,
):
    argv = _setup_alt_start_dispatch(
        tmp_path, monkeypatch, ('230', '239', '250', 'end'),
        ('230', '240', '241', '250'))
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs.get('start_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--start-at-splice', '241'])
    main()
    assert calls == [(('230', '240', '241', '250', 'end'), '241')]


def test_start_at_unlisted_stage_reports_both_routes(tmp_path, monkeypatch):
    argv = _setup_alt_start_dispatch(
        tmp_path, monkeypatch, ('98', '159', '236', '272', 'end'),
        ('98', '211', '246', '272'))
    monkeypatch.setattr(sys, 'argv', argv + ['--start-at-splice', '212'])
    with pytest.raises(SystemExit, match='start splice .*not in either named route'):
        main()


@pytest.mark.parametrize(('start', 'expected'), [
    ('211', True), ('246', True), ('98', False), ('272', False),
    ('159', False), ('236', False), ('missing', False), (None, False),
])
def test_explicit_start_route_selection_for_primary_and_short_alt(start, expected):
    primary = ('98', '159', '236', '272', 'end')
    alternate = _expand_named_splice_alt_route(primary, ('98', '211', '246', '272'))
    assert alternate == ('98', '211', '246', '272', 'end')
    assert _start_selects_alternate_route(primary, alternate, start) is expected


def test_alt_branch_toml_cli_and_primary_default(tmp_path):
    _level, _source, _output, argv = _make_routes(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    args = parse_arguments(argv[1:])
    assert args.auto_splice_alt_branch == 9
    assert args.auto_splice_alt_route == ('230', '240', 'end')
    assert parse_arguments(argv[1:] + ['--splice-alt-branch', '4']).auto_splice_alt_branch == 4
    assert parse_arguments(argv[1:] + ['--splice-branch', '5']).auto_splice_alt_branch == 5
    assert parse_arguments(argv[1:] + ['--auto-splice-alt-branch', '0']).auto_splice_alt_branch == 0
    for bad in ('-1', 'text'):
        with pytest.raises(SystemExit):
            parse_arguments(argv[1:] + ['--splice-alt-branch', bad])
    routes.write_text(routes.read_text().replace('branch = 9', 'branch = -1'))
    with pytest.raises(SystemExit, match='invalid value for TOML key'):
        parse_arguments(argv[1:])


def _ltm_alt_branch_route(tmp_path, *, include_branch=True):
    from nv14_ltm import LEVEL_DATABASE_NAME
    from tests.test_ltm import _write_ltm, _basic_config

    level, _source, _output, argv = _make_routes(tmp_path)
    src = tmp_path / '00-0.ltm'
    def input_log(key):
        lines = ['|Mboot:0|', '|K20|Mboot:1|']
        lines.extend(f'|K{key}|' for _ in range(14))
        lines.extend(['|', '|'])
        return ('\n'.join(lines) + '\n').encode('utf-8')
    _write_ltm(src, input_log('ff53'), config=_basic_config(18),
               extra_members=(('inputs9', input_log('ff51')),)
               if include_branch else ())
    (tmp_path / LEVEL_DATABASE_NAME).write_text(
        f'$00-0 LTM branch test#author##{level.source_level_string}#\n')
    argv[2] = str(src)
    argv[argv.index('--output') + 1] = str(tmp_path / 'optim.ltm')
    return argv


def test_configured_ltm_branch_seeds_alternate_only_not_primary(tmp_path, monkeypatch, capsys):
    from nv14_engine import InputFrame
    argv = _ltm_alt_branch_route(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        first = frames[0]
        calls.append((tuple(stage.name for stage in stages), first.left, first.right,
                      kwargs.get('initial_seeds')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1'])
    main()
    assert [item[0] for item in calls] == [('230',), ('240',), ('end',), ('end',)]
    assert calls[0][1:3] == (False, True)  # inputs, primary
    assert calls[1][1:3] == (True, False)  # inputs9, alternate
    assert calls[1][3][0][0] == InputFrame(left=True)
    assert calls[2][1:3] == (False, True)
    assert calls[3][1:3] == (True, False)
    assert 'alternate route input: inputs9' in capsys.readouterr().out


def test_distinct_route_beginnings_rejoin_at_100_using_inputs9(
    tmp_path, monkeypatch, capsys,
):
    """The primary starts at 77; inputs9 starts at 42 and rejoins at 100."""
    argv = _ltm_alt_branch_route(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('77', '100', '121', '42', '82'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\n'
                      'splice-files=["77","100","121","end"]\n'
                      'alt-route=["42","82","100"]\n'
                      'branch=9\n')
    args = parse_arguments(argv[1:])
    assert args.auto_splice_alt_route == ('42', '82', '100', '121', 'end')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(s.name for s in stages), frames[0].left,
                      frames[0].right, kwargs.get('merge_only', False)))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '1', '--no-final-auto'])
    main()
    stages = [item[0] for item in calls if not item[3]]
    assert stages == [
        ('77',), ('42', '82'), ('100',), ('100',), ('121', 'end')]
    assert calls[0][1:3] == (False, True)   # primary 'inputs'
    assert calls[1][1:3] == (True, False)   # alternate 'inputs9'
    log = capsys.readouterr().out
    assert 'alternate route input: inputs9' in log
    assert 'primary-branch' in log and 'alternate-branch' in log


def test_distinct_route_beginning_can_be_selected_directly(
    tmp_path, monkeypatch,
):
    argv = _setup_alt_start_dispatch(
        tmp_path, monkeypatch, ('77', '100', '121', 'end'),
        ('42', '82', '100'))
    args = parse_arguments(argv[1:] + ['--start-at-splice', '42'])
    assert args.auto_splice_alt_route == ('42', '82', '100', '121', 'end')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(s.name for s in stages), kwargs.get('start_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--start-at-splice', '42', '--no-final-auto'])
    main()
    assert calls == [(('42', '82', '100', '121', 'end'), '42')]


def test_missing_alt_branch_errors_unless_alt_route_skipped(tmp_path, monkeypatch):
    argv = _ltm_alt_branch_route(tmp_path, include_branch=False)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1'])
    with pytest.raises((ValueError, SystemExit), match='inputs9'):
        main()
    calls = []
    monkeypatch.setattr(us, 'optimise_user_splices', lambda _l, frames, stages, _c, **kw:
                        (calls.append(tuple(s.name for s in stages)) or
                         us.UserSpliceResult(tuple(frames), 0, 0, 0)))
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1', '--splice-skip-alt-route'])
    main()
    assert calls == [('230', 'end')]


def test_alt_branch_on_non_ltm_input_is_rejected(tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1'])
    with pytest.raises((ValueError, SystemExit), match='requires an LTM input movie'):
        main()


def test_start_at_alt_only_uses_configured_ltm_branch(tmp_path, monkeypatch):
    argv = _ltm_alt_branch_route(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    seen = []

    def fake_search(_level, frames, stages, _config, **kwargs):
        seen.append((tuple(stage.name for stage in stages), frames[0].left))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1',
                                           '--start-at-splice', '240'])
    main()
    assert seen == [(('230', '240', 'end'), True)]


def test_merge_does_not_load_an_unused_missing_editor_branch(tmp_path, monkeypatch):
    argv = _ltm_alt_branch_route(tmp_path, include_branch=False)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    calls = []
    monkeypatch.setattr(us, 'optimise_user_splices', lambda _l, frames, stages, _c, **kw:
                        (calls.append(tuple(s.name for s in stages)) or
                         us.UserSpliceResult(tuple(frames), 0, 0, 0)))
    monkeypatch.setattr(sys, 'argv', argv + ['--splice-merge-only'])
    main()
    assert calls  # The merge can run from the primary input and saved checkpoints.


def test_alternate_rejoin_has_stable_best_even_when_primary_wins(
        tmp_path, monkeypatch, capsys):
    """The alternate's seam checkpoint must not depend on the winning route."""
    from nv14_engine import InputFrame
    from nv14_replay import decode_complex_replay, editable_frames

    _level, source, _saved, _output, _packed, argv = _setup(tmp_path)
    faster = (InputFrame(left=True),) + tuple(source[1:])
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    alternate_candidate = [tuple(source)]

    def fake_search(_level, frames, stages, config, **kwargs):
        names = tuple(stage.name for stage in stages)
        candidate = (faster if names == ('239',)
                     else alternate_candidate[0] if names == ('240',)
                     else tuple(frames))
        if kwargs.get('stage_result_callback') is not None:
            kwargs['stage_result_callback'](names[-1], candidate)
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--start-at-splice', '239'])
    main()

    stable = tmp_path / '97-1_250_alt_route.txt'
    meta = tmp_path / 'optim_250_alt_route.alt_route.json'
    assert stable.is_file() and meta.is_file()
    assert tuple(editable_frames(decode_complex_replay(stable.read_text()).frames)) == tuple(source)
    import json
    assert json.loads(meta.read_text())['route'] == 'alternate'
    assert (tmp_path / '97-1_250.txt').is_file()  # overall winner remains primary
    assert 'saved alternate route' in capsys.readouterr().out

    # The next search is worse for the alternate route. Its independent
    # history must not regress even when the current primary is stronger.
    alternate_candidate[0] = tuple(source)
    before = stable.read_bytes()
    main()
    assert stable.read_bytes() == before


def test_alternate_rejoin_remains_accessible_when_it_wins(
        tmp_path, monkeypatch):
    """A stable alt-labelled file exists even if normal stage output is alt."""
    from nv14_engine import InputFrame
    from nv14_replay import decode_complex_replay, editable_frames

    _level, source, _saved, _output, _packed, argv = _setup(tmp_path)
    alt_winner = (InputFrame(left=True),) + tuple(source[1:])
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')

    def fake_search(_level, frames, stages, config, **kwargs):
        names = tuple(stage.name for stage in stages)
        candidate = alt_winner if names == ('240',) else tuple(frames)
        callback = kwargs.get('stage_result_callback')
        if callback is not None:
            callback(names[-1], candidate)
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--start-at-splice', '239'])
    main()
    stable = tmp_path / '97-1_250_alt_route.txt'
    assert stable.is_file()
    assert tuple(editable_frames(decode_complex_replay(stable.read_text()).frames)) == alt_winner
    assert (tmp_path / '97-1_250_other_route.txt').is_file()


def test_alternate_rejoin_writes_stable_ltm_from_inputs9(
        tmp_path, monkeypatch):
    """The saved alt-route LTM is openable and has alt replay in its inputs."""
    from nv14_ltm import LtmMovie
    from nv14_replay import editable_frames

    argv = _ltm_alt_branch_route(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\nbranch=9\n')

    def fake_search(_level, frames, stages, _config, **kwargs):
        callback = kwargs.get('stage_result_callback')
        if callback is not None:
            callback(stages[-1].name, tuple(frames))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '1', '--start-at-splice', '239'])
    main()
    result = tmp_path / 'optim_250_alt_route.ltm'
    assert result.is_file()
    assert (tmp_path / '97-1_250_alt_route.txt').is_file()
    assert (tmp_path / 'optim_250_alt_route.alt_route.json').is_file()
    assert editable_frames(LtmMovie.load(result).replay_frames)[0].left

    # The saved LTM is directly checkable against the shared rejoin goal
    # without the source movie's inputs9 becoming a second check target.
    before = result.read_bytes()
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', 'auto', str(result),
        '--config', argv[argv.index('--config') + 1],
        '--splice-config', str(routes),
        '--auto-splice-directory', str(goals),
        '--level-id', '00-0',
        '--check-splices', '--check-splice', '250',
        '--splice-skip-alt-route',
    ])
    main()
    assert result.read_bytes() == before


def test_alternate_checkpoint_saved_under_stronger_unlabelled_overall_best(
        tmp_path, monkeypatch):
    """An older global seam winner must not cause the alt candidate to vanish."""
    from nv14_engine import InputFrame
    from nv14_replay import decode_complex_replay, editable_frames, encode_complex_replay
    from tests.test_user_splice_list_summary import _write_combined

    level, source, _saved, _output, _packed, argv = _setup(tmp_path)
    stronger = (InputFrame(left=True),) + tuple(source[1:])
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    # Simulate an existing overall-best file from before branch provenance
    # was recorded. Neither new rejoin candidate beats it.
    _write_combined(tmp_path / 'optim_250.txt', level, stronger)
    (tmp_path / '97-1_250.txt').write_text(encode_complex_replay(stronger) + '\n')

    def fake_search(_level, frames, stages, config, **kwargs):
        callback = kwargs.get('stage_result_callback')
        if callback is not None:
            callback(stages[-1].name, tuple(source))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--start-at-splice', '239'])
    main()
    saved_alt = tmp_path / '97-1_250_alt_route.txt'
    assert saved_alt.is_file()
    assert tuple(editable_frames(decode_complex_replay(saved_alt.read_text()).frames)) == tuple(source)
    assert tuple(editable_frames(decode_complex_replay(
        (tmp_path / '97-1_250.txt').read_text()).frames)) == stronger


def test_stop_at_splice_before_rejoin_keeps_outer_rounds_and_merge(
        tmp_path, monkeypatch, capsys):
    """A bounded search is not a request to end the campaign or merge work."""
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs.get('merge_only', False), kwargs.get('resume_outer_round')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '2', '--no-inter-round-auto',
        '--stop-at-splice', '239', '--splice-merge-bests'])
    main()
    assert calls == [
        (('230', '239', '240', '250', 'end'), True, None),
        (('230', '239'), False, 0),
        (('230', '239'), False, 1),
        (('230', '239', '240', '250', 'end'), True, None),
    ]
    output = capsys.readouterr().out
    assert 'full route round 1/2' in output
    assert 'full route round 2/2' in output
    assert 'alternate-branch: 240' not in output


def test_stop_at_rejoin_searches_both_routes_but_not_suffix(
        tmp_path, monkeypatch):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append(tuple(stage.name for stage in stages))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '2', '--no-inter-round-auto',
        '--stop-at-splice', '250'])
    main()
    assert calls == [('230',), ('239',), ('240',), ('250',), ('250',)] * 2
    assert ('end',) not in calls


def test_stop_at_shared_suffix_still_interleaves_both_routes(
        tmp_path, monkeypatch):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250', '260'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","260","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append(tuple(stage.name for stage in stages))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--stop-at-splice', '260'])
    main()
    assert calls == [('230',), ('239',), ('240',), ('250',), ('250',), ('260',)]


def test_stop_at_alt_only_selects_alt_branch_and_validates_missing_stop(
        tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs.get('stop_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '2', '--no-inter-round-auto', '--stop-at-splice', '240'])
    main()
    assert calls == [(('230', '240', 'end'), '240')]
    monkeypatch.setattr(sys, 'argv', argv + [
        '--auto-runs', '1', '--stop-at-splice', 'unknown'])
    with pytest.raises(SystemExit, match="stop splice 'unknown'"):
        main()


def test_stop_at_shared_prefix_still_merges_alternative_archive(
        tmp_path, monkeypatch):
    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    goals = tmp_path / 'goals'
    for name in ('239', '240', '250'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\n')
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs.get('merge_only', False)))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + [
        '--splice-config', str(routes), '--auto-runs', '1',
        '--stop-at-splice', '230', '--splice-merge-bests'])
    main()
    assert calls == [
        (('230', '239', '240', '250', 'end'), True),
        (('230',), False),
        (('230', '239', '240', '250', 'end'), True),
    ]


def test_stop_at_alternate_only_uses_configured_ltm_branch(tmp_path, monkeypatch):
    argv = _ltm_alt_branch_route(tmp_path)
    routes = tmp_path / 'routes.toml'
    routes.write_text(routes.read_text() + 'branch = 9\n')
    seen = []

    def fake_search(_level, frames, stages, _config, **kwargs):
        seen.append((tuple(stage.name for stage in stages), frames[0].left,
                     kwargs.get('stop_at')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '2', '--no-inter-round-auto',
                                           '--stop-at-splice', '240'])
    main()
    assert seen == [(('230', '240', 'end'), True, '240')]


def test_start_first_round_only_after_rejoin_restores_full_alternate_route(
        tmp_path, monkeypatch, capsys):
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs.get('resume_outer_round')))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '2', '--no-inter-round-auto',
        '--start-at-splice', 'end', '--start-at-splice-first-round-only'])
    main()
    assert calls == [(('end',), 0), (('230',), 1), (('240',), 1),
                     (('end',), 1), (('end',), 1)]
    assert "round 2: starting again from '230'" in capsys.readouterr().out


def test_start_first_round_only_alternate_resume_restores_full_route(
        tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []
    interrupt = [True]

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append((tuple(stage.name for stage in stages),
                      kwargs.get('resume_outer_round')))
        if interrupt[0] and config.rounds == 2:
            interrupt[0] = False
            raise KeyboardInterrupt()
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '2', '--no-inter-round-auto',
        '--start-at-splice', 'end', '--start-at-splice-first-round-only'])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 130
    assert calls == [(('end',), 0), (('230',), 1)]
    main()
    assert calls[2:] == [(('230',), 1), (('240',), 1),
                         (('end',), 1), (('end',), 1)]


@pytest.mark.parametrize('objective', ['max-x', 'earliest-arrival'])
def test_isolated_rejoin_keeps_completed_best_as_score_only(monkeypatch, objective):
    """Use the real coordinator, not a stub of optimise_user_splices."""
    from nv14_auto import evaluate_replay_with_sentinel
    from nv14_engine import InputFrame
    from nv14_endpoint import EndpointGoal, EndpointEvaluator
    from nv14_random_splice import RandomSpliceConfig
    from tests.test_random_splice import _baseline

    level, primary, _ = _baseline()
    alternate = (InputFrame(left=True), *primary[1:], InputFrame(right=True), InputFrame(right=True))
    assert evaluate_replay_with_sentinel(level, alternate).finish_tick == len(alternate) == 31
    goal = (EndpointGoal(25, objective, target_region=(80, 90, 130, 138))
            if objective == 'earliest-arrival' else EndpointGoal(10, objective))
    evaluator = EndpointEvaluator(level, goal)
    assert evaluator.evaluate(primary).objective_key < evaluator.evaluate(alternate).objective_key
    stage = us.UserSpliceStage('seam', goal, 0, goal.target_frame)
    searched, observed, frontier, writes = [], [], [], []

    def no_mutations(_level, frames, *_args, **_kwargs):
        searched.append(tuple(frames))
        return [], 0, 1

    monkeypatch.setattr(us, '_search_stage', no_mutations)
    result = us.optimise_user_splices(
        level, alternate, (stage,),
        RandomSpliceConfig(iterations=4, workers=1, rounds=1, frontier=2),
        completion_policy='checkpoint', saved_final_frames=primary,
        seed_from_saved_final=False, saved_stage_candidates={}, saved_stage_frontiers={},
        stage_result_callback=lambda name, frames: observed.append((name, frames)),
        frontier_callback=lambda _name, frames: frontier.extend(frames),
        best_callback=writes.append)
    assert searched == [alternate]
    assert observed == [('seam', alternate)]
    assert primary not in frontier
    # Do not undo the previous absolute-best protection: the full-run record
    # remains primary, even though it is not an eligible branch-local seed.
    assert result.frames == primary
    assert writes == []


@pytest.mark.parametrize('legacy', ['none', 'wrong-route', 'valid-alt', 'stale-hash',
                                    'polluted-branch'])
def test_real_alternate_seam_persists_slower_branch(tmp_path, monkeypatch, capsys, legacy):
    """Exercise real stage selection and real LTM/TXT route exports."""
    import hashlib
    import json
    from nv14_auto import evaluate_replay_with_sentinel
    from nv14_endpoint import EndpointEvaluator
    from nv14_engine import InputFrame
    from nv14_ltm import LtmMovie
    from nv14_replay import decode_complex_replay, editable_frames
    from tests.test_ltm import _write_ltm, _basic_config
    from tests.test_random_splice import _baseline

    argv = _ltm_alt_branch_route(tmp_path)
    level, primary, _ = _baseline()
    alternate = (InputFrame(left=True), *primary[1:], InputFrame(right=True), InputFrame(right=True))

    def log(frames):
        lines = ['|Mboot:0|', '|K20|Mboot:1|']
        lines += ['|Kff51|' if f.left else '|Kff53|' for f in frames]
        return ('\n'.join((*lines, '|', '|')) + '\n').encode()

    source = tmp_path / '00-0.ltm'
    _write_ltm(source, log(primary), config=_basic_config(len(primary)+4),
               extra_members=(('inputs9', log(alternate)),))
    assert tuple(editable_frames(LtmMovie.load(source).replay_frames)) == primary
    assert evaluate_replay_with_sentinel(level, primary).finish_tick == len(primary) == 29
    assert evaluate_replay_with_sentinel(level, alternate).finish_tick == len(alternate) == 31
    goals = tmp_path / 'goals'
    for name in ('239', '240'):
        (goals / f'{name}.txt').write_text(
            '[local]\nobjective="max-x"\ntarget-frame=10\nrange="0:10"\n')
    (goals / '250.txt').write_text(
        '[local]\nobjective="earliest-arrival"\ntarget-frame=25\nrange="0:25"\n'
        'target-region="80:90,130:138"\n')
    routes = tmp_path / 'routes.toml'
    routes.write_text('[multi-splicer]\nsplice-files=["230","239","250","end"]\n'
                      'alt-route=["230","240","250"]\nbranch=9\n')
    argv += ['--auto-runs', '1', '--start-at-splice', '239', '--stop-at-splice', '250']
    args = parse_arguments(argv[1:])
    seam = cli._load_named_splice_stages(level, primary, args, goals, ('250',))[0]
    assert EndpointEvaluator(level, seam.goal).evaluate(primary).frame == 17
    assert EndpointEvaluator(level, seam.goal).evaluate(alternate).frame == 19
    stable = tmp_path / 'optim_250_alt_route.ltm'
    text = tmp_path / '97-1_250_alt_route.txt'
    meta = tmp_path / 'optim_250_alt_route.alt_route.json'
    seen = []

    def no_mutations(_level, frames, stage, *_args, **_kwargs):
        seen.append((stage.name, tuple(frames)))
        return [], 0, 1

    monkeypatch.setattr(us, '_search_stage', no_mutations)
    monkeypatch.setattr(sys, 'argv', argv)
    if legacy in ('wrong-route', 'valid-alt'):
        body = primary if legacy == 'wrong-route' else alternate
        _write_ltm(stable, log(body), config=_basic_config(len(body)+4))
        meta.write_text(json.dumps({'version': 1, 'route': 'alternate',
                                    'identity': cli._user_splice_frontier_identity(level, seam)}))
    elif legacy == 'polluted-branch':
        # Old startup promotion also polluted the divergent stage archive.
        _write_ltm(tmp_path / 'optim_240.ltm', log(primary),
                   config=_basic_config(len(primary)+4))
    elif legacy == 'stale-hash':
        # Generate correct metadata, then replace the movie behind its back.
        main()
        assert stable.is_file()
        _write_ltm(stable, log(primary), config=_basic_config(len(primary)+4))
        seen.clear()
    main()
    assert ('250', alternate) in seen
    assert tuple(editable_frames(LtmMovie.load(stable).replay_frames)) == alternate
    assert tuple(editable_frames(decode_complex_replay(text.read_text()).frames)) == alternate
    record = json.loads(meta.read_text())
    assert record['version'] == 2 and record['route'] == 'alternate'
    assert record['movie_sha256'] == hashlib.sha256(stable.read_bytes()).hexdigest()
    normal = tmp_path / 'optim_250.ltm'
    assert tuple(editable_frames(LtmMovie.load(normal).replay_frames)) == primary
    if legacy in ('wrong-route', 'stale-hash'):
        backup = stable.with_name(stable.name + '.unverified-route.bak')
        assert tuple(editable_frames(LtmMovie.load(backup).replay_frames)) == primary
    elif legacy == 'valid-alt':
        assert not stable.with_name(stable.name + '.unverified-route.bak').exists()
    # On a second invocation the correct historical branch stays independent.
    before = stable.read_bytes()
    main()
    assert stable.read_bytes() == before
