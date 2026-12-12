"""Patch 75: causal Auto/Local schedule and matched restart-control tests.

These tests exercise coordination and feasibility; real-route speedups and
SWF fidelity must still be measured independently.
"""
from dataclasses import dataclass
import random

import pytest

from nv14_cli import parse_arguments
from nv14_random_splice import RandomSpliceConfig
from nv14_splice_backend import SpliceSearchStage, _search_stage
from tas import build_command


@dataclass(frozen=True)
class Evaluation:
    value: int

    @property
    def feasible(self):
        return True

    @property
    def objective_key(self):
        return (self.value,)

    @property
    def progress_key(self):
        return (self.value,)


class Evaluator:
    def __init__(self, level, goal):
        pass

    def evaluate(self, frames):
        return Evaluation(frames[0])


def stage():
    return SpliceSearchStage("end", object(), 0, 9)


def test_one_auto_then_n_local_rounds_per_cycle_and_no_incumbent_regression():
    seen = []
    winners = [(9,), (8,), (7,), (11,)]

    def search(_level, frames, _goal, *, config, iterations, rounds, seed, **kwargs):
        seen.append((config.search_backend, frames, iterations, rounds, seed))
        candidate = winners[len(seen) - 1]
        return ((candidate, 9),), 2

    messages = []
    result, used, calls = _search_stage(
        None, (10,), stage(),
        RandomSpliceConfig(search_backend="hybrid", iterations=25,
                           hybrid_cycles=2, hybrid_local_rounds=3),
        random.Random(4), evaluator_factory=Evaluator, local_search=search,
        progress=messages.append)
    assert [(b, f, it, r) for b, f, it, r, _ in seen] == [
        ("endpoint-auto", (10,), 25, 1), ("local", (9,), 25, 3),
        ("endpoint-auto", (8,), 25, 1), ("local", (7,), 25, 3),
    ]
    assert (used, calls) == (8, 4)
    assert [candidate for candidate, _ in result] == winners
    assert 'no eligible stage gain' in messages[-2]
    assert f'seed {seen[0][4]}' in messages[0]
    assert 'best eligible objective key (9,)' in messages[0]


def test_control_has_exact_same_round_budget_and_seed_draws():
    def run(mode):
        seen = []

        def search(_level, frames, _goal, *, config, seed, iterations, rounds, **kwargs):
            seen.append((config.search_backend, frames, seed, iterations, rounds))
            return (), 0

        results = _search_stage(
            None, (10,), stage(), RandomSpliceConfig(
                search_backend=mode, iterations=50, hybrid_cycles=4,
                hybrid_local_rounds=7), random.Random(29),
            local_search=search, evaluator_factory=Evaluator)
        return seen, results

    hybrid, hybrid_result = run("hybrid")
    control, control_result = run("hybrid-local-control")
    assert hybrid_result == control_result == ((), 0, 8)
    assert [x[2:] for x in hybrid] == [x[2:] for x in control]
    assert [x[0] for x in hybrid] == ["endpoint-auto", "local"] * 4
    assert [x[0] for x in control] == ["local", "local"] * 4
    assert [x[4] for x in control] == [1, 7] * 4


def test_earlier_stage_ineligible_candidate_never_becomes_seed():
    seen = []

    def search(_level, frames, _goal, *, config, **kwargs):
        seen.append(frames)
        return (((1,), 9),), 3  # looks better but invalid at an earlier goal

    results, used, calls = _search_stage(
        None, (10,), stage(), RandomSpliceConfig(
            search_backend="hybrid", hybrid_cycles=2, hybrid_local_rounds=2),
        random.Random(1), evaluator_factory=Evaluator, local_search=search,
        stage_rank=lambda f: None if f[0] == 1 else (f[0],))
    assert seen == [(10,)] * 4
    assert results == (((1,), 9),)
    assert (used, calls) == (12, 4)


def test_hybrid_stagnation_is_cycle_based_not_backend_based():
    seen = []

    def search(_level, frames, _goal, **kwargs):
        seen.append((frames, kwargs["config"].search_backend))
        return (), 1

    _, used, calls = _search_stage(
        None, (10,), stage(), RandomSpliceConfig(
            search_backend="hybrid", hybrid_cycles=15,
            hybrid_stagnation_cycles=2), random.Random(9),
        evaluator_factory=Evaluator, local_search=search)
    assert (used, calls) == (4, 4)
    assert len(seen) == 4


