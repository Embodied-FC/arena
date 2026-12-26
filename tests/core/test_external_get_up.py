"""Verify the local referee's timeout policy for externally controlled robots."""

from dataclasses import replace

import pytest

from efc_arena.core.contracts.rules import MatchPhase
from efc_arena.server.automatic_calls import AutomaticCalls, PlayerEvidence


@pytest.fixture
def observe():
    detector = AutomaticCalls()
    player = PlayerEvidence(
        robot_id="blue_1", reset_count=0, position=(0., 0., .2), upright_cos=.1, height_fraction=.25,
        painted_clearance_m=0., carpet_clearance_m=0., inside_painted=True, inside_carpet=True,
        on_ground=True, robot_contact=False, recovery_known=False, get_up=False, external_recovery=True,
    )

    def update(now, *, progress=False, requested=False):
        calls = detector.update(
            now=now, phase=MatchPhase.PLAY, generation=1, clock_s=now, penalties=set(),
            players=(replace(player, get_up=progress, recovery_known=progress),),
            ball=None, free_kick_radius_m=1., local_recovery=True,
            requests={"blue_1": 0} if requested else None,
        )
        return [call.evidence["trigger"] for call in calls]

    return update


def test_legacy_stack_has_twenty_seconds_without_attempt_evidence(observe):
    for i in range(100):
        assert observe(i / 5) == []
    assert observe(20.) == ["unverified_down"]


def test_get_up_after_nineteen_seconds_has_time_to_finish_but_progress_must_stay_fresh(observe):
    for i in range(104):
        assert observe(i / 5, progress=i >= 96) == []
    for i in range(104, 116):
        assert observe(i / 5) == []
    assert observe(23.1) == ["get_up_progress_expired"]


def test_brief_retry_cooldown_at_deadline_does_not_trigger_removal(observe):
    for i in range(119):
        # Last heartbeat at 19.6, then a full 2 second retry cooldown.
        assert observe(i / 5, progress=(97 <= i <= 98 or i >= 109)) == []
    assert observe(23.8, progress=True) == []


def test_continuing_reports_do_not_extend_same_fall_forever(observe):
    for i in range(140):
        assert observe(i / 5, progress=True) == []
    assert observe(28., progress=True) == ["get_up_progress_limit"]


def test_team_may_apply_without_waiting_for_referee_deadline(observe):
    assert observe(0., progress=True) == []
    assert observe(.2, requested=True) == ["player_request"]
