"""Shortcuts must expand to the existing verified CLI; never bypass it."""
import shlex

import pytest
import tas


def test_modes_and_templates_generate_existing_cli_options():
    env = {}
    auto = tas.build_command('auto', '53-4', env=env)
    assert '--auto-runs' in auto and auto[auto.index('--auto-runs') + 1] == '10'
    assert '../n_levels/53-4.ltm' in auto
    assert 'wip/53-4.ltm' in auto and 'wip/53-4.txt' in auto
    local = tas.build_command('local', '55-1', 'end', env=env)
    assert local[2:4] == ['local', '../n_levels/55-1.ltm']
    assert '../splices/55-1/end.txt' in local
    assert local[local.index('--stagnation-rounds') + 1] == '50'
    assert '--stagnation-rounds' in tas.build_command(
        'local', '55-1', 'end', env={'TAS_STAGNATION_LOCAL': '50'})
    goal = tas.build_command('goal', '53-4', '591', env=env)
    assert '--goal-config' in goal and '../splices/53-4/591.txt' in goal
    random = tas.build_command('random', '55-1', env=env)
    assert '--auto-stagnation-runs' in random and '--simulate-enemies' in random
    multi = tas.build_command('multi', '97-2', env=env)
    assert '--splice-config' in multi
    assert '../splices/97-2/multi-splicer.toml' in multi
    merge = tas.build_command('merge', '88-4', env=env)
    assert '--splice-merge-only' in merge and '--auto-runs' not in merge
    repair = tas.build_command('repair', '88-4', env=env)
    assert '--splice-merge-repair-only' in repair and '--auto-runs' not in repair


def test_env_and_extra_flags_override_defaults():
    env = {'TAS_WORKERS': '3', 'TAS_CONFIG': '/tmp/custom.toml',
           'TAS_OUTPUT_TEMPLATE': 'out/{level}_{splice}.ltm',
           'TAS_INPUT_TEMPLATE': 'manual/{level}.ltm'}
    command = tas.build_command('goal', '88-4', '522', env=env,
                                extra=['--workers', '7', '--auto-runs', '2'])
    assert command[-4:] == ['--workers', '7', '--auto-runs', '2']
    assert 'out/88-4_522.ltm' in command
    assert 'manual/88-4.ltm' in command
    assert '/tmp/custom.toml' in command
    with pytest.raises(ValueError, match='same file'):
        tas.build_command('auto', '88-4', env={'TAS_INPUT_TEMPLATE':'wip/{level}.ltm'})


def test_dry_run_and_loop_do_not_invoke_backend(monkeypatch, capsys):
    def forbidden(*_a, **_kw):
        pytest.fail('dry-run launched a subprocess')
    monkeypatch.setattr(tas.subprocess, 'run', forbidden)
    assert tas.main(['multi', '97-2', '--dry-run'], env={}) == 0
    assert tas.main(['loop', '97-2', '88-4', '--dry-run'], env={}) == 0
    assert tas.main(['merge', '--dry-run'], env={'LEVEL': '88-4'}) == 0
    text = capsys.readouterr().out
    assert text.count('multi-splicer.toml') == 4
    assert 'splice-merge-only' in text


def test_jaffar_presets_are_mode_specific():
    auto = tas.build_command('auto', '53-4', jaffar=True, env={})
    local = tas.build_command('local', '55-1', 'end', jaffar=True, env={})
    assert '--auto-repair-beam-width' in auto
    assert '--local-beam-width' not in auto
    assert '--local-beam-width' in local
    assert '--auto-repair-beam-width' not in local


