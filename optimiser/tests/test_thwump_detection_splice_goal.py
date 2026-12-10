"""Thwump activation is a fresh event goal, not collision or return motion."""
from __future__ import annotations

from dataclasses import replace

import pytest

from nv14_engine import InputFrame, parse_level_string
from nv14_endpoint import EndpointEvaluator, EndpointGoal, verify_endpoint
from nv14_objectives import resolve_interaction_target, resolve_detection_target

EMPTY = "0" * (31 * 23)


def world(objects, *, simulate_enemies=True):
    return parse_level_string(f"{EMPTY}|5^100,100!{objects}",
                              simulate_enemies=simulate_enemies)


def detection_goal(source, selector="thwump:0", target_frame=69, **kwargs):
    return EndpointGoal(target_frame, "earliest-detection",
                        interaction_target=resolve_detection_target(source, selector),
                        **kwargs)


def test_first_detection_matches_python_transition_not_thwump_return():
    source = world("8^150,100,1")
    frames = (InputFrame(right=True),) * 70
    target = detection_goal(source)
    evaluator = EndpointEvaluator(source, target)
    result = evaluator.evaluate(frames)
    assert result == evaluator.evaluate_reference(frames)
    assert result.feasible and result.frame == 17
    assert result.interaction_events[0].label == "thwump:0"
    assert verify_endpoint(source, frames, target, result, python_resimulate=True) == result
    # The release/return phase is not a new detection event.
    python = source.initial_state()
    observed = []
    was_attacking = False
    for n, frame in enumerate(frames):
        python.step(frame, source.tiles)
        thwump = next(obj for obj in python.objects if obj.load_index == 1)
        attacking = thwump.mode == 1 and thwump.movedir == 1
        if attacking and not was_attacking:
            observed.append(n)
        was_attacking = attacking
    assert observed == [17]


def test_strict_deadline_arrival_start_and_cached_prefix():
    source = world("8^150,100,1")
    frames = (InputFrame(right=True),) * 70
    target = detection_goal(source, target_frame=17, arrival_start=17)
    assert EndpointEvaluator(source, target, frames, prefix_frame=12).evaluate(frames).frame == 17
    assert not EndpointEvaluator(source, replace(target, target_frame=16,
                                                 arrival_start=0)).evaluate(frames).feasible
    assert not EndpointEvaluator(source, replace(target, target_frame=69,
                                                 arrival_start=18)).evaluate(frames).feasible


def test_any_and_type_index_not_confused_with_load_index():
    source = world("0^500,500!8^200,100,1!8^150,100,1")
    frames = (InputFrame(right=True),) * 70
    target = detection_goal(source, "thwump:any")
    result = EndpointEvaluator(source, target).evaluate(frames)
    assert result.feasible and result.frame == 17
    assert [a.label for a in result.interaction_events] == ["thwump:1"]
    assert verify_endpoint(source, frames, target, result, python_resimulate=True) == result
    specific = detection_goal(source, "thwump:0")
    assert EndpointEvaluator(source, specific).evaluate(frames).frame > result.frame
    assert resolve_interaction_target(source, "thwomp:1").alternatives[0].load_index == 3


def test_thwump_detection_works_even_with_enemies_disabled():
    source = world("8^150,100,1", simulate_enemies=False)
    frames = (InputFrame(right=True),) * 70
    target = detection_goal(source)
    result = EndpointEvaluator(source, target).evaluate(frames)
    assert result.feasible and result.frame == 17
    verify_endpoint(source, frames, target, result, python_resimulate=True)


def test_bad_selectors_fail_early():
    source = world("8^150,100,1!8^200,100,1")
    for value in ("thwump", "thwump:9", "thwump:0.switch", "thwump:-1"):
        with pytest.raises(ValueError):
            resolve_interaction_target(source, value)
    assert len(resolve_interaction_target(source, "thwump:any").alternatives) == 2


def test_named_splice_toml_loads_thwump_detection_goal(tmp_path):
    from nv14_cli import parse_arguments, _load_named_splice_stages

    source = world("8^150,100,1")
    frames = (InputFrame(right=True),) * 70
    (tmp_path / "17.txt").write_text(
        '[local]\nsearch="population"\nobjective="earliest-detection"\n'
        'target-object="thwump:0"\ntarget-frame=69\nrange="0:69"\n')
    args = parse_arguments(["auto", "unused.ltm", "--auto-splice-files", "17"])
    (stage,) = _load_named_splice_stages(source, frames, args, tmp_path, ("17",))
    assert stage.goal.interaction_target.alternatives[0].label == "thwump:0"
    assert EndpointEvaluator(source, stage.goal).evaluate(frames).frame == 17


def test_detection_objective_is_distinct_from_touch_interactions():
    source = world("8^150,100,1!11^200,100,120,100")
    thwump = resolve_detection_target(source, "thwump:0")
    switch = resolve_interaction_target(source, "switch:0")
    with pytest.raises(ValueError, match="earliest-detection"):
        EndpointGoal(69, "earliest-interaction", interaction_target=thwump)
    with pytest.raises(ValueError, match="thwump detection target"):
        EndpointGoal(69, "earliest-detection", interaction_target=switch)
    with pytest.raises(ValueError, match="thwump target"):
        resolve_detection_target(source, "switch:0")
    with pytest.raises(ValueError, match="earliest-detection requires"):
        EndpointGoal(69, "earliest-detection")
    assert EndpointGoal(69, "earliest-interaction", interaction_target=switch).is_earliest


def test_detection_cli_objective_and_auto_endpoint_dispatch():
    from nv14_cli import LocalConfig, _auto_goal_from_options, parse_arguments

    source = world("8^150,100,1")
    args = parse_arguments(["local", "input.ltm", "--search", "population",
                            "--objective", "earliest-detection",
                            "--target-object", "thwump:0", "--target-frame", "69"])
    assert LocalConfig.from_namespace(args).objective == "earliest-detection"
    with pytest.raises(SystemExit, match="requires --target-object"):
        parse_arguments([
            "local", "input.ltm", "--search", "population", "--objective", "earliest-detection"])

    auto = parse_arguments(["auto", "input.ltm", "--objective", "earliest-detection",
                            "--target-object", "thwump:0", "--target-frame", "69"])
    goal, _, _ = _auto_goal_from_options(source, (InputFrame(right=True),) * 70, auto)
    assert goal.objective == "earliest-detection"
    assert goal.interaction_target.alternatives[0].label == "thwump:0"
    assert EndpointEvaluator(source, goal).evaluate((InputFrame(right=True),) * 70).frame == 17


def test_old_thwump_earliest_interaction_toml_rejected(tmp_path):
    from nv14_cli import parse_arguments, _load_named_splice_stages

    source = world("8^150,100,1")
    frames = (InputFrame(right=True),) * 70
    (tmp_path / "17.txt").write_text(
        '[local]\nsearch="population"\nobjective="earliest-interaction"\n'
        'target-object="thwump:0"\ntarget-frame=69\nrange="0:69"\n')
    args = parse_arguments(["auto", "unused.ltm", "--auto-splice-files", "17"])
    with pytest.raises(ValueError, match="earliest-detection"):
        _load_named_splice_stages(source, frames, args, tmp_path, ("17",))
