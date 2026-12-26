"""Optional EFC debug publisher. Copy this standalone module to a Python sidecar."""
from __future__ import annotations

import http.client
import json
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


class Publisher:
    """One robot_id, one latest-only mailbox. Never waits for network I/O in publish()."""

    @classmethod
    def from_file(cls, path, robot_id):
        """Host only: do not mount the multi-robot_id credentials into a robot."""
        config = json.loads(Path(path).read_text(encoding='utf-8'))
        if config['version'] != 1:
            raise ValueError('unsupported telemetry version')
        return cls(config['url'], config['robots'][robot_id]['token'], robot_id)

    def __init__(self, url, token, robot_id, *, hz=8):
        endpoint = urlsplit(url)
        if (endpoint.scheme != 'http' or endpoint.hostname not in ('localhost', '127.0.0.1', '::1')
                or endpoint.path != '/api/debug/telemetry' or endpoint.username is not None
                or endpoint.query or endpoint.fragment or not token or not 0 < hz <= 10):
            raise ValueError('expected local Arena endpoint, robot_id token and rate in (0,10]')
        self._endpoint = endpoint
        self._token = token
        self._robot_id = robot_id
        self._period = 1 / hz
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._latest = None
        self._binding = None
        self.sent = self.errors = self.dropped = 0
        self._thread = threading.Thread(target=self._run, name='efc-debug', daemon=True)
        self._thread.start()

    @property
    def ready(self):
        """Last handshake succeeded; idle disconnects are detected on the next write."""
        return self._binding is not None and not self._stop.is_set()

    @property
    def session(self):
        """Local handshake number; None until bound or after shutdown."""
        binding = self._binding
        return binding[0] if binding is not None and not self._stop.is_set() else None

    def publish(self, telemetry, *, sim_time=None, session=None):
        """Queue a complete snapshot, returning False when disconnected or invalid."""
        binding = self._binding
        if binding is None or self._stop.is_set() or (session is not None and session != binding[0]):
            self.dropped += 1
            return False
        try:
            packet = dict(binding[1], telemetry=telemetry)
            if sim_time is not None:
                packet['sim_time'] = sim_time
            body = json.dumps(packet, allow_nan=False, separators=(',', ':')).encode()
            if not isinstance(telemetry, dict) or len(telemetry) > 32 or len(body) > 8192:
                raise ValueError('snapshot too large')
        except (ValueError, TypeError, RecursionError):
            self.dropped += 1
            return False
        with self._lock:
            if self._latest is not None:
                self.dropped += 1
            self._latest = (binding, body, time.monotonic())
        self._wake.set()
        return True

    def _request(self, body=None):
        conn = http.client.HTTPConnection(self._endpoint.hostname, self._endpoint.port, timeout=0.5)
        try:
            conn.request('GET' if body is None else 'POST', self._endpoint.path, body,
                         {'Authorization': 'Bearer ' + self._token, 'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError('telemetry rejected')
            data = json.loads(response.read(8193))
            if not isinstance(data, dict) or data.get('robot_id') != self._robot_id:
                raise ValueError('robot_id mismatch')
            return {k: data[k] for k in ('generation', 'connection')}
        finally:
            conn.close()

    def _run(self):
        epoch = 0
        while not self._stop.is_set():
            try:
                if self._binding is None:
                    handshake = self._request()
                    epoch += 1
                    self._binding = (epoch, handshake)
                self._wake.wait()
                self._wake.clear()
                if self._stop.is_set():
                    return
                with self._lock:
                    item, self._latest = self._latest, None
                if item is None:
                    continue
                binding, body, queued = item
                if binding is not self._binding or time.monotonic() - queued > 0.5:
                    self.dropped += 1
                    continue
                self._request(body)
                self.sent += 1
                self._stop.wait(self._period)
            except (OSError, http.client.HTTPException, ValueError, KeyError):
                self._binding = None
                self.errors += 1
                self._stop.wait(0.5)

    def close(self):
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=1)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
