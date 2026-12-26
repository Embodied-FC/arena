"""Official GC goal eligibility from ordered physics evidence."""

import pytest

from efc_arena.server.restart_law import RestartLaw


def setup(kind, team=1, *, y=0.0):
    rule = RestartLaw()
    rule.reset(
        kind, team, origin=(0.0, y, 0.11), circle_radius=2.0,
        ball_radius=0.11, field_half_length=11.0, field_half_width=7.0,
    )
    return rule


def sample(rule, x, y=0.0, *, count=3, **contacts):
    return rule.observe(contacts, (x, y, 0.11), on_field_count=count)


def take(rule, *, y=0.0, enters_y=0.0, count=3, **contacts):
    contacts = contacts or {"blue_1": 1}
    assert sample(rule, 0.0, y, count=count, **contacts) is None
    assert sample(rule, 0.25, enters_y, count=count) == next(iter(contacts))


def test_kickoff_ball_free_does_not_allow_direct_goal():
    rule = setup("kickoff")
    take(rule)
    rule.finish_set_play(timed_out=False)
    sample(rule, 3.0, blue_1=1)
    assert not rule.goal(1).allowed
    assert (rule.goal(1).restart, rule.goal(1).restart_team) == ("goal_kick", 2)
    assert (rule.goal(2).restart, rule.goal(2).restart_team) == ("corner_kick", 2)
    sample(rule, 4.0, red_2=2)
    assert rule.goal(1).allowed


@pytest.mark.parametrize("count", (1, 2))
def test_small_kickoff_requires_the_taker_to_reach_outside_the_circle(count):
    rule = setup("kickoff")
    take(rule, count=count)
    sample(rule, 3.0, blue_2=1)
    # Some of the ball still overlaps the circle.
    sample(rule, 2.08, blue_1=1)
    assert not rule.goal(1).allowed
    sample(rule, 2.12, blue_1=1)
    assert rule.goal(1).allowed


def test_known_wrong_designated_player_requires_review_even_after_two_touches():
    rule = setup("kickoff")
    rule.set_kickoff_designation("blue_2")
    sample(rule, 0.0, blue_1=1)
    sample(rule, 0.25, blue_2=1)
    assert not rule.goal(1).allowed
    assert "designated kicker" in rule.goal(1).reason


@pytest.mark.parametrize("kind", ("indirect_free_kick", "throw_in", "kick_in"))
def test_indirect_goal_directions_convert_to_the_correct_restart(kind):
    y = 7.0 if kind in ("throw_in", "kick_in") else 0.0
    rule = setup(kind, y=y)
    take(rule, y=y, enters_y=y * 0.9)
    rule.finish_set_play(timed_out=False)
    opposition_goal = rule.goal(1)
    own_goal = rule.goal(2)
    assert (opposition_goal.allowed, opposition_goal.restart, opposition_goal.restart_team) == (
        False, "goal_kick", 2,
    )
    assert (own_goal.allowed, own_goal.restart, own_goal.restart_team) == (False, "corner_kick", 2)
    sample(rule, 2.0, blue_2=1)
    assert rule.goal(1).allowed


@pytest.mark.parametrize("kind", ("direct_free_kick", "goal_kick", "corner_kick"))
def test_direct_restart_can_score_only_against_the_other_team(kind):
    rule = setup(kind, team=2)
    take(rule, red_1=2)
    assert rule.goal(2).allowed
    own_goal = rule.goal(1)
    assert (own_goal.allowed, own_goal.restart, own_goal.restart_team) == (False, "corner_kick", 1)
    sample(rule, 2.0, blue_2=1)
    assert rule.goal(1).allowed


def test_failed_free_kick_exception_only_if_defender_is_first_after_expiry():
    rule = setup("indirect_free_kick")
    rule.finish_set_play(timed_out=True)
    take(rule, red_1=2)
    assert rule.goal(2).allowed
    assert not rule.goal(1).allowed

    rule = setup("indirect_free_kick")
    rule.finish_set_play(timed_out=True)
    take(rule)
    assert rule.goal(1).restart == "goal_kick"

    rule = setup("indirect_free_kick")
    sample(rule, 0.0, red_1=2)
    rule.finish_set_play(timed_out=True)
    sample(rule, 0.25)
    assert not rule.goal(2).allowed
    assert rule.goal(2).restart is None


def test_no_goal_on_missing_evidence_or_simultaneous_restart_contact():
    rule = setup("indirect_free_kick")
    sample(rule, 0.25, blue_1=1)
    assert not rule.goal(1).allowed
    assert rule.goal(1).restart is None

    rule = setup("kickoff")
    sample(rule, 0.0, red_1=2, blue_1=1)
    sample(rule, 0.25, blue_2=1)
    assert not rule.goal(1).allowed

    rule = setup("indirect_free_kick")
    rule.finish_set_play(timed_out=False)
    sample(rule, 0.0, red_1=2)
    sample(rule, 0.25)
    assert not rule.goal(2).allowed


def test_kick_in_must_enter_then_a_separate_touch_can_require_review():
    rule = setup("throw_in", y=7.0)
    assert sample(rule, 0.0, 7.0, blue_1=1) is None
    assert sample(rule, 0.25, 7.0, blue_1=1) is None
    assert not rule.goal(1).allowed
    assert sample(rule, 0.35, 6.8, blue_1=1) == "blue_1"
    sample(rule, 0.50, 6.7, blue_1=1)
    assert rule.goal(1).restart == "goal_kick"
    sample(rule, 0.60, 6.6)
    sample(rule, 0.75, 6.5, blue_1=1)
    sample(rule, 0.90, 6.4, blue_2=1)
    assert "second touch" in rule.goal(1).reason
    assert rule.goal(1).restart is None


def test_kick_in_second_touch_exception_on_small_lineups():
    rule = setup("throw_in", y=7.0)
    take(rule, y=7.0, enters_y=6.8, count=2)
    sample(rule, 1.0, 4.0, blue_1=1, count=2)
    assert rule.goal(1).restart == "goal_kick"
    sample(rule, 2.0, 3.0, blue_2=1, count=2)
    assert rule.goal(1).allowed


def test_contacts_beyond_the_goal_line_cannot_validate_the_goal():
    rule = setup("indirect_free_kick")
    take(rule)
    sample(rule, 11.20, red_1=2)
    sample(rule, 10.98, blue_2=1)
    assert rule.goal(1).restart == "goal_kick"
    rule.reset("penalty_kick", 2)
    assert rule.goal(2).allowed
