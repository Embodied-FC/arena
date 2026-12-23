"""Local Arena rooms and the on-disk community library."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from robocup_core.contracts import PilotKind

from .pitch import CUSTOM_FIELD_LIMITS, field_for_mode

if TYPE_CHECKING:
    from .app import WorkbenchConfig

COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")
REPLAY_ID = re.compile(r"[0-9]{1,12}\Z")
ROOM_PITCHES = ("compact", "stadium", "beijing2026", "fifa", "custom")
MATCH_KEYS = {"players_per_team", "duration_s", "opening_team", "pitch", "field_length", "field_width"}


class HubError(ValueError):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def _name(value, code: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 48 or not value.isprintable():
        raise HubError(400, code)
    return value.strip()


def _room_match(settings: object, default_duration_s: float) -> tuple[WorkbenchConfig, dict]:
    from .app import ROOM_MAX_PLAYERS_PER_TEAM, WorkbenchConfig, room_match_seats

    if not isinstance(settings, dict) or settings.keys() - MATCH_KEYS:
        raise HubError(400, "invalid_match")
    players = settings.get("players_per_team", 2)
    opening_team = settings.get("opening_team", 1)
    duration_s = settings.get("duration_s", default_duration_s)
    pitch = settings.get("pitch", "stadium")
    if (
        type(players) is not int or not 1 <= players <= ROOM_MAX_PLAYERS_PER_TEAM
        or type(opening_team) is not int or opening_team not in (1, 2)
        or ("duration_s" in settings and (type(duration_s) is not int or not 60 <= duration_s <= 900))
        or pitch not in ROOM_PITCHES
    ):
        raise HubError(400, "invalid_match")

    length, width, goal_width = 12.0, 8.0, 2.0
    if pitch == "custom":
        dimensions = [settings.get(f"field_{axis}") for axis in CUSTOM_FIELD_LIMITS]
        if any(type(value) not in (int, float) or not lo <= value <= hi
               for value, (lo, hi) in zip(dimensions, CUSTOM_FIELD_LIMITS.values())):
            raise HubError(400, "invalid_match")
        length, width = dimensions
    elif "field_length" in settings or "field_width" in settings:
        raise HubError(400, "invalid_match")
    field = field_for_mode(pitch, length, width, goal_width)
    config = WorkbenchConfig(
        pitch=pitch, field_length=field.length, field_width=field.width, goal_width=field.goal_width,
        ball_position=(0.0, 0.0, 0.11), opening_team=opening_team,
        seats=room_match_seats(players, field, opening_team - 1),
        wait_for_pilot=True, duration_s=duration_s, referee_controls=False, room_match=True,
    )
    return config, {
        "players_per_team": players, "duration_s": duration_s, "opening_team": opening_team,
        "pitch": pitch, "field_length": field.length, "field_width": field.width,
    }


def _club(value) -> dict:
    invalid = "invalid_club"
    if not isinstance(value, dict) or set(value) != {"name", "crest", "primary", "secondary"}:
        raise HubError(400, invalid)
    if value["crest"] not in ("shield", "bolt", "star"):
        raise HubError(400, invalid)
    if any(not isinstance(value[key], str) or not COLOR.fullmatch(value[key])
           for key in ("primary", "secondary")):
        raise HubError(400, invalid)
    return {**value, "name": _name(value["name"], invalid)}


def _community_path() -> Path:
    if run_dir := os.environ.get("ROBOCUP_RUN_DIR"):
        # The macOS launcher keeps this directory across runs.
        directory = Path(run_dir)
    elif sys.platform == "darwin":
        directory = Path.home() / "Library" / "Application Support" / "EFC Arena"
    else:
        directory = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "efc-arena"
    return directory / "community.sqlite3"


class Community:
    """Only validated club fields and clips captured by this server are published."""

    max_items = 100
    max_item_bytes = 2 * 1024 * 1024

    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, data BLOB NOT NULL,
                created_at INTEGER NOT NULL
            )""")
        except Exception:
            db.close()
            raise
        return db

    @staticmethod
    def _item(row) -> dict:
        summary = dict(zip(("id", "kind", "name", "created_at"), row[:4]))
        if row[1] == "club":
            data = json.loads(row[4])
            summary.update({key: data[key] for key in ("crest", "primary", "secondary")})
        return summary

    def browse(self) -> list[dict]:
        with closing(self._connect()) as db:
            return [
                self._item(row) for row in db.execute(
                    """SELECT id, kind, name, created_at, CASE WHEN kind = 'club' THEN data END
                       FROM items ORDER BY rowid DESC LIMIT ?""",
                    (self.max_items,),
                )
            ]

    def get(self, item_id: str) -> dict:
        if not ID.fullmatch(item_id):
            raise HubError(404, "item_not_found")
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT id, kind, name, created_at, data FROM items WHERE id = ?", (item_id,),
            ).fetchone()
        if row is None:
            raise HubError(404, "item_not_found")
        return {**self._item(row), "data": json.loads(row[-1])}

    def publish(self, payload: dict, game) -> dict:
        kind = payload.get("kind")
        if kind == "club" and set(payload) == {"kind", "data"}:
            data = _club(payload["data"])
            name = data["name"]
        elif kind == "replay" and set(payload) == {"kind", "clip_id"}:
            clip_id = payload["clip_id"]
            if not isinstance(clip_id, str) or not REPLAY_ID.fullmatch(clip_id):
                raise HubError(400, "invalid_clip")
            clip = None if game is None else game.clips.get(clip_id)
            if not clip:
                raise HubError(404, "clip_unavailable")
            data = {**clip, "game": game.description}
            name = f"{'进球' if clip['kind'] == 'goal' else '角球'} · {' : '.join(map(str, clip['score']))}"
        else:
            raise HubError(400, "invalid_item")
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > self.max_item_bytes:
            raise HubError(413, "clip_too_large")
        item_id, created_at = uuid4().hex, int(time.time())
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM items").fetchone()[0] >= self.max_items:
                raise HubError(409, "community_full")
            db.execute("INSERT INTO items VALUES (?, ?, ?, ?, ?)",
                       (item_id, kind, name, encoded, created_at))
        return self._item((item_id, kind, name, created_at, encoded))


