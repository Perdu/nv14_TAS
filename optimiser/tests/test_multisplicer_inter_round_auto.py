"""Rebased patch 170: whole-run Auto between rounds and after final merge."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import nv14_cli as cli
from nv14_auto import AutoCandidate, AUTO_OBJECTIVE_SPEEDRUN
from nv14_engine import InputFrame


def _args(*extra):
    return cli.build_parser().parse_args(["auto", "replay.ltm", "--auto-random-splice", "--auto-splice-mode", "user", "--auto-splice-files", "478,end", *extra])


def _test_eval(frames, *, distance=1.0, complete=True, exit_index=None):
    return SimpleNamespace(
        valid=complete, finish_tick=(len(frames) if complete else None),
        pre_finish_exit_distance=distance, completed_exit_index=exit_index,
        final_gold_mask=0, gold_bonus_ticks=0,
    )


def test_inter_round_auto_skip_modes_and_opt_out():
    assert cli._inter_round_multisplicer_auto_enabled(_args())
    assert cli._inter_round_multisplicer_auto_enabled(_args("--start-at-splice", "478"))
    for options in (("--no-inter-round-auto",), ("--stop-at-splice", "478"),
                    ("--single-splice", "478"), ("--merge",),
                    ("--repair",), ("-l",)):
        assert not cli._inter_round_multisplicer_auto_enabled(_args(*options))


@pytest.mark.parametrize("backend", ["endpoint-auto", "local", "hybrid", "both"])
def test_single_named_goal_does_not_run_whole_level_auto(tmp_path, monkeypatch, backend):
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_list_summary import _setup

    _, _, _, _, _, argv = _setup(tmp_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text(config_path.read_text().replace(
        'splice-files=["230","end"]', 'splice-files=["end"]').replace(
        'splice-search="both"', f'splice-search="{backend}"'))
    args = cli.parse_arguments(argv[1:])
    assert not cli._inter_round_multisplicer_auto_enabled(args)

    calls = []
    def search(_level, frames, stages, config, **kwargs):
        assert tuple(stage.name for stage in stages) == ("end",)
        assert kwargs["between_rounds"] is None
        calls.append(backend)
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, "optimise_user_splices", search)
    monkeypatch.setattr(cli, "_run_inter_round_multisplicer_auto",
                        lambda *a, **k: pytest.fail("unexpected global Auto"))
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert calls == [backend]


@pytest.mark.parametrize("mode", ["hybrid", "both"])
def test_single_goal_shortcut_disables_global_auto(tmp_path, mode):
    goal = tmp_path / "end.txt"
    goal.write_text('[local]\nobjective="min-x"\ntarget-frame=10\nrange="0:10"\n')
    args = cli.parse_arguments([mode, "replay.ltm", "--goal-config", str(goal)])
    assert not cli._inter_round_multisplicer_auto_enabled(args)


def test_one_primary_goal_with_multi_stage_alt_route_still_polishes():
    args = _args("--auto-splice-files", "end",
                 "--splice-alt-route", "alt,end")
    assert cli._inter_round_multisplicer_auto_enabled(args)
    args.auto_splice_skip_alt_route = True
    assert not cli._inter_round_multisplicer_auto_enabled(args)


def test_global_auto_stagnation_rounds_config_and_cli(tmp_path):
    default = _args()
    assert default.auto_splice_global_auto_stagnation_rounds == 5

    cfg = tmp_path / "multi.toml"
    cfg.write_text('[multi-splicer]\nfiles = ["end"]\nglobal-auto-stagnation-rounds = 8\n')
    from_config = cli.parse_arguments([
        'auto', 'replay.ltm', '--splice-config', str(cfg)])
    assert from_config.auto_splice_global_auto_stagnation_rounds == 8
    # The explicit CLI flag overrides the TOML value.
    cli_override = cli.parse_arguments([
        'auto', 'replay.ltm', '--splice-config', str(cfg),
        '--global-auto-stagnation-rounds', '3'])
    assert cli_override.auto_splice_global_auto_stagnation_rounds == 3
    alias = _args('--inter-round-auto-stagnation-rounds', '7')
    assert alias.auto_splice_global_auto_stagnation_rounds == 7
    # This setting does not affect the per-splice Auto stagnation limit.
    assert (cli_override.auto_splice_auto_stagnation_rounds ==
            default.auto_splice_auto_stagnation_rounds)
    for invalid in ('0', '-1', 'abc'):
        with pytest.raises(SystemExit):
            _args('--global-auto-stagnation-rounds', invalid)
    with pytest.raises(SystemExit, match='require --auto-random-splice'):
        cli.parse_arguments(['auto', 'replay.ltm', '--global-auto-stagnation-rounds', '3'])


def test_global_auto_stagnation_rounds_passes_to_inter_round_and_final_campaign(monkeypatch, tmp_path):
    frames = (InputFrame(right=True),) * 10
    monkeypatch.setattr(cli, 'evaluate_replay_with_sentinel',
                        lambda level, body: _test_eval(body))
    monkeypatch.setattr(cli, 'verify_trimmed_replay',
                        lambda level, body, **kwargs: _test_eval(body))
    observed = []

    def campaign(level, body, config, **kwargs):
        observed.append((kwargs['runs'], kwargs['stagnation_runs'],
                         kwargs['stagnation_distance_threshold'],
                         kwargs['stagnation_small_gain_min_remaining']))
        return SimpleNamespace(result=SimpleNamespace(
            best=AutoCandidate((*body, InputFrame()), _test_eval(body), 'same')),
            completed_runs=3, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    for final in (False, True):
        cli._run_inter_round_multisplicer_auto(
            object(), [frames], args=_args('--global-auto-stagnation-rounds', '3'),
            source=SimpleNamespace(), output_path=tmp_path / 'best.ltm',
            replay_output_path=None, level_identifier='55-4', color=False,
            round_number=1, final_pass=final)
    assert observed == [(0, 3, 0.1, 0), (0, 3, 0.1, 2)]


def test_inter_round_auto_campaign_is_unbounded_five_stagnant_and_full_replay(monkeypatch, tmp_path):
    """The outer multi-splicer --auto-runs=1 must not cap the final pass."""
    args = _args("--auto-runs", "1", "--iterations", "10", "--workers", "3")
    frames = tuple(InputFrame(right=True) for _ in range(10))
    shorter = frames[:9]
    seen = []
    written = []

    def evaluate(_level, body):
        return _test_eval(body, distance=(1.0 if len(body) == 10 else 0.9))

    monkeypatch.setattr(cli, "evaluate_replay_with_sentinel", evaluate)
    monkeypatch.setattr(cli, "verify_trimmed_replay", lambda level, body, **kwargs: evaluate(level, body))
    monkeypatch.setattr(cli, "_write_result", lambda *a: written.append(a[-1]))

    def campaign(level, source_frames, config, **kwargs):
        seen.append((tuple(source_frames), config, kwargs))
        assert kwargs["runs"] == 0
        assert kwargs["stagnation_runs"] == 5
        assert kwargs["workers"] == 3
        assert config.objective == AUTO_OBJECTIVE_SPEEDRUN
        assert config.range_start == 0 and config.range_end is None
        assert config.iterations == 10
        candidate = AutoCandidate((*shorter, InputFrame()), evaluate(level, shorter), "test")
        kwargs["best_callback"](candidate)
        kwargs["best_callback"](candidate)  # duplicate must not rewrite
        return SimpleNamespace(result=SimpleNamespace(best=candidate),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, "optimise_autonomous_campaign", campaign)
    cli._run_inter_round_multisplicer_auto(
        object(), [frames], args=args, source=SimpleNamespace(),
        output_path=tmp_path / "best.ltm", replay_output_path=None,
        level_identifier="55-4", color=False, round_number=1)
    assert len(seen) == 1 and seen[0][0] == frames
    assert len(written) == 1
    assert len(cli.editable_frames(cli.decode_complex_replay(written[0]).frames)) == 9


@pytest.mark.parametrize("final_pass", [False, True])
def test_global_auto_publishes_subpixel_same_frame_gain(monkeypatch, tmp_path, capsys, final_pass):
    body = (InputFrame(right=True),) * 10
    improved = (InputFrame(left=True),) + body[1:]
    written = []

    from tests.test_auto import _running_exit_level
    level = _running_exit_level()

    def evaluate(_level, frames):
        # The internal tie-break is centre-to-centre. The reported gap is
        # exactly 22 pixels smaller with the ordinary N player/door radii.
        return _test_eval(frames, distance=31.9 if tuple(frames) == improved else 32.0,
                          exit_index=0)

    monkeypatch.setattr(cli, "evaluate_replay_with_sentinel", evaluate)
    monkeypatch.setattr(cli, "verify_trimmed_replay",
                        lambda level, frames, **kwargs: evaluate(level, frames))
    monkeypatch.setattr(cli, "_write_result", lambda *a: written.append(a[-1]))

    def campaign(level, frames, config, **kwargs):
        assert kwargs["stagnation_distance_threshold"] == 0.1
        assert kwargs["stagnation_small_gain_min_remaining"] == (2 if final_pass else 0)
        candidate = AutoCandidate((*improved, InputFrame()), evaluate(level, improved), "test")
        kwargs["best_callback"](candidate)
        return SimpleNamespace(result=SimpleNamespace(best=candidate),
                               completed_runs=9, interrupted=False)

    monkeypatch.setattr(cli, "optimise_autonomous_campaign", campaign)
    winner = cli._run_inter_round_multisplicer_auto(
        level, [body], args=_args(), source=SimpleNamespace(),
        output_path=tmp_path / "best.ltm", replay_output_path=None,
        level_identifier="55-4", color=False, round_number=1, final_pass=final_pass)
    assert winner == improved
    assert len(written) == 1
    assert "10 frames; exit distance 10 -> 9.9 px; saved" in capsys.readouterr().out


def test_inter_round_auto_skips_uncompleted_stage_only_candidates(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "evaluate_replay_with_sentinel",
                        lambda level, body: _test_eval(body, complete=False))
    monkeypatch.setattr(cli, "optimise_autonomous_campaign",
                        lambda *a, **k: pytest.fail("must not run Auto on dead checkpoints"))
    cli._run_inter_round_multisplicer_auto(
        object(), [[InputFrame(jump=True)]], args=_args(),
        source=SimpleNamespace(), output_path=tmp_path / "best.ltm",
        replay_output_path=None, level_identifier="55-4", color=False, round_number=1)
    assert "skipped: no verified completed replay" in capsys.readouterr().out


def test_inter_round_auto_never_publishes_worse_or_unverified_candidate(monkeypatch, tmp_path):
    args = _args()
    body = (InputFrame(right=True),) * 10
    written = []

    def evaluate(_level, frames):
        return _test_eval(frames, distance=1.0)

    monkeypatch.setattr(cli, "evaluate_replay_with_sentinel", evaluate)
    def verify(level, frames, **kwargs):
        if len(frames) < 10:
            raise ValueError("completion changed after serialization")
        return evaluate(level, frames)
    monkeypatch.setattr(cli, "verify_trimmed_replay", verify)
    monkeypatch.setattr(cli, "_write_result", lambda *a: written.append(a[-1]))

    def campaign(level, frames, config, **kwargs):
        worse = AutoCandidate((*frames, InputFrame()), evaluate(level, frames), "not better")
        invalid = AutoCandidate((*frames[:9], InputFrame()),
                                _test_eval(frames[:9]), "invalid")
        kwargs["best_callback"](worse)
        kwargs["best_callback"](invalid)
        return SimpleNamespace(result=SimpleNamespace(best=worse),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, "optimise_autonomous_campaign", campaign)
    cli._run_inter_round_multisplicer_auto(
        object(), [body], args=args, source=SimpleNamespace(),
        output_path=tmp_path / "best.ltm", replay_output_path=None,
        level_identifier="55-4", color=False, round_number=1)
    assert not written


def test_inter_round_auto_toml_and_cli_switch(tmp_path):
    cfg = tmp_path / "multi.toml"
    cfg.write_text('[multi-splicer]\nfiles=["end"]\nno-inter-round-auto=true\n')
    args = cli.parse_arguments(["auto", "replay.ltm", "--splice-config", str(cfg)])
    assert args.auto_splice_no_inter_round_auto
    assert not cli._inter_round_multisplicer_auto_enabled(args)
    assert cli.parse_arguments(["auto", "replay.ltm", "--auto-splice-files", "end",
                                "--no-inter-round-auto"]).auto_splice_no_inter_round_auto
    with pytest.raises(SystemExit, match="require --auto-random-splice"):
        cli.parse_arguments(["auto", "replay.ltm", "--no-inter-round-auto"])


def test_inter_round_auto_uses_saved_completed_merge_result(monkeypatch, tmp_path):
    """The last stage return can lag a completed winner accepted by final merge."""
    from_current = (InputFrame(right=True),) * 13
    from_file = (InputFrame(right=True),) * 10
    saved_file = tmp_path / "best.ltm"
    saved_file.write_bytes(b"mock movie")
    source = SimpleNamespace(levels_file_path=None, level_id="55-4",
                             combined=SimpleNamespace(level_string="level"))
    monkeypatch.setattr(cli, "_load_source", lambda *a, **k:
                        SimpleNamespace(ltm_movie=object(),
                                        combined=SimpleNamespace(level_string="level")))
    monkeypatch.setattr(cli, "_probe_auto_ltm_completion_tail", lambda *a: from_file)
    def evaluate(_level, body):
        return _test_eval(body)
    monkeypatch.setattr(cli, "evaluate_replay_with_sentinel", evaluate)
    monkeypatch.setattr(cli, "verify_trimmed_replay", lambda level, body, **kwargs: evaluate(level, body))
    monkeypatch.setattr(cli, "_write_result", lambda *a:
                        pytest.fail("must not overwrite the winning saved replay"))
    selected = []
    def campaign(level, body, config, **kwargs):
        selected.append(tuple(body))
        return SimpleNamespace(result=SimpleNamespace(
            best=AutoCandidate((*body, InputFrame()), evaluate(level, body), "same")),
            completed_runs=5, interrupted=False)
    monkeypatch.setattr(cli, "optimise_autonomous_campaign", campaign)
    cli._run_inter_round_multisplicer_auto(
        object(), [from_current], args=_args(), source=source,
        output_path=saved_file, replay_output_path=None,
        level_identifier="55-4", color=False, round_number=1)
    assert selected == [from_file]


def test_between_round_callback_is_not_called_after_last_outer_round(monkeypatch, tmp_path):
    """The separate final Auto hook runs after the merged search returns."""
    from nv14_user_splice import UserSpliceStage, optimise_user_splices
    from nv14_endpoint import EndpointGoal
    from nv14_random_splice import RandomSpliceConfig
    from tests.test_random_splice import _baseline

    level, replay, _ = _baseline()
    stages = (UserSpliceStage('end', EndpointGoal(14, 'max-x'), 0, 14),)
    observed = []
    commits = []
    result = optimise_user_splices(
        level, replay, stages,
        RandomSpliceConfig(search_backend='local', iterations=1, rounds=3,
                           splice_rounds=1, workers=1, frontier=1),
        between_rounds=lambda completed, current: (
            observed.append((completed, current is not None,
                             list(commits))) or current),
        save_outer_round=commits.append)
    assert [entry[0] for entry in observed] == [1, 2]
    assert observed[0][2] == []
    assert observed[1][2] == [1]
    assert commits == [1, 2, 3, None]
    assert result.frames


def test_inter_round_auto_interruption_does_not_commit_outer_round():
    from nv14_user_splice import UserSpliceStage, optimise_user_splices
    from nv14_endpoint import EndpointGoal
    from nv14_random_splice import RandomSpliceConfig
    from tests.test_random_splice import _baseline

    level, replay, _ = _baseline()
    stages = (UserSpliceStage('end', EndpointGoal(14, 'max-x'), 0, 14),)
    commits = []

    def interrupt(_completed, _current):
        raise KeyboardInterrupt("Auto interrupted")

    with pytest.raises(KeyboardInterrupt):
        optimise_user_splices(
            level, replay, stages,
            RandomSpliceConfig(search_backend='local', iterations=1,
                               rounds=2, workers=1, frontier=1),
            between_rounds=interrupt, save_outer_round=commits.append)
    assert commits == []


def test_inter_round_auto_resume_skips_already_committed_round():
    from nv14_user_splice import UserSpliceStage, optimise_user_splices
    from nv14_endpoint import EndpointGoal
    from nv14_random_splice import RandomSpliceConfig
    from tests.test_random_splice import _baseline

    level, replay, _ = _baseline()
    stages = (UserSpliceStage('end', EndpointGoal(14, 'max-x'), 0, 14),)
    observed = []
    optimise_user_splices(
        level, replay, stages,
        RandomSpliceConfig(search_backend='local', iterations=1,
                           rounds=3, workers=1, frontier=1),
        resume_outer_round=1,
        between_rounds=lambda completed, current: observed.append(completed) or current)
    assert observed == [2]


def test_inter_round_auto_interrupted_campaign_retries(monkeypatch, tmp_path):
    args = _args()
    frames = (InputFrame(right=True),) * 10
    monkeypatch.setattr(cli, 'evaluate_replay_with_sentinel',
                        lambda level, body: _test_eval(body))
    monkeypatch.setattr(cli, 'verify_trimmed_replay',
                        lambda level, body, **kwargs: _test_eval(body))

    def interrupted(level, body, config, **kwargs):
        return SimpleNamespace(result=SimpleNamespace(
            best=AutoCandidate((*body, InputFrame()), _test_eval(body), 'same')),
            completed_runs=2, interrupted=True)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli._run_inter_round_multisplicer_auto(
            object(), [frames], args=args, source=SimpleNamespace(),
            output_path=tmp_path / 'best.ltm', replay_output_path=None,
            level_identifier='55-4', color=False, round_number=1)


def test_inter_round_auto_flag_alias_and_toml(tmp_path):
    args = _args('--no-final-auto')
    assert args.auto_splice_no_inter_round_auto
    assert not cli._inter_round_multisplicer_auto_enabled(args)
    cfg = tmp_path / 'multi.toml'
    cfg.write_text('[multi-splicer]\nfiles=["end"]\nno-final-auto = true\n')
    assert cli.parse_arguments(['auto', 'replay.ltm', '--splice-config', str(cfg)]).auto_splice_no_inter_round_auto


def test_inter_round_auto_alternate_route_between_complete_route_rounds(
        tmp_path, monkeypatch):
    """Both branches and the shared suffix finish before the global pass."""
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_alternative_routes import _make_routes
    _level, _source, _output, argv = _make_routes(tmp_path)
    observed = []

    def fake_search(_level, frames, stages, config, **kwargs):
        observed.append(('stages', config.rounds, tuple(s.name for s in stages),
                         kwargs.get('merge_only', False)))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    def fake_global(_level, candidates, **kwargs):
        observed.append(('auto', kwargs['round_number'], kwargs.get('final_pass', False)))
        return None

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(cli, '_run_inter_round_multisplicer_auto', fake_global)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '2', '--splice-merge-bests'])
    cli.main()
    global_calls = [call for call in observed if call[0] == 'auto']
    assert global_calls == [('auto', 1, False), ('auto', 2, True)]
    first_round = [i for i, call in enumerate(observed) if call[0] == 'stages' and call[1] == 1 and not call[3]]
    second_round = [i for i, call in enumerate(observed) if call[0] == 'stages' and call[1] == 2 and not call[3]]
    between_index = next(i for i, call in enumerate(observed) if call == ('auto', 1, False))
    last_index = next(i for i, call in enumerate(observed) if call == ('auto', 2, True))
    assert max(first_round) < between_index < min(second_round)
    assert last_index > max(second_round)
    final_merges = [i for i, call in enumerate(observed)
                    if call[0] == 'stages' and call[3]]
    assert final_merges and max(final_merges) < last_index


def test_final_auto_runs_after_one_alternate_route_round(tmp_path, monkeypatch):
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_alternative_routes import _make_routes
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, config, **kw):
        calls.append('merge' if kw.get('merge_only') else 'search')
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    def final_auto(_level, _candidates, **kwargs):
        calls.append(('auto', kwargs.get('final_pass', False)))
        return None

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(cli, '_run_inter_round_multisplicer_auto', final_auto)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1',
                                           '--splice-merge-bests'])
    cli.main()
    assert calls[-2:] == ['merge', ('auto', True)]
    assert calls.count(('auto', True)) == 1
    assert calls.count(('auto', False)) == 0


def test_inter_round_auto_publishes_faster_completion_into_next_search(monkeypatch):
    """Auto's full-run winner must become a next-round seed, not just a file."""
    import nv14_user_splice as us
    from nv14_user_splice import UserSpliceStage
    from nv14_endpoint import EndpointGoal
    from nv14_random_splice import RandomSpliceConfig
    from tests.test_user_splice_completed_checkpoint_propagation import _completions

    level, fast, slow = _completions()  # 29f and 34f completed runs
    stages = (UserSpliceStage('first', EndpointGoal(20, 'max-x'), 0, 20),)
    observed = []

    def no_candidates(_level, branch, stage, config, rng, **kwargs):
        observed.append(branch)
        return (), 0, 0

    monkeypatch.setattr(us, '_search_stage', no_candidates)
    calls = []
    def global_auto(completed_round, best):
        calls.append((completed_round, len(best)))
        return fast

    outcome = us.optimise_user_splices(
        level, slow, stages, RandomSpliceConfig(
            search_backend='local', iterations=1, rounds=2, workers=1, frontier=1),
        completion_policy='complete', between_rounds=global_auto,
        use_current_run=True)
    assert calls == [(1, 34)]
    assert outcome.frames == fast
    assert outcome.improvements >= 1
    # The next round's search sees a seed starting with the newly faster run.
    assert any(tuple(branch[:len(fast)]) == fast for branch in observed[1:])