def test_hybrid_budget_validation_still_rejects_invalid_cycle_limits():
    for kwargs in (
        {"hybrid_local_rounds": 0},
        {"hybrid_cycles": False},
        {"hybrid_stagnation_cycles": -1},
        {"hybrid_stagnation_cycles": 10001},
    ):
        with pytest.raises(ValueError):
            RandomSpliceConfig(search_backend="hybrid", **kwargs)


@pytest.mark.parametrize('mode', ('hybrid', 'hybrid-restart', 'hybrid-local-control'))
def test_hybrid_ignores_unused_stagnation_rounds_and_round_speeds(mode):
    from nv14_splice_backend import splice_config_for_round

    config = RandomSpliceConfig(
        search_backend=mode, hybrid_cycles=2, hybrid_local_rounds=3,
        splice_rounds=7, splice_auto_stagnation_rounds=10,
        splice_local_stagnation_rounds=50, splice_stagnation_rounds=4,
        splice_round_speeds=('current', 'slow'))
    assert splice_config_for_round(config, 0) is config
    assert splice_config_for_round(config, 2) is config

    def run(legacy_settings):
        seen = []
        def search(_level, frames, _goal, *, config, iterations, rounds,
                   seed, **kwargs):
            seen.append((config.search_backend, frames, iterations, rounds, seed))
            return (), 1
        result = _search_stage(
            None, (10,), stage(), legacy_settings, random.Random(44),
            evaluator_factory=Evaluator, local_search=search)
        return seen, result

    baseline = RandomSpliceConfig(search_backend=mode, hybrid_cycles=2,
                                  hybrid_local_rounds=3)
    assert run(config) == run(baseline)
    assert [c[3] for c in run(config)[0]] == [1, 3, 1, 3]



@pytest.mark.parametrize('mode', ('hybrid', 'hybrid-restart', 'hybrid-local-control'))
@pytest.mark.parametrize('speed,patience', [('very-fast', 0), ('vfast', 0),
                                            ('fast', 1), ('normal', 3), ('slow', 10)])
def test_hybrid_speed_presets_apply_only_to_cycle_stagnation(mode, speed, patience):
    from nv14_splice_backend import splice_config_for_round

    original = RandomSpliceConfig(
        search_backend=mode, splice_speed=speed, hybrid_cycles=12,
        hybrid_stagnation_cycles=2, hybrid_local_rounds=4,
        splice_auto_stagnation_rounds=9,
        splice_round_speeds=('current', 'fast'))
    actual = splice_config_for_round(original, 0)
    assert actual.hybrid_stagnation_cycles == patience
    assert original.hybrid_stagnation_cycles == 2
    assert actual.hybrid_cycles == (1 if speed in ('very-fast', 'vfast') else original.hybrid_cycles)
    assert actual.hybrid_local_rounds == original.hybrid_local_rounds
    assert actual.splice_auto_stagnation_rounds == original.splice_auto_stagnation_rounds
    # `round-speeds` is deliberately ignored for all hybrid variants.
    assert splice_config_for_round(original, 10) == actual


@pytest.mark.parametrize('mode', ('hybrid', 'hybrid-restart', 'hybrid-local-control'))
@pytest.mark.parametrize('speed,cycles', [('very-fast', 1), ('vfast', 1),
                                          ('fast', 1), ('normal', 3), ('slow', 10)])
def test_hybrid_speed_stops_after_correct_number_of_stagnant_cycles(mode, speed, cycles):
    from nv14_splice_backend import splice_config_for_round

    seen = []
    def search(_level, _frames, _goal, **kwargs):
        seen.append((kwargs['config'].search_backend, kwargs['rounds']))
        return (), 1

    config = splice_config_for_round(RandomSpliceConfig(
        search_backend=mode, splice_speed=speed,
        hybrid_cycles=12, hybrid_local_rounds=2), 0)
    _, used, calls = _search_stage(None, (10,), stage(), config,
                                   random.Random(18), local_search=search,
                                   evaluator_factory=Evaluator)
    assert (used, calls) == (cycles * 2, cycles * 2)
    assert [rounds for _, rounds in seen] == [1, 2] * cycles
    expected_first = 'local' if mode == 'hybrid-local-control' else 'endpoint-auto'
    assert [backend for backend, _ in seen] == [expected_first, 'local'] * cycles