class _Room:
    result_seconds = 30.0

    def __init__(self, app, metadata: dict, idle_seconds: float):
        self._app = app
        self._idle_seconds = idle_seconds
        self._stop = threading.Event()
        self._done = threading.Event()
        self.metadata = metadata
        self._url = app.start()
        self._thread = threading.Thread(target=self._run, name=f"arena-room-{metadata['id'][:8]}", daemon=True)
        self._thread.start()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def _run(self) -> None:
        last_player = time.monotonic()
        finished_at = None
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                # Keep servicing clients briefly so they receive the final score,
                # but a tab left on the result must not hold a room forever.
                if self._app.match_view.state.get("phase") == "finished":
                    if finished_at is None:
                        finished_at = now
                    if now - finished_at >= self.result_seconds:
                        break
                if any(pilot is not None and pilot.kind is PilotKind.HUMAN
                       for pilot in (gateway.active_pilot for gateway in self._app.gateways.values())):
                    last_player = now
                elif now - last_player >= self._idle_seconds:
                    break
                self._app.tick()
                self._stop.wait(max(0, self._app.dt_s - (time.monotonic() - now)))
        except Exception:
            logging.exception("Arena room %s stopped after a match error", self.metadata["id"])
        finally:
            self._done.set()
            self._app.stop()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3.0)

    def summary(self) -> dict:
        app = self._app
        phase = app.match_view.state.get("phase")
        state = {"initial": "waiting", "finished": "finished"}.get(phase, "playing")
        return {
            "id": self.metadata["id"], "name": self.metadata["name"], "state": state,
            "url": self._url, "watch_url": f"{self._url}watch",
            "match": self.metadata["match"],
            "seats": [
                {"seat": seat, "team": app.config.teams[seat], "number": app.player_numbers[seat],
                 "status": "open" if pilot is None else "human" if pilot.kind is PilotKind.HUMAN else "ai"}
                for seat, gateway in app.gateways.items()
                for pilot in (gateway.active_pilot,)
            ],
        }


class LocalHub:
    """Bounded local match instances; shared community data survives restarts."""

    max_rooms = 3
    idle_seconds = 5 * 60

    def __init__(self, asset, duration_s: float, hub_url: str, *, community_path: Path | None = None):
        self._asset = asset
        self._duration = duration_s
        self._url = hub_url
        self.community = Community(community_path or _community_path())
        self._rooms: dict[str, _Room] = {}
        self._lock = threading.Lock()
        self._closed = False

    def _reap(self) -> None:
        self._rooms = {identifier: room for identifier, room in self._rooms.items() if not room.done}

    def rooms(self) -> list[dict]:
        with self._lock:
            self._reap()
            return [room.summary() for room in self._rooms.values()]

    def room(self, room_id: str) -> dict:
        with self._lock:
            self._reap()
            if room_id not in self._rooms:
                raise HubError(404, "room_not_found")
            return self._rooms[room_id].summary()

    def create(self, payload: dict) -> dict:
        from .app import Workbench

        if "name" not in payload or payload.keys() - {"name", "match"}:
            raise HubError(400, "invalid_room")
        name = _name(payload["name"], "invalid_room")
        config, match = _room_match(payload.get("match", {}), self._duration)
        with self._lock:
            if self._closed:
                raise HubError(503, "hub_unavailable")
            self._reap()
            if len(self._rooms) >= self.max_rooms:
                raise HubError(409, "rooms_full")
            room_id = uuid4().hex
            app = Workbench(self._asset, config)
            try:
                metadata = {"id": room_id, "name": name, "hub_url": self._url, "match": match}
                app.console.attach_room(self, metadata)
                app.enable_player_3d("three")
                room = _Room(app, metadata, self.idle_seconds)
            except Exception:
                app.stop()
                raise
            self._rooms[room_id] = room
            return room.summary()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            rooms = tuple(self._rooms.values())
            self._rooms.clear()
        for room in rooms:
            room.close()
