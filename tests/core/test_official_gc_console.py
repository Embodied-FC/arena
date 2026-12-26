"""Exercise the official referee's real HTTP entry point with a test bridge."""

import json
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest

from efc_arena.server.console import MatchConsole
from efc_arena.server.match_view import MatchView
from efc_arena.integrations.official_gc import OfficialGCRejected, OfficialGCUnavailable


class Controller:
    def __init__(self):
        self.calls = []

    def status(self):
        return {"phase": "initial"}

    def action(self, command, **params):
        self.calls.append((command, params))
        if command == "invalid_transition":
            raise OfficialGCRejected("Action is not legal in this state")
        if command == "offline":
            raise OfficialGCUnavailable("Controller not running")
        return {"phase": "ready"}


@contextmanager
def running_console(*, official=False, **kwargs):
    match = MatchView()
    console = MatchConsole(match_view=match, **kwargs)
    bridge = Controller()
    if official:
        console.attach_official_gc(bridge)
    console.start()
    try:
        yield console, match, bridge
    finally:
        console.stop()


def request(console, path, *, post=None, **headers):
    authority = urlsplit(console.url)
    with closing(HTTPConnection(authority.hostname, authority.port, timeout=3)) as client:
        if post is not None:
            headers.setdefault("Content-Type", "application/json")
        client.request("POST" if post is not None else "GET", path, body=post, headers=headers)
        with client.getresponse() as response:
            data = response.read()
            if response.getheader("Content-Type") == "application/json":
                data = json.loads(data)
            return response.status, dict(response.getheaders()), data


def test_official_gc_ui_and_status_use_local_referee_authority():
    with running_console(official=True) as (console, match, _):
        origin = console.url.rstrip("/")
        token = {"Authorization": f"Bearer {match.token}"}
        assert console.official_gc_url == f"{origin}/gc/#{match.token}"
        status, headers, _ = request(console, "/gc")
        assert (status, headers["Location"]) == (302, "/gc/")
        for asset in ("/gc/", "/gc/gc.css", "/gc/gc.js"):
            assert request(console, asset)[0] == 200
        assert request(console, "/gc/", Host="untrusted.example")[0] == 403
        assert request(console, "/api/gc/state")[::2] == (403, {"error": "not_referee"})
        assert request(console, "/api/gc/state", Origin="https://untrusted.example", **token)[0] == 403
        status, headers, body = request(console, "/api/gc/state", **token)
        assert (status, headers["Cache-Control"], body) == (200, "no-store", {"phase": "initial"})


def test_official_gc_actions_validate_source_and_preserve_error_statuses():
    with running_console(official=True) as (console, match, bridge):
        origin = console.url.rstrip("/")
        token = {"Authorization": f"Bearer {match.token}"}
        headers = {"Origin": origin, **token}
        action = b'{"action":"ready","team":7}'
        assert request(console, "/api/gc/action", post=action, Origin=origin)[0] == 403
        assert request(console, "/api/gc/action", post=action, **token)[0] == 403
        assert request(console, "/api/gc/action", post=action, Origin="https://untrusted.example", **token)[0] == 403
        assert request(console, "/api/gc/action", post=action, Host="untrusted.example", **headers)[0] == 403
        for malformed in (b"[]", b'{"action":42}', b'{"action":"ready","command":"other"}'):
            assert request(console, "/api/gc/action", post=malformed, **headers)[0] == 400
        assert bridge.calls == []
        assert request(console, "/api/gc/action", post=action, **headers)[::2] == (200, {"phase": "ready"})
        assert bridge.calls == [("ready", {"team": 7})]

        assert request(console, "/api/gc/action", post=b'{"action":"invalid_transition"}', **headers)[::2] == (
            409, {"error": "gc_rejected", "message": "Action is not legal in this state"},
        )
        assert request(console, "/api/gc/action", post=b'{"action":"offline"}', **headers)[::2] == (
            503, {"error": "gc_unavailable"},
        )
        assert request(console, "/api/referee/action", post=b'{"action":"start"}', **headers)[::2] == (
            403, {"error": "referee_read_only"},
        )


def test_official_gc_routes_are_absent_from_the_regular_console():
    with running_console() as (console, match, bridge):
        token = {"Authorization": f"Bearer {match.token}"}
        assert request(console, "/gc/")[0] == 404
        assert request(console, "/api/gc/state", **token)[0] == 404
        assert request(console, "/api/gc/action", post=b'{"action":"ready"}', **token)[0] == 404
        assert request(console, "/api/match/state")[0] == 403
        assert request(console, "/api/match/state", **token)[0] == 200
        assert bridge.calls == []
        with pytest.raises(RuntimeError, match="before startup"):
            console.attach_official_gc(bridge)


def test_hardware_spectator_cannot_use_the_official_referee_console():
    with running_console(official=True) as (console, match, bridge):
        origin = console.url.rstrip("/")
        watch_token = console.watch_access_url.split("#", 1)[1]
        headers = {"Origin": origin, "Authorization": f"Bearer {watch_token}"}
        action = b'{"action":"ready"}'
        assert request(console, "/api/gc/state", **headers)[0] == 403
        assert request(console, "/api/gc/action", post=action, **headers)[0] == 403
        assert bridge.calls == []
        headers["Authorization"] = f"Bearer {match.token}"
        assert request(console, "/api/gc/action", post=action, **headers)[0] == 200
        assert bridge.calls == [("ready", {})]


@pytest.mark.parametrize("kwargs", (
    {"host": "0.0.0.0"},
    {"debug_clock": True},
))
def test_official_gc_cannot_attach_to_other_console_modes(kwargs):
    console = MatchConsole(match_view=MatchView(), **kwargs)
    with pytest.raises(RuntimeError, match="local match"):
        console.attach_official_gc(Controller())