def test_hybrid_slow_preset_does_not_raise_max_cycles():
    from nv14_splice_backend import splice_config_for_round

    config = splice_config_for_round(RandomSpliceConfig(
        search_backend='hybrid', splice_speed='slow', hybrid_cycles=5), 0)
    assert config.hybrid_stagnation_cycles == 10
    calls = []
    def search(_level, _frames, _goal, **kwargs):
        calls.append(kwargs['rounds'])
        return (), 1

    _, used, phases = _search_stage(None, (10,), stage(), config,
                                    random.Random(7), evaluator_factory=Evaluator,
                                    local_search=search)
    assert (used, phases) == (10, 10)
    assert calls == [1, 5] * 5




def test_hybrid_shortcut_and_toml_configuration(tmp_path):
    command = build_command("hybrid", "88-4", "522", env={})
    assert command[2] == "hybrid"
    assert command[command.index("--goal-config") + 1] == "../splices/88-4/522.txt"
    parsed = parse_arguments(["hybrid", "level.ltm", "--goal-config", "some/522.txt",
                              "--splice-hybrid-local-rounds", "11",
                              "--splice-hybrid-cycles", "3"])
    assert parsed.auto_splice_search == "hybrid"
    assert parsed.auto_splice_hybrid_local_rounds == 11
    assert parsed.auto_splice_hybrid_cycles == 3
    assert parsed.auto_runs == 1
    speed_args = parse_arguments(["hybrid", "level.ltm", "--goal-config", "some/522.txt",
                                  "--splice-speed", "slow", "--splice-hybrid-cycles", "12"])
    from nv14_splice_backend import splice_config_for_round
    effective = splice_config_for_round(RandomSpliceConfig(
        search_backend=speed_args.auto_splice_search,
        splice_speed=speed_args.auto_splice_speed,
        hybrid_cycles=speed_args.auto_splice_hybrid_cycles), 0)
    assert effective.hybrid_stagnation_cycles == 10
    config = tmp_path / "splices.toml"
    config.write_text('[multi-splicer]\nfiles=["522", "end"]\nsearch="hybrid-local-control"\n'
                      'hybrid-local-rounds=4\nhybrid-cycles=2\n')
    parsed = parse_arguments(["auto", "source.ltm", "--splice-config", str(config)])
    assert parsed.auto_splice_search == "hybrid-local-control"
    assert (parsed.auto_splice_hybrid_local_rounds, parsed.auto_splice_hybrid_cycles) == (4, 2)


@pytest.mark.parametrize('flag', (
    '--splice-hybrid-cycles', '--auto-splice-hybrid-cycles',
    '--hybrid-cycles', '--cycles',
))
@pytest.mark.parametrize('mode', ('auto', 'hybrid'))
def test_hybrid_cycle_cli_aliases_set_the_same_budget(flag, mode):
    if mode == 'auto':
        prefix = ['auto', 'level.ltm', '--auto-splice-mode', 'user',
                  '--auto-splice-files', '522', '--auto-splice-search', 'hybrid']
    else:
        prefix = ['hybrid', 'level.ltm', '--goal-config', 'some/522.txt']
    args = parse_arguments([*prefix, flag, '20'])
    assert args.auto_splice_hybrid_cycles == 20


def test_hybrid_cycle_aliases_keep_validation_and_last_override():
    args = parse_arguments([
        'hybrid', 'level.ltm', '--goal-config', 'some/522.txt',
        '--splice-hybrid-cycles', '7', '--cycles', '20',
    ])
    assert args.auto_splice_hybrid_cycles == 20
    for flag in ('--hybrid-cycles', '--cycles'):
        with pytest.raises(SystemExit):
            parse_arguments([
                'hybrid', 'level.ltm', '--goal-config', 'some/522.txt',
                flag, '0',
            ])
        with pytest.raises(SystemExit):
            parse_arguments(['local', 'level.ltm', flag, '20'])


