"""Skipping the expensive pre-search merge must not disable the final merge."""
from __future__ import annotations

import sys

import pytest

import nv14_user_splice as us
from nv14_cli import main, parse_arguments
from nv14_engine import InputFrame
from nv14_endpoint import EndpointEvaluator, EndpointGoal
from nv14_random_splice import RandomSpliceConfig
from nv14_user_splice import UserSpliceStage, optimise_user_splices
from tests.test_random_splice import _baseline
from tests.test_user_splice_alternative_routes import _make_routes


def _stages():
    return [UserSpliceStage(name, EndpointGoal(10, 'min-x'), 0, 10)
            for name in ('first', 'last')]


def test_parser_accepts_shorter_startup_merge_option_and_default():
    args = parse_arguments(['auto', 'x.ltm', '--splice-merge-bests',
                            '--skip-startup-merge'])
    assert args.auto_splice_merge_bests
    assert args.auto_splice_skip_startup_merge
    assert parse_arguments(['auto', 'x.ltm']).auto_splice_skip_startup_merge is False
    assert parse_arguments(['auto', 'x.ltm', '--splice-skip-startup-merge']).auto_splice_skip_startup_merge


def test_config_can_skip_startup_merge(tmp_path):
    config = tmp_path / 'routes.toml'
    config.write_text('[multi-splicer]\nfiles=["first"]\nskip-startup-merge=true\n')
    args = parse_arguments(['auto', 'x.ltm', '--splice-config', str(config)])
    assert args.auto_splice_skip_startup_merge


def test_skip_startup_merge_keeps_final_pass_and_saved_seeds(monkeypatch):
    level, source, _ = _baseline()
    improved = (InputFrame(left=True),) + source[1:]
    stages = _stages()
    assert EndpointEvaluator(level, stages[0].goal).evaluate(improved).objective_key < (
        EndpointEvaluator(level, stages[0].goal).evaluate(source).objective_key)
    searched, saved, messages = [], [], []

    def search(_level, _source, stage, _config, _rng, **_kwargs):
        searched.append(stage.name)
        return (((improved, 10),) if stage.name == 'first' else ()), 1, 1

    monkeypatch.setattr(us, '_search_stage', search)
    result = optimise_user_splices(
        level, source, stages, RandomSpliceConfig(rounds=1, iterations=4, stage_lookback=1),
        saved_stage_candidates={'last': [source]},
        merge_stage_bests=True, skip_startup_merge=True,
        completion_policy='checkpoint', stop_at='first',
        progress=messages.append,
        stage_best_callback=lambda name, frames: saved.append((name, frames)),
    )
    assert searched == ['first']
    assert any(name == 'last' for name, _ in saved)
    assert result.attempts > 0
    assert any('[auto:user-splice:merge:startup] skipped' in msg for msg in messages)
    assert not any('[auto:user-splice:merge:startup] done:' in msg for msg in messages)
    assert any('[auto:user-splice:merge:final] done:' in msg and 'verified join' in msg
               for msg in messages)


def test_skip_startup_merge_rejects_standalone_merge():
    level, source, _ = _baseline()
    with pytest.raises(ValueError, match='merge-only'):
        optimise_user_splices(level, source, _stages(),
                              RandomSpliceConfig(rounds=1, iterations=4),
                              merge_stage_bests=True, merge_only=True,
                              skip_startup_merge=True)


def test_alternate_route_skips_only_startup_merge(tmp_path, monkeypatch, capsys):
    _level, _source, _output, argv = _make_routes(tmp_path)
    calls = []

    def fake_search(_level, frames, stages, _config, **kwargs):
        calls.append((tuple(stage.name for stage in stages), kwargs))
        return us.UserSpliceResult(tuple(frames), 0, 0, 0)

    monkeypatch.setattr(us, 'optimise_user_splices', fake_search)
    monkeypatch.setattr(sys, 'argv', [*argv, '--auto-runs', '1',
                                    '--splice-merge-bests', '--skip-startup-merge'])
    main()
    standalone_merges = [kwargs for _, kwargs in calls if kwargs.get('merge_only')]
    assert len(standalone_merges) == 1  # final, not startup
    assert len(calls) > 1  # the route was still searched
    output = capsys.readouterr().out
    assert '[auto:user-splice:merge:startup] skipped' in output
    assert '[auto:user-splice:route] final: merge across both branch archives' in output


def test_cli_rejects_skip_with_merge_only(tmp_path, monkeypatch):
    _level, _source, _output, argv = _make_routes(tmp_path)
    monkeypatch.setattr(sys, 'argv', [*argv, '--merge', '--skip-startup-merge'])
    with pytest.raises(SystemExit, match='cannot be combined'):
        main()