def test_shortcuts_read_shared_auto_and_local_limits(tmp_path, monkeypatch):
    root = tmp_path / "optimiser"
    root.mkdir()
    shared = root / "examples" / "config.toml"
    shared.parent.mkdir()
    shared.write_text('[auto]\nruns = 7\n[local]\nstagnation-rounds = 33\n')
    goal = tmp_path / "splices" / "93-1" / "end.txt"
    goal.parent.mkdir(parents=True)
    goal.write_text('[local]\nsearch = "population"\n')
    monkeypatch.setattr(tas, 'ROOT', root)

    auto = tas.build_command('auto', '93-1', env={})
    assert auto[auto.index('--auto-runs') + 1] == '7'
    local = tas.build_command('local', '93-1', 'end', env={})
    assert local[local.index('--stagnation-rounds') + 1] == '33'

    # Goal and CLI limits must not be overwritten by the shared Local default.
    for setting in ('rounds = 1', 'stagnation-rounds = 9', 'stagnation_rounds = 8'):
        goal.write_text('[local]\nsearch = "population"\n' + setting + '\n')
        assert '--stagnation-rounds' not in tas.build_command('local', '93-1', 'end', env={})
    goal.write_text('[local]\nsearch = "population"\n')
    assert '--stagnation-rounds' not in tas.build_command(
        'local', '93-1', 'end', env={}, extra=('--rounds', '2'))[:-2]

    # Environment overrides still supersede shared TOML.
    auto = tas.build_command('auto', '93-1', env={'TAS_RUNS_AUTO': '11'})
    assert auto[auto.index('--auto-runs') + 1] == '11'
    local = tas.build_command('local', '93-1', 'end', env={'TAS_STAGNATION_LOCAL': '55'})
    assert local[local.index('--stagnation-rounds') + 1] == '55'
    goal.write_text('[local]\nsearch = "windows"\n')
    assert '--stagnation-rounds' not in tas.build_command('local', '93-1', 'end', env={})


def test_shortcut_shared_config_validates_selected_default(tmp_path, monkeypatch):
    monkeypatch.setattr(tas, 'ROOT', tmp_path)
    shared = tmp_path / 'examples' / 'config.toml'
    shared.parent.mkdir()
    shared.write_text('[auto]\nruns = 0\n[local]\nstagnation-rounds = 50\n')
    assert '--auto-runs' in tas.build_command('auto', '53-4', env={})
    shared.write_text('[auto]\nruns = -1\n')
    with pytest.raises(ValueError, match=r'\[auto\] runs'):
        tas.build_command('auto', '53-4', env={})
    # Explicit environment overrides don't require the shared setting.
    auto = tas.build_command('auto', '53-4', env={'TAS_RUNS_AUTO': '12'})
    assert auto[auto.index('--auto-runs') + 1] == '12'
    shared.write_text('[local]\nstagnation-rounds = 0\n')
    with pytest.raises(ValueError, match=r'\[local\] stagnation-rounds'):
        tas.build_command('local', '53-4', 'end', env={})


def test_local_shared_patience_reaches_backend_parser(tmp_path, monkeypatch):
    import nv14_cli
    root = tmp_path / 'optimiser'
    root.mkdir()
    shared = root / 'examples' / 'config.toml'
    shared.parent.mkdir()
    shared.write_text('[local]\nstagnation-rounds = 50\n')
    goal = tmp_path / 'splices' / '93-1' / 'end.txt'
    goal.parent.mkdir(parents=True)
    goal.write_text('[local]\nsearch = "population"\nobjective = "earliest-interaction"\n')
    monkeypatch.setattr(tas, 'ROOT', root)
    monkeypatch.chdir(root)
    cli = tas.build_command('local', '93-1', 'end', env={})
    parsed = nv14_cli.build_parser().parse_args(cli[2:])
    assert parsed.search == 'population'
    assert parsed.rounds == 0  # Removes the backend's implicit one-round cap.
    assert parsed.stagnation_rounds == 50


