"""Rebased patch 170: whole-run Auto between rounds and after final merge."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import nv14_cli as cli
from nv14_auto import AutoCandidate, AUTO_OBJECTIVE_SPEEDRUN
from nv14_engine import InputFrame


def _args(*extra):
    return cli.build_parser().parse_args(["auto", "replay.ltm", "--auto-random-splice", "--auto-splice-mode", "user", "--auto-splice-files", "end", *extra])


def _test_eval(frames, *, distance=1.0, complete=True):
    return SimpleNamespace(
        valid=complete, finish_tick=(len(frames) if complete else None),
        pre_finish_exit_distance=distance,
        final_gold_mask=0, gold_bonus_ticks=0,
    )


def test_inter_round_auto_skip_modes_and_opt_out():
    assert cli._inter_round_multisplicer_auto_enabled(_args())
    assert cli._inter_round_multisplicer_auto_enabled(_args("--start-at-splice", "478"))
    for options in (("--no-inter-round-auto",), ("--stop-at-splice", "478"),
                    ("--single-splice", "478"), ("--merge",),
                    ("--repair",), ("-l",)):
        assert not cli._inter_round_multisplicer_auto_enabled(_args(*options))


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
        observed.append((kwargs['runs'], kwargs['stagnation_runs']))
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
    assert observed == [(0, 3), (0, 3)]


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
