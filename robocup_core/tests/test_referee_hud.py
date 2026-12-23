"""The referee HUD uses accepted calls and exposes no simulator truth."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from websockets.sync.client import connect

from robocup_core.arena import AutoReferee, MatchEngine, SeatSpec
from robocup_core.contracts import AdminCommand, AdminVerb
from workbench._player_payloads import match_status_payload


def make_engine():
    engine = MatchEngine((SeatSpec("blue_1", 1, "blue_1"), SeatSpec("red_1", 2, "red_1")))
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
        payload = match_status_payload(engine.public_state("red_1"))
        assert payload["set_play"] == "none"
        assert payload["referee_notices"][-1] == {
            "seq": index, "generation": payload["generation"],
            "kind": "throw_in", "team": 1, "seat": None, "detail": "touch_line",
        }


def test_penalty_notices_follow_accepted_status_changes_and_clear_on_new_episode():
    engine = make_engine()
    penalize = AdminCommand(AdminVerb.REFEREE, {"action": "penalize", "seat": "blue_1", "code": "manual"})
    release = AdminCommand(AdminVerb.REFEREE, {"action": "unpenalize", "seat": "blue_1"})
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


def test_quick_game_shares_the_true_out_call_over_player_ws_and_match_http(t2_asset):
    pytest.importorskip("mujoco")
    pytest.importorskip("torch")
    from robocup_core.tests.test_pilot_ws import recv_frame, send_frame
    from robocup_core.tests.test_quick_game import get, play, post, serve

    with serve(t2_asset, quick_game=True) as (app, url), ThreadPoolExecutor() as pool:
        with connect(app.console.ws_url, origin=url.rstrip("/"), open_timeout=3) as ws:
            send_frame(ws, type="claim", seat="blue_1", pilot_id="human:web:hud", kind="human")
            token = recv_frame(ws, "hello")["token"]
            assert post(url, "api/player-ready", {}, token=token)[0] == 200
            status, started = play(app, pool, url, token, app.engine.generation)
            assert status == 200 and started["state"]["phase"] == "play"

            app.scene.place_ball((0.0, app.field_width / 2 + 0.2, 0.11))
            call = app.tick().referee_call
            assert call is not None and call.restart == "throw_in"
            app.tick()  # player observation samples on the next physics frame
            player_match = recv_frame(ws, "observation", matches=lambda frame:
                bool(frame["data"]["match"]["referee_notices"]))["data"]["match"]
            referee_match = get(url + "api/match/state")
            assert player_match["referee_notices"] == referee_match["referee_notices"]
            notice, = player_match["referee_notices"]
            assert notice["detail"] == "touch_line"
            assert notice["kind"] == "throw_in" and notice["team"] is None
            assert notice["generation"] == player_match["generation"] == referee_match["generation"]