def test_final_auto_after_normal_merge_with_one_round(tmp_path, monkeypatch):
    """The normal route must also polish after its final merge, even with 1 round."""
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_list_summary import _setup

    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, config, **kwargs):
        calls.append('splices')
        # The real optimiser does the final merge before returning.
        calls.append('final-merge')
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    def fake_global(_level, candidates, **kwargs):
        calls.append(('auto', kwargs['round_number'], kwargs.get('final_pass', False)))
        return None

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(cli, '_run_inter_round_multisplicer_auto', fake_global)
    monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1', '--splice-merge-bests'])
    cli.main()
    assert calls == ['splices', 'final-merge', ('auto', 1, True)]


def test_final_auto_skips_partial_route_and_opt_out(tmp_path, monkeypatch):
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_list_summary import _setup

    _level, _source, _saved, _output, _packed, argv = _setup(tmp_path)
    monkeypatch.setattr(us, 'optimise_user_splices', lambda _level, frames, stages, config, **kwargs:
                        us.UserSpliceResult(tuple(frames), 0, 0, 0))
    monkeypatch.setattr(cli, '_run_inter_round_multisplicer_auto',
                        lambda *a, **k: pytest.fail('Auto disabled by partial or opt-out'))
    for suffix in (['--stop-at-splice', '230'], ['--no-final-auto'],
                   ['--no-inter-round-auto']):
        monkeypatch.setattr(sys, 'argv', argv + ['--auto-runs', '1', *suffix])
        cli.main()


