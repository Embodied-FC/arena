"""Only the private renderer can return pixels for a pending exposure."""

from contextlib import closing
from http.client import HTTPConnection
from threading import Thread
from time import monotonic

from efc_arena.server.rgbd import _CameraPage, _Exposure


def test_rgbd_upload_is_private_exact_length_and_single_use():
    with _CameraPage(None) as page:
        thread = Thread(target=page.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            batch = _Exposure(7, [2, 1], monotonic() + 10)
            path = page.expect(batch)
            pixels = bytes(range(21))
            headers = {"X-Arena-Camera": page.key, "Origin": page.origin}

            def request(route=path, body=pixels, **overrides):
                with closing(HTTPConnection(*page.server_address, timeout=2)) as client:
                    client.request("GET" if body is None else "POST", route, body, headers | overrides)
                    with client.getresponse() as response:
                        response.read()
                        return response.status

            assert request("/", None, **{"X-Arena-Camera": ""}) == 403
            assert request(**{"X-Arena-Camera": "wrong"}) == 403
            assert request(Origin="http://untrusted.invalid") == 403
            assert request(Host="untrusted.invalid") == 403
            assert request("/frames/8") == 400
            assert request(body=pixels[:-1]) == 400
            assert request(body=pixels + b"x") == 400
            assert batch.images is None
            assert request() == 204
            assert request(body=pixels[::-1]) == 400
            assert batch.images == [(pixels[:6], pixels[6:14]), (pixels[14:17], pixels[17:])]
        finally:
            page.shutdown()
            thread.join()


def test_pipe_operation_survives_a_poll_timeout():
    from threading import Event
    import pytest
    from efc_arena.server.rgbd import _Browser

    browser = _Browser.__new__(_Browser)
    browser.stop = Event()
    ready = Event()
    result = browser._start_pipe_operation(lambda: (ready.wait(), b"reply")[1])
    with pytest.raises(TimeoutError):
        browser._await_pipe_operation(result, monotonic() + .01)
    ready.set()
    assert browser._await_pipe_operation(result, monotonic() + 1) == b"reply"


def test_private_browser_pipe_round_trip(tmp_path):
    import pytest
    from threading import Event
    from efc_arena.server.rgbd import _Browser, find_rgbd_browser

    try:
        executable = find_rgbd_browser()
    except RuntimeError as exc:
        pytest.skip(str(exc))
    browser = _Browser(executable, str(tmp_path), None, Event())
    try:
        assert browser._command("Browser.getVersion", seconds=30)["product"]
    finally:
        browser.close()
        browser.close()
