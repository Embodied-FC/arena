import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from examples.debug.efc_debug import Publisher


def eventually(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError('timeout')
        time.sleep(.01)


class PublisherTest(unittest.TestCase):
    def test_rebind_without_resending_old_samples(self):
        generation = 1
        posts = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get('Authorization') != 'Bearer test':
                    return self.send_error(403)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(dict(robot_id='blue_1', generation=generation, connection=4)).encode())

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if data['generation'] != generation:
                    return self.send_error(409)
                posts.append(data)
                self.do_GET()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = 'http://127.0.0.1:%d/api/debug/telemetry' % server.server_port
        with Publisher(url, 'test', 'blue_1') as publisher:
            eventually(lambda: publisher.ready)
            first = publisher.session
            self.assertFalse(publisher.publish({'team/test': float('nan')}))
            self.assertFalse(publisher.publish({'team/test': 'x' * 8192}))
            sample = {'team/test': {'type': 'scalar', 'value': 1}}
            self.assertTrue(publisher.publish(sample, sim_time=4.0))
            eventually(lambda: publisher.sent == 1)
            generation = 2
            publisher.publish(sample)
            eventually(lambda: publisher.errors and publisher.ready)
            self.assertGreater(publisher.session, first)
            self.assertFalse(publisher.publish(sample, session=first))
            sample['team/test']['value'] = 2
            self.assertTrue(publisher.publish(sample, session=publisher.session))
            eventually(lambda: publisher.sent == 2)
            self.assertEqual([(p['generation'], p['telemetry']['team/test']['value']) for p in posts],
                             [(1, 1), (2, 2)])
            self.assertEqual(posts[0]['sim_time'], 4.0)
        self.assertFalse(publisher.ready)
        self.assertIsNone(publisher.session)