def test_final_auto_log_and_five_rounds(monkeypatch, tmp_path, capsys):
    """Final Auto has its own identity, without a fictitious next round."""
    frames = (InputFrame(right=True),) * 10
    monkeypatch.setattr(cli, 'evaluate_replay_with_sentinel',
                        lambda level, body: _test_eval(body))
    monkeypatch.setattr(cli, 'verify_trimmed_replay',
                        lambda level, body, **kwargs: _test_eval(body))
    called = []

    def campaign(level, body, config, **kwargs):
        called.append((kwargs['runs'], kwargs['stagnation_runs']))
        return SimpleNamespace(result=SimpleNamespace(
            best=AutoCandidate((*body, InputFrame()), _test_eval(body), 'same')),
            completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    cli._run_inter_round_multisplicer_auto(
        object(), [frames], args=_args(), source=SimpleNamespace(),
        output_path=tmp_path / 'best.ltm', replay_output_path=None,
        level_identifier='55-4', color=False, round_number=3, final_pass=True)
    out = capsys.readouterr().out
    assert '[auto:user-splice:final-auto]' in out
    assert 'after final merge:' in out
    assert 'between rounds 3 and 4' not in out
    assert called == [(0, 5)]


def test_global_auto_stage_promotion_compares_each_goal_and_keeps_replay_tail(monkeypatch):
    """The faster completed run can improve 'end' and other stage files.

    This is deliberately a full-physics endpoint scorer: a stage-local
    simulate-enemies=false override must not change acceptance of a checkpoint.
    """
    winner = (InputFrame(right=True), InputFrame(jump=True),
              InputFrame(left=True), InputFrame(right=True))
    old = (InputFrame(left=True),) * 4
    already_better = (InputFrame(jump=True),) * 4
    stages = (
        SimpleNamespace(name='early', goal=SimpleNamespace(target_frame=2, name='early'),
                        simulate_enemies=False),
        SimpleNamespace(name='other', goal=SimpleNamespace(target_frame=2, name='other')),
        SimpleNamespace(name='end', goal=SimpleNamespace(target_frame=10, name='end')),
    )
    seen_worlds = []

    class FakeEndpoint:
        def __init__(self, physics_world, goal):
            seen_worlds.append(physics_world)
            self.goal = goal

        def evaluate(self, frames):
            # Completion at frame 4 is genuine even though the 'end' deadline
            # is 10. Goal arrival is at frame 3, not at the deadline.
            if self.goal.name == 'other' and frames[0] == already_better[0]:
                score = 0
            else:
                score = {'early': {winner[0]: 0, old[0]: 3},
                         'other': {winner[0]: 5, old[0]: 7},
                         'end': {winner[0]: 0, old[0]: 1}}[self.goal.name][frames[0]]
            return SimpleNamespace(feasible=True, frame=3,
                                   objective_key=(score,))

    monkeypatch.setattr(__import__('nv14_endpoint'), 'EndpointEvaluator', FakeEndpoint)
    # The 'other' checkpoint already has a stronger goal score; it must stay.
    saves = []
    stages_saved = {'early': (old,), 'other': (already_better,), 'end': (old,)}
    world = object()
    improved = cli._promote_verified_global_auto_splice_bests(
        world, winner, stages, stages_saved,
        lambda name, movie: saves.append((name, movie)))
    assert improved == ('early', 'end')
    assert saves == [('early', winner), ('end', winner)]
    assert all(physics is world for physics in seen_worlds)
    # In particular the left/right controls AFTER 'early' were not overwritten.
    assert saves[0][1][-2:] == winner[-2:]


def test_global_auto_stage_promotion_rejects_post_finish_fixed_frame(monkeypatch):
    winner = (InputFrame(right=True),) * 4
    stage = SimpleNamespace(name='late', goal=SimpleNamespace(target_frame=12))

    class FakeEndpoint:
        def __init__(self, *_args):
            pass
        def evaluate(self, _frames):
            return SimpleNamespace(feasible=True, frame=12, objective_key=(0,))

    monkeypatch.setattr(__import__('nv14_endpoint'), 'EndpointEvaluator', FakeEndpoint)
    saved = []
    assert cli._promote_verified_global_auto_splice_bests(
        object(), winner, (stage,), {},
        lambda *args: saved.append(args)) == ()
    assert not saved


def test_global_auto_promotion_only_after_verified_absolute_gain(monkeypatch, tmp_path):
    source = (InputFrame(left=True),) * 10
    winner = (InputFrame(right=True),) * 9
    called = []
    written = []
    def evaluate(_level, body):
        return _test_eval(body, distance=0.5 if body == winner else 1.0)

    monkeypatch.setattr(cli, 'evaluate_replay_with_sentinel', evaluate)
    monkeypatch.setattr(cli, 'verify_trimmed_replay',
                        lambda level, body, **kwargs: evaluate(level, body))
    monkeypatch.setattr(cli, '_write_result', lambda *args: written.append(args[-1]))

    def campaign(level, body, config, **kwargs):
        worse = AutoCandidate((*source, InputFrame()), evaluate(level, source), 'not better')
        better = AutoCandidate((*winner, InputFrame()), evaluate(level, winner), 'better')
        kwargs['best_callback'](worse)
        kwargs['best_callback'](better)
        kwargs['best_callback'](better)
        return SimpleNamespace(result=SimpleNamespace(best=better),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    cli._run_inter_round_multisplicer_auto(
        object(), [source], args=_args(), source=SimpleNamespace(),
        output_path=tmp_path / 'best.ltm', replay_output_path=None,
        level_identifier='55-4', color=False, round_number=1,
        final_pass=True, stage_promotion=lambda frames: called.append(frames) or ('end',))
    assert called == [winner]
    assert len(written) == 1


def test_global_auto_promotion_real_completed_run_updates_end_and_other_goal():
    """The actual endpoint evaluator must accept an early completed 'end'."""
    from tests.test_user_splice_completed_checkpoint_propagation import _completions, _stages
    level, fast, slow = _completions()
    saved = []
    promoted = cli._promote_verified_global_auto_splice_bests(
        level, fast, _stages(), {'394': (slow,), 'end': (slow,)},
        lambda name, movie: saved.append((name, movie)))
    assert promoted == ('394', 'end')
    assert saved == [('394', fast), ('end', fast)]


def test_final_global_auto_saved_winner_updates_end_checkpoint_on_disk(tmp_path, monkeypatch, capsys):
    """Check the complete CLI save path, including the end-splice TXT output.

    Search is mocked, but both global Auto candidate verification and the
    per-splice endpoint evaluation run on the real native physics engine.
    """
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_list_summary import _setup, _write_combined
    from tests.test_user_splice_completed_checkpoint_propagation import _completions
    from nv14_auto import verify_trimmed_replay
    from nv14_replay import decode_complex_replay

    level, _source, _saved, output, _packed, argv = _setup(tmp_path)
    same_level, fast, slow = _completions()
    assert same_level.source_level_string == level.source_level_string
    _write_combined(tmp_path / 'source.txt', level, slow)
    (tmp_path / 'goals' / '230.txt').write_text(
        '[local]\nobjective="max-x"\ntarget-frame=20\nrange="0:20"\n')
    (tmp_path / 'goals' / 'end.txt').write_text(
        '[local]\nobjective="earliest-arrival"\ntarget-frame=40\n'
        'range="20:40"\ntarget-region="100:1000,120:180"\n')

    monkeypatch.setattr(us, 'optimise_user_splices',
                        lambda _level, frames, stages, config, **kwargs:
                        us.UserSpliceResult(tuple(frames), 0, 0, 0))

    def run_auto(native_level, body, config, **kwargs):
        assert len(body) == len(slow)
        checked = verify_trimmed_replay(native_level, fast)
        winner = AutoCandidate((*fast, InputFrame()), checked, 'test global winner')
        kwargs['best_callback'](winner)
        return SimpleNamespace(result=SimpleNamespace(best=winner),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', run_auto)
    monkeypatch.setattr(sys, 'argv', [*argv, '--auto-runs', '1'])
    cli.main()
    log = capsys.readouterr().out
    assert "propagated completed Auto gain to 2 splice checkpoint(s): '230', 'end'" in log
    assert 'existing output retained' not in log

    saved = cli._load_user_splice_checkpoints(
        {'230': (tmp_path / 'optim_230.txt', tmp_path / '97-1_230.txt'),
         'end': (tmp_path / 'optim_end.txt', tmp_path / '97-1_end.txt')},
        output, tmp_path / '97-1.txt')
    assert saved['230'][0] == fast
    assert saved['end'][0] == fast
    # The inputs after the early goal are the Auto winner's continuation,
    # not the original slow source's continuation.
    assert saved['230'][0][21:] == fast[21:]


def test_final_global_auto_ltm_stage_output_preserves_winner_and_end(tmp_path, monkeypatch):
    """The same propagated best must also be written to real LTM stage files."""
    import sys
    import nv14_user_splice as us
    from nv14_ltm import LtmMovie, LEVEL_DATABASE_NAME
    from nv14_auto import verify_trimmed_replay
    from tests.test_ltm import _write_ltm, _basic_config, _level_record
    from tests.test_user_splice_completed_checkpoint_propagation import _completions

    level, fast, slow = _completions()
    lines = ['|Mboot:0|', '|K20|Mboot:1|']
    lines.extend('|Kff53|' if f.right else '|' for f in slow)
    lines.extend(['|K61|Mpost:0|', '|Mpost:1|', '|Mpost:2|'])
    input_path = _write_ltm(tmp_path / '00-0.ltm',
                            ('\n'.join(lines) + '\n').encode(),
                            config=_basic_config(frame_count=len(lines)))
    database = tmp_path / LEVEL_DATABASE_NAME
    database.write_text(_level_record() + '\n')
    goals = tmp_path / 'goals'
    goals.mkdir()
    (goals / '230.txt').write_text(
        '[local]\nobjective="max-x"\ntarget-frame=20\nrange="0:20"\n')
    (goals / 'end.txt').write_text(
        '[local]\nobjective="earliest-arrival"\ntarget-frame=40\n'
        'range="20:40"\ntarget-region="100:1000,120:180"\n')
    config = tmp_path / 'config.toml'
    config.write_text('[auto]\nsplice-files=["230","end"]\n'
                      'splice-iterations=1\nruns=1\nbeam=1\nseed=0\n')
    output = tmp_path / 'optim.ltm'
    replay = tmp_path / '00-0.txt'
    monkeypatch.setattr(us, 'optimise_user_splices',
                        lambda _level, frames, stages, config, **kwargs:
                        us.UserSpliceResult(tuple(frames), 0, 0, 0))

    def run_auto(native_level, body, config, **kwargs):
        assert len(body) == len(slow)
        checked = verify_trimmed_replay(native_level, fast)
        best = AutoCandidate((*fast, InputFrame()), checked, 'LTM global winner')
        kwargs['best_callback'](best)
        return SimpleNamespace(result=SimpleNamespace(best=best),
                               completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', run_auto)
    monkeypatch.setattr(sys, 'argv', [
        'optimize_replay.py', 'auto', str(input_path), '--config', str(config),
        '--levels-file', str(database), '--auto-splice-directory', str(goals),
        '--output', str(output), '--replay-output', str(replay),
        '--workers', '1'])
    cli.main()
    for name in ('230', 'end'):
        ltm = LtmMovie.load(tmp_path / f'optim_{name}.ltm')
        text = (tmp_path / f'00-0_{name}.txt').read_text().strip()
        assert tuple(cli.editable_frames(ltm.replay_frames[:len(fast)])) == fast
        assert tuple(cli.editable_frames(cli.decode_complex_replay(text).frames)) == tuple(cli.editable_frames(ltm.replay_frames))


@pytest.mark.parametrize('final_pass', [False, True])
@pytest.mark.parametrize('stage_flags, expected', [
    ((False, True), True), ((True, False), True), ((False, False), False),
])
def test_global_auto_uses_enemy_world_for_all_resolved_stages(
        monkeypatch, tmp_path, capsys, final_pass, stage_flags, expected):
    from nv14_engine import parse_level_string
    from tests.test_user_splice_mixed_enemy_worlds import _guarded_level

    level = parse_level_string(_guarded_level(), simulate_enemies=False)
    frames = (InputFrame(right=True),) * 29
    stages = tuple(SimpleNamespace(simulate_enemies=enabled) for enabled in stage_flags)
    seen = []

    def evaluate(world, body):
        seen.append(world)
        return _test_eval(body)

    def campaign(world, body, config, **kwargs):
        seen.append(world)
        return SimpleNamespace(result=SimpleNamespace(
            best=AutoCandidate((*body, InputFrame()), _test_eval(body), 'same')),
            completed_runs=5, interrupted=False)

    monkeypatch.setattr(cli, 'evaluate_replay_with_sentinel', evaluate)
    monkeypatch.setattr(cli, 'verify_trimmed_replay', lambda world, body, **kw: evaluate(world, body))
    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    cli._run_inter_round_multisplicer_auto(
        level, [frames], args=_args(), source=SimpleNamespace(),
        output_path=tmp_path / 'best.ltm', replay_output_path=None,
        level_identifier='55-4', color=False, round_number=1,
        final_pass=final_pass, stages=stages)
    assert len(seen) >= 4
    assert all(world is seen[0] for world in seen)
    assert seen[0].simulate_enemies is expected
    assert any(type(obj).__name__ == 'FloorGuard' for obj in seen[0].objects) is expected
    assert f'simulate-enemies={str(expected).lower()}' in capsys.readouterr().out
    assert level.simulate_enemies is False


@pytest.mark.parametrize('final_pass', [False, True])
def test_global_auto_rejects_seed_killed_when_any_splice_enables_enemies(
        monkeypatch, tmp_path, capsys, final_pass):
    from nv14_engine import parse_level_string
    from tests.test_user_splice_mixed_enemy_worlds import _guarded_level

    level = parse_level_string(_guarded_level(), simulate_enemies=False)
    frames = (InputFrame(right=True),) * 29
    assert cli.evaluate_replay_with_sentinel(level, frames).valid
    monkeypatch.setattr(cli, 'optimise_autonomous_campaign',
                        lambda *a, **kw: pytest.fail('must not optimize a dead seed'))
    result = cli._run_inter_round_multisplicer_auto(
        level, [frames], args=_args(), source=SimpleNamespace(),
        output_path=tmp_path / 'best.ltm', replay_output_path=None,
        level_identifier='55-4', color=False, round_number=1,
        final_pass=final_pass,
        stages=(SimpleNamespace(simulate_enemies=False), SimpleNamespace(simulate_enemies=True)))
    assert result is None
    assert 'skipped: no verified completed replay under full physics' in capsys.readouterr().out


def test_cli_global_auto_inherits_mixed_splice_config_between_rounds_and_final(
        tmp_path, monkeypatch, capsys):
    import sys
    import nv14_user_splice as us
    from tests.test_user_splice_list_summary import _setup, _write_combined
    from tests.test_user_splice_completed_checkpoint_propagation import _completions

    level, _, _, _, _, argv = _setup(tmp_path)
    _, fast, _ = _completions()
    _write_combined(tmp_path / 'source.txt', level, fast)
    config = tmp_path / 'config.toml'
    config.write_text(config.read_text() + 'simulate-enemies=false\n')
    for name, enabled in [('230', False), ('end', True)]:
        path = tmp_path / 'goals' / f'{name}.txt'
        path.write_text(path.read_text() + f'simulate-enemies={str(enabled).lower()}\n')
    seen = []

    def search(world, frames, stages, config, **kwargs):
        assert world.simulate_enemies is True
        assert [stage.simulate_enemies for stage in stages] == [False, True]
        assert kwargs['between_rounds'](1, frames) == fast
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    def campaign(world, body, config, **kwargs):
        seen.append(world.simulate_enemies)
        checked = cli.verify_trimmed_replay(world, body)
        return SimpleNamespace(result=SimpleNamespace(
            best=AutoCandidate((*body, InputFrame()), checked, 'same')),
            completed_runs=5, interrupted=False)

    monkeypatch.setattr(us, 'optimise_user_splices', search)
    monkeypatch.setattr(cli, 'optimise_autonomous_campaign', campaign)
    monkeypatch.setattr(sys, 'argv', argv)
    cli.main()
    assert seen == [True, True]
    log = capsys.readouterr().out
    assert 'inter-round-auto' in log and 'final-auto' in log
    assert log.count('simulate-enemies=true; 5 stagnant rounds;') == 2


@pytest.mark.parametrize("final_pass", [False, True])
def test_global_auto_reports_same_physical_gap_as_end_splice(
        monkeypatch, tmp_path, capsys, final_pass):
    from dataclasses import replace
    from tests.test_population_exit_distance import completed_variants
    from nv14_auto import evaluate_replay_with_sentinel, pre_finish_exit_edge_distance
    from nv14_endpoint import EndpointEvaluator

    level, far, close, goal = completed_variants()
    endpoint = EndpointEvaluator(level, replace(goal, secondary_objective="min-exit-distance"))
    gaps = [endpoint.evaluate(frames + (InputFrame(),)).secondary_value
            for frames in (far, close)]
    evaluations = [evaluate_replay_with_sentinel(level, frames) for frames in (far, close)]
    assert gaps == pytest.approx([pre_finish_exit_edge_distance(level, e) for e in evaluations])
    assert evaluations[0].pre_finish_exit_distance - gaps[0] == pytest.approx(22)

    def campaign(_level, frames, config, **kwargs):
        assert tuple(frames) == far
        candidate = AutoCandidate((*close, InputFrame()), evaluations[1], "real improvement")
        kwargs["best_callback"](candidate)
        return SimpleNamespace(result=SimpleNamespace(best=candidate),
                               completed_runs=1, interrupted=False)

    monkeypatch.setattr(cli, "optimise_autonomous_campaign", campaign)
    monkeypatch.setattr(cli, "_write_result", lambda *_a: None)
    winner = cli._run_inter_round_multisplicer_auto(
        level, (far,), args=_args(), source=SimpleNamespace(),
        output_path=tmp_path / "best.ltm", replay_output_path=None,
        level_identifier="test", color=False, round_number=1, final_pass=final_pass)
    assert winner == close
    assert (f"29 frames; exit distance {gaps[0]:.12g} -> {gaps[1]:.12g} px; saved"
            in capsys.readouterr().out)
