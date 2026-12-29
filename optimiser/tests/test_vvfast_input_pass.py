"""One input-only cycle at each named checkpoint; never use archive seeds."""
import sys

import pytest

from nv14_endpoint import AxisWindow, EndpointGoal, EndpointEvaluator
from nv14_engine import InputFrame
from nv14_random_splice import RandomSpliceConfig, optimise_random_splices
from nv14_user_splice import UserSpliceStage, optimise_user_splices
from tests.test_standalone_hybrid_live_session import _replays


@pytest.mark.parametrize("backend", ["local", "endpoint-auto", "both", "hybrid",
                                     "hybrid-restart", "hybrid-local-control"])
def test_vvfast_carries_only_verified_nonworse_replay(backend, monkeypatch):
    import nv14_user_splice as us
    level, (archived, improved, source) = _replays()
    goal = EndpointGoal(10, "min-x")
    stages = tuple(UserSpliceStage(name, goal, 0, 10,
                         config_overrides={"splice_speed": "slow", "splice_rounds": 6})
                   for name in ("one", "two", "three", "end"))
    searched, sessions, results, published, logs = [], [], [], [], []

    def search(_level, branch, stage, config, _rng, **kwargs):
        searched.append((stage.name, branch))
        assert config.splice_rounds == 1
        assert config.splice_stagnation_rounds == 0
        assert config.splice_auto_stagnation_rounds == 0
        assert config.splice_local_stagnation_rounds == 0
        if backend.startswith("hybrid"):
            assert config.hybrid_cycles == 1
            assert config.hybrid_local_rounds == 3
        # Return the original input at stage three. It is not worse than the
        # launch input, but it IS worse than the carried result from stage one.
        result = {"one": improved, "two": branch, "three": source}[stage.name]
        return ((result, 10),), 1, 1

    monkeypatch.setattr(us, "_search_stage", search)
    result = optimise_user_splices(
        level, source, stages,
        RandomSpliceConfig(rounds=7, splice_speed="vvfast",
                           splice_round_speeds=("slow",), splice_rounds=4,
                           hybrid_cycles=8, hybrid_local_rounds=3,
                           search_backend=backend),
        completion_policy="checkpoint",
        saved_stage_candidates={s.name: (archived,) for s in stages},
        saved_stage_frontiers={s.name: (archived,) for s in stages},
        start_from_stage_bests=True, use_current_run=False,
        merge_stage_bests=True, merge_repair_at_end=True, merge_retime_gains=True,
        between_rounds=lambda *_: pytest.fail("unexpected Global Auto"),
        stage_best_callback=lambda *args: published.append(args),
        stage_result_callback=lambda *args: results.append(args),
        session_best_callback=lambda *args: sessions.append(args),
        progress=logs.append)
    assert searched == [("one", source), ("two", improved), ("three", improved)]
    assert sessions == [("one", improved), ("two", improved)]
    assert results == [*sessions, ("three", None)]
    assert not published  # stronger absolute checkpoints cannot regress
    assert result.attempts == 3
    assert any("[auto:vvfast:stop]" in line and "three" in line for line in logs)
    assert not any("[auto:user-splice:merge" in line for line in logs)


def test_vvfast_keeps_original_suffix_and_equal_input(monkeypatch):
    import nv14_user_splice as us
    level, (_, improved, source) = _replays()
    goal = EndpointGoal(10, "min-x")
    # The backend may mutate after the actual goal; these edits must not be
    # carried into the next splice.
    changed_tail = improved[:11] + (InputFrame(left=True),) * (len(source) - 11)
    assert changed_tail != improved
    stages = tuple(UserSpliceStage(name, goal, 0, 10) for name in ("one", "end"))
    searched = []
    def search(_level, branch, stage, *_args, **_kwargs):
        searched.append(branch)
        return (((changed_tail if stage.name == "one" else branch), 10),), 1, 1
    monkeypatch.setattr(us, "_search_stage", search)
    sessions = []
    optimise_user_splices(level, source, stages, RandomSpliceConfig(
        splice_speed="vvfast", rounds=0), completion_policy="checkpoint",
        session_best_callback=lambda *args: sessions.append(args))
    assert searched == [source, improved]
    assert sessions == [("one", improved), ("end", improved)]


