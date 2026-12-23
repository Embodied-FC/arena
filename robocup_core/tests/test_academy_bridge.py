from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from workbench.academy_bridge import AcademyBridge


@pytest.fixture
def academy(tmp_path, monkeypatch):
    bridge = AcademyBridge(tmp_path / "arena")
    monkeypatch.setattr(bridge, "_dependency_message", lambda: None)
    started = Event()
    release = Event()
    calls = []

    def execute(request, command, cwd):
        calls.append((request, command, cwd))
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(bridge, "_execute", execute)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *args):
            pass

        def do_GET(self):
            if not bridge.handle(self):
                self.send_error(404)

        do_POST = do_GET

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"

    def request(path, *, method="POST", headers=None, body="{}"):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            if headers is None:
                headers = {"Content-Type": "application/json", "Origin": origin}
            connection.request(method, path, headers=headers, body=None if method == "GET" else body)
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()

    try:
        yield origin, bridge, request, calls, started
    finally:
        release.set()
        bridge.close()
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_only_exact_local_origin_can_start_training(academy):
    origin, bridge, request, calls, started = academy
    valid_type = {"Content-Type": "application/json"}
    train = "/api/academy/train"
    assert request("/api/academy", method="GET", headers={}) == 200
    assert request(train, headers=valid_type) == 403
    assert request(train, headers={**valid_type, "Origin": "null"}) == 403
    assert request(train, headers={**valid_type, "Origin": "http://localhost.example"}) == 403
    assert request(train, headers={**valid_type, "Origin": origin, "Host": "rebind.example"}) == 403
    assert request(train, headers={**valid_type, "Origin": origin, "Sec-Fetch-Site": "cross-site"}) == 403
    assert request("/api/academy", method="GET", headers={"Host": "rebind.example"}) == 403
    assert request(train, headers={"Content-Type": "text/plain", "Origin": origin}) == 422
    assert request(train, body='{"task":"/tmp/a.py"}') == 422
    assert request(train + "?task=/tmp/a.py") == 404
    assert not calls
    assert request(train) == 202
    assert started.wait(3)
    assert request(train.replace("train", "open-studio")) == 409
    assert request(train) == 409
    assert len(calls) == 1
    _, command, cwd = calls[0]
    assert command == (str(bridge.python), "-I", "-m", "efc_lab.academy", "train",
                       "--arena-root", str(bridge.arena_root))
    assert cwd == bridge.starter


def test_actions_require_workflow_predecessors(academy):
    _, _, request, calls, _ = academy
    for action in ("evaluate", "adopt", "tryout"):
        assert request("/api/academy/" + action) == 409
    assert not calls


def test_history_preserves_previous_evaluations_during_new_training(tmp_path):
    import json

    base = tmp_path / 'Walk-Starter' / 'runs' / 'academy'
    for n in range(10):
        run_id = f'academy-20261221T16262{n}661348Z-0afa7efc'
        folder = base / run_id
        folder.mkdir(parents=True)
        result = {'id': run_id, 'train': {}, 'evaluation': None, 'adoption': None, 'tryout': None}
        if n < 9:
            result['evaluation'] = {'lab': {'success_rate': n / 10, 'fall_rate': 0}}
        (folder / 'status.json').write_text(json.dumps(result))
    bridge = AcademyBridge(tmp_path / 'arena')
    state = bridge.status()
    assert state['run']['id'] == run_id
    assert [r['success'] for r in state['history']] == [n / 10 for n in range(8, 0, -1)]
    result['evaluation'] = {'lab': {'success_rate': 1, 'fall_rate': 0}}
    bridge._remember(result)
    result['tryout'] = {'forward_displacement_m': 0, 'trajectory': [[0, 1]]}
    bridge._remember(result)
    rows = bridge.status()['history']
    assert len(rows) == 8 and rows[0]['distance'] == 0 and rows[1]['success'] == 0.8
    assert 'trajectory' not in rows[0]
