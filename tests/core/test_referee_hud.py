"""The referee HUD reports accepted calls and penalties."""

from efc_arena.core.arena import AutoReferee, MatchEngine, RobotSpec
from efc_arena.core.contracts import AdminCommand, AdminVerb
from efc_arena.integrations.observation_payloads import referee_notices_payload


def make_engine():
    engine = MatchEngine((RobotSpec("blue_1", 1, 1), RobotSpec("red_1", 2, 1)))
    assert engine.kickoff()
    assert engine.set_phase("play")
    return engine


def test_boundary_call_is_public_after_set_play_clears():
    engine = make_engine()
    referee = AutoReferee(team_of=engine.team_index)
    for index in (1, 2):
        referee.reset()
        call = referee.update((0.0, 99.0, 0.11), 1.0, last_touch=("blue_1", 0.9))
        assert call is not None
        for command in call.commands():
            assert engine.apply_admin(command)
        assert engine.set_phase("play")
        state = engine.public_state("red_1")
        assert state.set_play == "none"
        assert referee_notices_payload(state.referee_notices)[-1] == {
            "seq": index, "generation": state.generation,
            "kind": "throw_in", "team": 1, "robot_id": None, "detail": "touch_line",
        }


def test_penalty_notices_follow_accepted_status_changes_and_clear_on_new_episode():
    engine = make_engine()
    penalize = AdminCommand(AdminVerb.REFEREE, {"action": "penalize", "robot_id": "blue_1", "code": "manual"})
    release = AdminCommand(AdminVerb.REFEREE, {"action": "unpenalize", "robot_id": "blue_1"})
    assert engine.apply_admin(penalize)
    assert engine.apply_admin(penalize)  # sync packets must not announce twice
    mine = engine.public_state("blue_1")
    theirs = engine.public_state("red_1")
    assert mine.penalty == "manual" and not mine.can_act
    assert theirs.penalty is None and theirs.can_act
    assert mine.referee_notices == theirs.referee_notices
    assert [n.kind for n in mine.referee_notices] == ["penalize"]

    assert engine.apply_admin(release)
    assert engine.apply_admin(release)
    restored = engine.public_state("blue_1")
    assert restored.can_act and restored.penalty is None
    assert [n.kind for n in restored.referee_notices] == ["penalize", "unpenalize"]
    assert restored.referee_notices[-1].seq == 2

    assert engine.apply_admin(AdminCommand(AdminVerb.RESET_EPISODE))
    assert engine.public_state("blue_1").referee_notices == ()