def test_vvfast_cli_disables_automatic_passes_and_writes_session(tmp_path, monkeypatch, capsys):
    import nv14_cli as cli
    import nv14_user_splice as us
    from tests.test_single_stage_managed_propagation import _native_level_fixture
    source, goals, route = _native_level_fixture(tmp_path)
    searched = []
    def search(_level, branch, stage, config, *_args, **_kwargs):
        searched.append(stage.name)
        assert config.splice_speed == "vvfast"
        assert config.hybrid_cycles == 1
        return ((branch, stage.goal.target_frame),), 1, 1
    monkeypatch.setattr(us, "_search_stage", search)
    monkeypatch.setattr(cli, "_run_inter_round_multisplicer_auto",
                        lambda *_a, **_k: pytest.fail("unexpected Global Auto"))
    monkeypatch.setattr(sys, "argv", [
        "optimize_replay.py", "auto", str(source), "--splice-config", str(route),
        "--auto-splice-directory", str(goals), "--auto-splice-search", "hybrid",
        "--splice-speed", "vvfast", "--auto-runs", "7",
        "--start-at-splice", "159", "--output", str(tmp_path / "best.txt"),
        "--workers", "1"])
    cli.main()
    assert searched == ["159", "236", "end"]
    assert not (tmp_path / "best_98.vvfast.session.txt").exists()
    for name in searched:
        assert (tmp_path / f"best_{name}.vvfast.session.txt").is_file()
    logs = capsys.readouterr().out
    assert "[auto:vvfast:session-checkpoint]" in logs
    assert "[auto:user-splice:merge" not in logs


def test_vvfast_toml_survives_explicit_cycle_budget(tmp_path):
    from nv14_cli import parse_arguments
    config = tmp_path / "route.toml"
    config.write_text('[multi-splicer]\nsplice-files=["end"]\nsearch="hybrid"\nspeed="vvfast"\n')
    args = parse_arguments(["auto", "source.ltm", "--splice-config", str(config),
                            "--hybrid-cycles", "5"])
    assert args.auto_splice_speed == "vvfast"


def test_vvfast_requires_named_splices():
    level, (_, _, source) = _replays()
    with pytest.raises(ValueError, match="requires named splices"):
        optimise_random_splices(level, source, RandomSpliceConfig(splice_speed="vvfast"))


@pytest.mark.parametrize("backend", ["local", "endpoint-auto", "hybrid"])
def test_vvfast_real_backend_continues_on_optimal_input(backend):
    level, (_, _, source) = _replays()
    # With a one-frame edit window the rightward input is already optimal.
    goal = EndpointGoal(0, "max-x")
    stages = tuple(UserSpliceStage(name, goal, 0, 0) for name in ("one", "end"))
    sessions = []
    result = optimise_user_splices(level, source, stages, RandomSpliceConfig(
        splice_speed="vvfast", search_backend=backend, rounds=10,
        iterations=8, workers=1, beam=4, hybrid_local_rounds=1),
        completion_policy="checkpoint",
        session_best_callback=lambda *args: sessions.append(args))
    assert [name for name, _ in sessions] == ["one", "end"]
    assert result.attempts == (4 if backend == "hybrid" else 2)


@pytest.mark.parametrize("empty", [False, True])
def test_vvfast_stops_on_infeasible_return_even_with_feasible_archive(monkeypatch, empty):
    import nv14_user_splice as us
    level, (_, worse, source) = _replays()
    spatial = EndpointEvaluator(level, EndpointGoal(10, "max-x"))
    lo = (spatial.evaluate(worse).x + spatial.evaluate(source).x) / 2
    goal = EndpointGoal(10, "max-x", x_window=AxisWindow(lo, lo + 100))
    check = EndpointEvaluator(level, goal)
    assert check.evaluate(source).feasible
    assert not check.evaluate(worse).feasible
    stages = tuple(UserSpliceStage(name, goal, 0, 10) for name in ("one", "end"))
    searched, results = [], []
    def search(_level, _branch, stage, *_args, **_kwargs):
        searched.append(stage.name)
        return (() if empty else ((worse, 10),)), 0, 1
    monkeypatch.setattr(us, "_search_stage", search)
    optimise_user_splices(level, source, stages, RandomSpliceConfig(
        splice_speed="vvfast"), completion_policy="checkpoint",
        saved_stage_candidates={"one": (source,)},
        stage_result_callback=lambda *args: results.append(args))
    assert searched == ["one"]
    assert results == [("one", None)]


def test_vvfast_can_repair_an_initially_infeasible_carried_input(monkeypatch):
    import nv14_user_splice as us
    level, (_, source, repaired) = _replays()
    spatial = EndpointEvaluator(level, EndpointGoal(10, "max-x"))
    lo = (spatial.evaluate(source).x + spatial.evaluate(repaired).x) / 2
    goal = EndpointGoal(10, "max-x", x_window=AxisWindow(lo, lo + 100))
    stages = tuple(UserSpliceStage(name, goal, 0, 10) for name in ("one", "end"))
    assert not EndpointEvaluator(level, goal).evaluate(source).feasible
    calls = []
    def search(_level, branch, stage, *_args, **_kwargs):
        calls.append(branch)
        return ((repaired, 10),), 1, 1
    monkeypatch.setattr(us, "_search_stage", search)
    optimise_user_splices(level, source, stages, RandomSpliceConfig(
        splice_speed="vvfast"), completion_policy="checkpoint")
    assert calls == [source, repaired]
