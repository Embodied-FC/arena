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
