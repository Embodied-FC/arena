"""Run the main-menu match only while someone is watching its pose stream."""

from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import contextmanager

from robocup_core.contracts import AdminCommand, AdminVerb, MatchPhase


class AttractUnavailable(RuntimeError):
    """The preview is closing or all stream slots are in use."""


class AttractMatch:
    max_viewers = 8
    duration_s = 60.0

    def __init__(self, asset):
        self._asset = asset
        self._changed = threading.Condition()
        self._viewers: set[object] = set()
        self._line: bytes | None = None
        self._worker: threading.Thread | None = None
        self._closed = False

    @contextmanager
    def subscribe(self):
        viewer = object()
        with self._changed:
            if self._closed or len(self._viewers) >= self.max_viewers:
                raise AttractUnavailable
            if self._worker is None:
                worker = threading.Thread(target=self._serve, name="arena-attract", daemon=True)
                worker.start()
                self._worker = worker
            self._viewers.add(viewer)
            self._changed.notify_all()
        try:
            yield self._frames(viewer)
        finally:
            with self._changed:
                self._viewers.discard(viewer)
                self._changed.notify_all()

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
            worker = self._worker
        if worker is not None:
            worker.join(timeout=3.0)

    def _frames(self, viewer):
        previous = None
        while True:
            with self._changed:
                self._changed.wait_for(
                    lambda: self._closed or viewer not in self._viewers or self._line is not previous,
                    timeout=0.5,
                )
                if self._closed or viewer not in self._viewers:
                    return
                # A blank line probes the connection during scene startup/stalls.
                line = self._line if self._line is not previous else None
                previous = self._line
            yield line or b"\n"

    def _serve(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._closed or self._viewers)
                if self._closed:
                    return
            try:
                self._run()
            except Exception:
                logging.exception("Arena main-menu match stopped after a simulation error")
                with self._changed:
                    self._line = None
                    self._viewers.clear()
                    self._changed.notify_all()

    def _run(self) -> None:
        from .app import QUICK_GAME_SEATS, Workbench, WorkbenchConfig

        # Use the same local 2v2 pitch and character rigs as Quick Game, but
        # let all four gateways claim their scripted Pilot on the first tick.
        app = Workbench(self._asset, WorkbenchConfig(
            pitch="stadium", seats=QUICK_GAME_SEATS, ai="all",
            room_match=True, referee_controls=False, duration_s=self.duration_s,
            ball_position=(0.0, 0.0, 0.11),
        ))
        try:
            # Don't start the inner Workbench console. Only this worker owns
            # the simulation; HTTP clients receive the latest immutable line.
            app.enable_player_3d("three")
            app._kickoff(issuer="attract")
            while True:
                with self._changed:
                    if self._closed or not self._viewers:
                        self._line = None
                        self._changed.notify_all()
                        return
                started = time.monotonic()
                if app.engine.phase is MatchPhase.FINISHED:
                    app.runner.apply_admin(AdminCommand(AdminVerb.RESET_EPISODE, issuer="attract"))
                    app._reset_field(fresh=True)
                    app.referee_calls.clear()
                    app.match_events.clear()
                    app._kickoff(issuer="attract")
                app.tick()
                line = json.dumps(
                    app.game.spectator, separators=(",", ":"), allow_nan=False,
                ).encode() + b"\n"
                with self._changed:
                    self._line = line
                    self._changed.notify_all()
                    self._changed.wait_for(
                        lambda: self._closed or not self._viewers,
                        timeout=max(0.0, app.dt_s - (time.monotonic() - started)),
                    )
        finally:
            app.stop()
