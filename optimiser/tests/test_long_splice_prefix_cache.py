"""Long-splice candidate scoring reuses complete native states safely."""
from dataclasses import replace

import pytest

from nv14_engine import InputFrame
from nv14_endpoint import EndpointEvaluator, EndpointGoal, RequiredJump
from nv14_native import require_native
from tests.test_required_jump_region import ORIGIN, floor_level, replay


def _simple_level():
    return floor_level()


def test_long_fixed_goal_uses_deepest_unchanged_source_checkpoint():
    level = _simple_level()
    source = (InputFrame(),) * 200
    goal = EndpointGoal(189, "max-x")
    scorer = EndpointEvaluator(level, goal, source, prefix_frame=70)
    assert scorer.prefix_frame == 70
    assert len(scorer._source_checkpoints) >= 4

    # A late edit shares most of the mutable range, but not the final section.
    late = source[:176] + (InputFrame(right=True),) * 6 + source[182:]
    key = require_native().population_input_key(late)[0]
    chosen = scorer._prefix_for_packed(key)
    assert 70 < chosen.frame <= 176
    assert scorer.evaluate(late) == EndpointEvaluator(level, goal).evaluate(late)

    # An early edit cannot accidentally start from a state reached by the
    # unmodified route; distinct jump-trigger metadata counts as an edit.
    early = source[:70] + (InputFrame(jump=True, jump_trigger=True),) + source[71:]
    early_key = require_native().population_input_key(early)[0]
    assert scorer._prefix_for_packed(early_key).frame == 70
    assert scorer.evaluate(early) == EndpointEvaluator(level, goal).evaluate(early)
    with pytest.raises(ValueError, match="immutable"):
        scorer.evaluate((InputFrame(left=True),) + source[1:])


def test_cached_region_visit_before_mutable_range_is_not_lost():
    level = _simple_level()
    source = (InputFrame(),) * 110
    # Every source input stays at x=100, and the player settles on the floor;
    # identify an actual recorded visit in the immutable prefix.
    at = EndpointEvaluator(level, EndpointGoal(25)).evaluate(source)
    region = (at.x - 1, at.x + 1, at.y - 1, at.y + 1)
    goal = EndpointGoal(100, "max-x", require_region=region,
                        require_region_frames=(24, 35))
    scorer = EndpointEvaluator(level, goal, source, prefix_frame=65)
    assert scorer.prefix_frame == 65
    assert scorer._prefix_region_visit is not None
    candidate = source[:65] + (InputFrame(right=True),) * 15 + source[80:]
    assert scorer.evaluate(candidate) == EndpointEvaluator(level, goal).evaluate(candidate)

    # A visit window after the splice start must still be checked on each
    # candidate; it cannot be satisfied by its source input prefix.
    later = replace(goal, require_region_frames=(75, 90))
    later_scorer = EndpointEvaluator(level, later, source, prefix_frame=65)
    assert later_scorer.prefix_frame == 65
    assert later_scorer._prefix_region_visit is None
    assert later_scorer.evaluate(candidate) == EndpointEvaluator(level, later).evaluate(candidate)


def test_multiple_required_jumps_can_reuse_safe_prefix():
    level, source = floor_level(), replay()
    # Both constraints are in/after the editable interval, so 20 immutable
    # frames can be cached, but the first jump at tick 5 must not be skipped.
    jump_at_60 = RequiredJump(ORIGIN, (60, 60))
    goal = EndpointGoal(79, required_jumps=(jump_at_60,))
    scorer = EndpointEvaluator(level, goal, source, prefix_frame=20)
    assert scorer.prefix_frame == 20
    assert scorer._prefix.frame == 20
    assert scorer.evaluate(source) == EndpointEvaluator(level, goal).evaluate(source)
    no_jump = list(source)
    no_jump[60] = InputFrame()
    assert scorer.evaluate(no_jump) == EndpointEvaluator(level, goal).evaluate(no_jump)

    earlier = replace(goal, required_jumps=(RequiredJump(ORIGIN, (5, 5)), jump_at_60))
    guarded = EndpointEvaluator(level, earlier, source, prefix_frame=20)
    assert guarded.prefix_frame == 5
    assert guarded.evaluate(source) == EndpointEvaluator(level, earlier).evaluate(source)


def test_required_jump_and_required_region_in_frozen_prefix_both_survive_cache():
    level, source = floor_level(), replay()
    visit = EndpointEvaluator(level, EndpointGoal(20)).evaluate(source)
    region = (visit.x - 0.1, visit.x + 0.1, visit.y - 0.1, visit.y + 0.1)
    goal = EndpointGoal(79, "max-x", require_region=region,
                        require_region_frames=(15, 25),
                        require_jump_region=ORIGIN, require_jump_frames=(5, 5))
    cached = EndpointEvaluator(level, goal, source, prefix_frame=30)
    assert cached.prefix_frame == 30
    assert cached._prefix_jump is not None
    assert cached._prefix_region_visit is not None
    assert cached.evaluate(source) == EndpointEvaluator(level, goal).evaluate(source)
    # A later mutation cannot change the already observed physical events.
    edited = list(source)
    edited[60] = InputFrame()
    assert cached.evaluate(edited) == EndpointEvaluator(level, goal).evaluate(edited)