@pytest.mark.parametrize(('alias', 'canonical', 'splice', 'flags'), [
    ('m', 'multi', None, ('--auto-runs', '2')),
    ('h', 'hybrid', 'end', ('--cycles', '20')),
    ('a', 'auto', None, ('--workers', '3')),
    ('a', 'auto', 'end', ('--workers', '3')),
    ('c', 'check', None, ()),
    ('c', 'check', 'end', ()),
])
@pytest.mark.parametrize('level_first', [False, True])
@pytest.mark.parametrize('level_arg', ['78-4', '784'])
def test_short_modes_work_with_both_argument_orders(
        tmp_path, monkeypatch, capsys, alias, canonical, splice, flags, level_first, level_arg):
    root = tmp_path / 'optimiser'
    root.mkdir()
    goals = tmp_path / 'splices' / '78-4'
    goals.mkdir(parents=True)
    (goals / 'multi-splicer.toml').write_text('[multi-splicer]\nsplice-files=["end"]\n')
    (goals / 'end.txt').write_text('[local]\nobjective="max-x"\n')
    monkeypatch.setattr(tas, 'ROOT', root)
    argv = ([level_arg, alias] if level_first else [alias, level_arg])
    if splice:
        argv.append(splice)
    assert tas.main([*argv, '--', *flags, '--dry-run'], env={}) == 0
    expected = tas.build_command(canonical, '78-4', splice, env={}, extra=flags)
    assert capsys.readouterr().out.strip() == shlex.join(expected)


def test_short_modes_are_accepted_by_command_builder():
    for alias, full in (('m', 'multi'), ('a', 'auto')):
        assert tas.build_command(alias, '78-4', env={}) == tas.build_command(
            full, '78-4', env={})


@pytest.mark.parametrize(('mode', 'splice'), [
    ('auto', None), ('local', 'end'), ('goal', 'end'),
    ('both', 'end'), ('hybrid', 'end'), ('random', None),
    ('multi', None), ('merge', None), ('repair', None), ('check', None),
])
@pytest.mark.parametrize('level_arg', ['78-4', '784'])
def test_full_mode_names_also_support_level_first(
        tmp_path, monkeypatch, capsys, mode, splice, level_arg):
    root = tmp_path / 'optimiser'
    root.mkdir()
    goals = tmp_path / 'splices' / '78-4'
    goals.mkdir(parents=True)
    (goals / 'multi-splicer.toml').write_text('[multi-splicer]\nsplice-files=["end"]\n')
    (goals / 'end.txt').write_text('[local]\nobjective="max-x"\n')
    monkeypatch.setattr(tas, 'ROOT', root)
    args = [level_arg, mode, *([splice] if splice else []), '--dry-run']
    assert tas.main(args, env={}) == 0
    assert capsys.readouterr().out.strip() == shlex.join(
        tas.build_command(mode, '78-4', splice, env={}))


def test_mode_first_existing_modes_and_loop_are_unchanged(capsys):
    assert tas.main(['auto', '78-4', '--dry-run'], env={}) == 0
    assert '../n_levels/78-4.ltm' in capsys.readouterr().out
    assert tas.main(['loop', '78-4', '78-5', '--dry-run'], env={}) == 0
    text = capsys.readouterr().out
    assert '../n_levels/78-4.ltm' in text and '../n_levels/78-5.ltm' in text


@pytest.mark.parametrize('splice', ['765', 'end'])
@pytest.mark.parametrize('level_arg', ['55-4', '554'])
def test_level_and_splice_without_mode_defaults_to_hybrid(
        tmp_path, monkeypatch, capsys, splice, level_arg):
    root = tmp_path / 'optimiser'
    root.mkdir()
    goals = tmp_path / 'splices' / '55-4'
    goals.mkdir(parents=True)
    (goals / f'{splice}.txt').write_text('[local]\nobjective="max-x"\n')
    monkeypatch.setattr(tas, 'ROOT', root)
    argv = [level_arg, splice, '--cycles', '20', '--dry-run']
    assert tas.main(argv, env={}) == 0
    implicit = capsys.readouterr().out
    assert tas.main(['55-4', 'hybrid', splice, '--cycles', '20', '--dry-run'],
                    env={}) == 0
    assert implicit == capsys.readouterr().out
    assert '--goal-config' in implicit
    assert f'../splices/55-4/{splice}.txt' in implicit