def test_hybrid_does_not_resume_a_incompatible_legacy_backend_phase():
    with pytest.raises(ValueError, match='does not support resuming'):
        _search_stage(None, (10,), stage(), RandomSpliceConfig(search_backend='hybrid'),
                      random.Random(3), resume_phase={'backend':'local'})


@pytest.mark.parametrize('mode', ('hybrid', 'hybrid-restart', 'hybrid-local-control'))
def test_real_native_hybrid_accepts_ignored_backend_phase_limits(mode):
    from nv14_endpoint import EndpointGoal
    from tests.test_random_splice import _baseline

    level, source, _ = _baseline()
    goal = EndpointGoal(10, 'min-x')
    result, used, calls = _search_stage(
        level, source, SpliceSearchStage('end', goal, 0, 10),
        RandomSpliceConfig(
            search_backend=mode, iterations=3, workers=1, beam=8,
            hybrid_cycles=1, hybrid_local_rounds=2, endpoint_repair_steps=0,
            splice_rounds=9, splice_stagnation_rounds=2,
            splice_auto_stagnation_rounds=10,
            splice_local_stagnation_rounds=50, splice_speed='slow',
            splice_round_speeds=('fast', 'normal')),
        random.Random(12))
    assert calls == 2 and used >= 0
    assert all(len(frames) == len(source) for frames, _ in result)


def test_real_native_hybrid_and_control_preserve_completed_source():
    """Small integration exercise; not an SWF or performance benchmark."""
    from nv14_auto import evaluate_replay_with_sentinel
    from nv14_endpoint import EndpointGoal, EndpointEvaluator
    from tests.test_random_splice import _baseline
    from nv14_user_splice import _search_stage as named_stage_search, UserSpliceStage

    level, source, _ = _baseline()
    goal = EndpointGoal(10, 'min-x')
    stage = UserSpliceStage('end', goal, 0, 10)
    evaluator = EndpointEvaluator(level, goal)
    for mode in ('hybrid', 'hybrid-local-control'):
        found, used, calls = named_stage_search(
            level, source, stage,
            RandomSpliceConfig(search_backend=mode, iterations=5,
                               hybrid_local_rounds=2, hybrid_cycles=2,
                               workers=1, beam=8, endpoint_repair_steps=0),
            random.Random(42))
        assert calls == 4 and used > 0
        assert all(len(candidate) == len(source) for candidate, _ in found)
        assert all(evaluator.evaluate(candidate) is not None for candidate, _ in found)
    finished = evaluate_replay_with_sentinel(level, source)
    assert finished.valid and finished.finish_tick == len(source)


@pytest.mark.parametrize('mode,first_backend', [
    ('hybrid', 'endpoint-auto'),
    ('hybrid-restart', 'endpoint-auto'),
    ('hybrid-local-control', 'local'),
])
@pytest.mark.parametrize('speed', ['very-fast', 'vfast'])
def test_very_fast_always_runs_exactly_one_complete_hybrid_cycle_on_gain(mode, first_backend, speed):
    from nv14_splice_backend import splice_config_for_round

    seen = []
    def search(_level, frames, _goal, *, config, rounds, **kwargs):
        seen.append((config.search_backend, rounds, frames))
        # Every phase improves, so old patience=1 would run to the hard cap.
        return ((((frames[0] - 1,), 9),), 1)

    original = RandomSpliceConfig(
        search_backend=mode, splice_speed=speed,
        hybrid_cycles=40, hybrid_local_rounds=3,
        hybrid_stagnation_cycles=12)
    effective = splice_config_for_round(original, 0)
    assert original.hybrid_cycles == 40
    assert effective.hybrid_cycles == 1
    assert effective.hybrid_stagnation_cycles == 0
    _, used, calls = _search_stage(
        None, (10,), stage(), effective, random.Random(5),
        evaluator_factory=Evaluator, local_search=search)
    assert (used, calls) == (2, 2)
    assert [(backend, rounds) for backend, rounds, _ in seen] == [
        (first_backend, 1), ('local', 3)]
    assert seen[0][2] == (10,)
    assert seen[1][2] == (9,)


def test_fast_resets_after_improvement_but_stops_after_first_stagnant_cycle():
    from nv14_splice_backend import splice_config_for_round

    seen = []
    def search(_level, frames, _goal, *, config, **kwargs):
        seen.append((config.search_backend, frames))
        # Two improvements in the first cycle, then no improvement in cycle 2.
        if len(seen) < 3:
            return ((((frames[0] - 1,), 9),), 1)
        return (), 1

    config = splice_config_for_round(RandomSpliceConfig(
        search_backend='hybrid', splice_speed='fast', hybrid_cycles=10,
        hybrid_local_rounds=3), 0)
    _, _, calls = _search_stage(None, (10,), stage(), config,
                                random.Random(5), evaluator_factory=Evaluator,
                                local_search=search)
    assert calls == 4
    assert [backend for backend, _ in seen] == ['endpoint-auto', 'local'] * 2


@pytest.mark.parametrize('mode', ('hybrid', 'hybrid-restart', 'hybrid-local-control'))
@pytest.mark.parametrize('flag', ('--cycles', '--hybrid-cycles',
                                  '--splice-hybrid-cycles', '--auto-splice-hybrid-cycles'))
def test_explicit_cycle_budget_ignores_inherited_stopping_rules(tmp_path, mode, flag):
    from nv14_splice_backend import splice_config_for_round

    settings = tmp_path / 'splices.toml'
    settings.write_text('[multi-splicer]\nfiles=["199"]\n'
                        f'search="{mode}"\n'
                        'hybrid-cycles=8\nhybrid-stagnation-cycles=5\nspeed="vfast"\n')
    args = parse_arguments(['auto', 'source.ltm', '--splice-config', str(settings),
                            flag, '50'])
    config = splice_config_for_round(RandomSpliceConfig(
        search_backend=args.auto_splice_search,
        hybrid_cycles=args.auto_splice_hybrid_cycles,
        hybrid_stagnation_cycles=args.auto_splice_hybrid_stagnation_cycles,
        splice_speed=args.auto_splice_speed, hybrid_local_rounds=3), 0)
    diagnostics = {}
    def search(*args, **kwargs):
        return (), 1
    _, used, calls = _search_stage(None, (10,), stage(), config, random.Random(7),
                                    local_search=search, evaluator_factory=Evaluator,
                                    diagnostics=diagnostics)
    assert (used, calls, diagnostics['cycles']) == (100, 100, 50)
    assert 'hybrid_stagnation_stop' not in diagnostics


@pytest.mark.parametrize('extra, expected_cycles, expected_stagnation', [
    ([], 8, 5),
    (['--cycles', '50'], 50, 0),
    (['--cycles', '50', '--splice-hybrid-stagnation-cycles', '5'], 50, 5),
    (['--cycles', '50', '--splice-speed', 'slow'], 50, 10),
    (['--cycles', '50', '--splice-speed', 'vfast'], 1, 0),
])
def test_single_hybrid_cycle_precedence(tmp_path, extra, expected_cycles, expected_stagnation):
    from nv14_splice_backend import splice_config_for_round

    settings = tmp_path / 'shared.toml'
    settings.write_text('[multi-splicer]\nhybrid-cycles=8\nhybrid-stagnation-cycles=5\n')
    args = parse_arguments(['hybrid', 'source.ltm', '--goal-config', 'some/199.txt',
                            '--config', str(settings), *extra])
    config = splice_config_for_round(RandomSpliceConfig(
        search_backend=args.auto_splice_search,
        hybrid_cycles=args.auto_splice_hybrid_cycles,
        hybrid_stagnation_cycles=args.auto_splice_hybrid_stagnation_cycles,
        splice_speed=args.auto_splice_speed), 0)
    assert (config.hybrid_cycles, config.hybrid_stagnation_cycles) == (
        expected_cycles, expected_stagnation)
    diagnostics = {}
    messages = []
    _, _, calls = _search_stage(None, (10,), stage(), config, random.Random(7),
        local_search=lambda *a, **kw: ((), 1), evaluator_factory=Evaluator,
        diagnostics=diagnostics, progress=messages.append)
    expected = min(expected_cycles, expected_stagnation or expected_cycles)
    assert calls == 2 * expected
    assert diagnostics['cycles'] == expected
    if expected < expected_cycles:
        assert diagnostics['hybrid_stagnation_stop'] == expected_stagnation
        assert 'cycle budget not exhausted' in messages[-1]
    else:
        assert 'hybrid_stagnation_stop' not in diagnostics