@pytest.mark.parametrize('args', [
    ['55-4', 'm'], ['55-4', 'l'], ['55-4', 'h', '765'],
    ['55-4', 'multi'], ['h', '55-4', '765'],
])
def test_implicit_hybrid_does_not_override_explicit_modes(
        tmp_path, monkeypatch, capsys, args):
    root = tmp_path / 'optimiser'
    root.mkdir()
    goals = tmp_path / 'splices' / '55-4'
    goals.mkdir(parents=True)
    (goals / 'multi-splicer.toml').write_text(
        '[multi-splicer]\nsplice-files=["765"]\n')
    (goals / '765.txt').write_text('[local]\nobjective="max-x"\n')
    monkeypatch.setattr(tas, 'ROOT', root)
    assert tas.main([*args, '--dry-run'], env={}) == 0
    expanded = capsys.readouterr().out
    if args[1] in ('m', 'multi', 'l'):
        assert 'multi-splicer.toml' in expanded
        assert '--goal-config' not in expanded
    else:
        assert '--goal-config' in expanded


def test_implicit_hybrid_rejects_missing_splice_and_unknown_first_token():
    with pytest.raises(ValueError, match='unknown mode'):
        tas.main(['55-4', '--dry-run'], env={})
    with pytest.raises(ValueError, match='unknown mode'):
        tas.main(['not-a-level', '765', '--dry-run'], env={})


def test_compact_level_preserves_zeroes_loop_env_and_numeric_flags(capsys):
    assert tas.main(['loop', '004', '88-4', '972', '--', '--cycles', '884',
                     '--dry-run'], env={}) == 0
    commands = [shlex.split(line) for line in capsys.readouterr().out.splitlines()]
    assert [cmd[3] for cmd in commands] == [
        '../n_levels/00-4.ltm', '../n_levels/88-4.ltm', '../n_levels/97-2.ltm']
    assert all(cmd[-2:] == ['--cycles', '884'] for cmd in commands)
    for name in ('LEVEL', 'TAS_LEVEL'):
        assert tas.main(['merge', '--dry-run'], env={name: '884'}) == 0
        assert '../splices/88-4/multi-splicer.toml' in capsys.readouterr().out
    assert tas.build_command('local', '004', '884', env={}) == tas.build_command(
        'local', '00-4', '884', env={})


def test_compact_level_used_for_post_search_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import nv14_standalone_checkpoint as checkpoint

    root = tmp_path / 'optimiser'
    root.mkdir()
    goals = tmp_path / 'splices' / '88-4'
    goals.mkdir(parents=True)
    (goals / '765.txt').write_text('[local]\nobjective="max-x"\n')
    route = goals / 'multi-splicer.toml'
    route.write_text('[multi-splicer]\nsplice-files=["765"]\n')
    monkeypatch.setattr(tas, 'ROOT', root)
    launches, published, routes = [], [], []
    def run(command, **kwargs):
        launches.append(command)
        return SimpleNamespace(returncode=0)
    def propagate(config, route_file):
        routes.append(route_file.resolve())
        return False, True
    monkeypatch.setattr(tas.subprocess, 'run', run)
    monkeypatch.setattr(checkpoint, 'supports_named_publication', lambda _: True)
    monkeypatch.setattr(checkpoint, 'publish_named_checkpoint',
                        lambda **kwargs: published.append(kwargs) or True)
    monkeypatch.setattr(checkpoint, 'post_search_propagation_requested', propagate)
    assert tas.main(['884', 'a', '765'], env={}) == 0
    assert len(launches) == 2
    assert len(published) == 1
    assert published[0]['goal_path'].resolve() == goals / '765.txt'
    assert published[0]['output_path'] == root / 'wip/88-4.ltm'
    assert routes == [route]
    assert '../n_levels/88-4.ltm' in launches[1]
    assert 'wip/88-4.ltm' in launches[1]
