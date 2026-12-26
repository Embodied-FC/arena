"""Optional private debug annotations. The match thread never waits on ingress."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
from secrets import compare_digest, token_urlsafe
from threading import Lock
import time
from typing import Any

from efc_arena.integrations.debug_telemetry import (
    RATE_HZ, TelemetryError, is_json_number, normalize_channels, validate_annotations,
)

TTL_S = .5
RECORD_BYTES_PER_ROBOT = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Sample:
    generation: int
    sim_time: float
    binding: int
    telemetry: dict
    size: int


@dataclass(frozen=True, slots=True)
class RobotDebugSignal:
    generation: int
    sim_time: float
    binding: int
    decision_seq: int | None
    outcome: dict | None


@dataclass(slots=True)
class _Slot:
    lock: Any = field(default_factory=Lock)
    next_at: float = -math.inf
    sample: Sample | None = None
    signals: deque[RobotDebugSignal] = field(default_factory=deque)
    decision_key: tuple[int, int, int] | None = None


@dataclass(frozen=True, slots=True)
class _Boundary:
    generation: int
    sim_time: float
    playing: bool
    bindings: dict[str, int]
    paused: bool = False


class DebugTelemetry:
    """One replaceable sample per configured robot, bound to Arena's clock."""

    def __init__(self, robots, external_robots=(), *, signals: bool = False, clock=time.monotonic):
        self._robots = {robot_id: _Slot() for robot_id in robots}
        self._tokens = {robot_id: f"Bearer {token_urlsafe(32)}".encode("ascii") for robot_id in external_robots}
        self._signals = signals
        self._clock = clock
        self._boundary = _Boundary(0, 0.0, False, {})

    @property
    def has_hardware(self) -> bool:
        return bool(self._tokens)

    def hardware_credentials(self, url: str) -> dict:
        return {"version": 1, "url": url, "robots": {
            robot_id: {"token": header.decode("ascii").removeprefix("Bearer ")}
            for robot_id, header in self._tokens.items()
        }}

    def hardware_robot_id(self, authorization: str) -> str | None:
        received = authorization.encode("utf-8")
        return next((robot_id for robot_id, header in self._tokens.items() if compare_digest(received, header)), None)

    def set_boundary(self, generation: int, sim_time: float, playing: bool,
                     bindings: dict[str, int], *, paused: bool = False) -> None:
        # Snapshot belongs to the match thread. Readers only see complete, immutable references.
        self._boundary = _Boundary(generation, sim_time, playing, bindings, paused)

    def hardware_state(self, robot_id: str) -> dict:
        boundary = self._boundary
        connection = boundary.bindings.get(robot_id)
        if not boundary.playing or connection is None:
            raise TelemetryError("telemetry_robot_inactive", 409)
        return {"robot_id": robot_id, "generation": boundary.generation, "connection": connection,
                "sim_time": boundary.sim_time}

    def submit_hardware(self, robot_id: str, data: dict) -> dict:
        annotations = data.keys() & {"decision", "outcome"}
        if (not {"generation", "connection"} <= data.keys()
                or not ("telemetry" in data or annotations)
                or (annotations and not self._signals)
                or data.keys() - {"generation", "connection", "sim_time", "telemetry", "decision", "outcome"}
                or type(data["generation"]) is not int or type(data["connection"]) is not int):
            raise TelemetryError("invalid_telemetry")
        current = self.hardware_state(robot_id)
        if data["generation"] != current["generation"] or data["connection"] != current["connection"]:
            raise TelemetryError("stale_telemetry", 409)
        sim_time = data.get("sim_time", current["sim_time"])
        if annotations:
            if "telemetry" in data:
                # An invalid mixed request must not leave a clock signal behind.
                normalize_channels(data["telemetry"])
            self._submit_signal(robot_id, current, sim_time, data)
        if "telemetry" in data:
            try:
                self.submit(robot_id, current["generation"], current["sim_time"], current["connection"],
                            data["telemetry"], sim_time=sim_time)
            except TelemetryError as exc:
                if not annotations or exc.code != "telemetry_rate_limited":
                    raise
                return {**current, "sim_time": float(sim_time), "accepted": True, "telemetry_accepted": False}
        return {**current, "sim_time": float(sim_time), "accepted": True}

    def _submit_signal(self, robot_id: str, current: dict, sim_time, data: dict) -> None:
        if not is_json_number(sim_time) or not -1e-8 <= current["sim_time"] - sim_time <= TTL_S + 1e-8:
            raise TelemetryError("stale_telemetry", 409)
        validate_annotations(data)
        # Older clients also put team fields in this object. The clock uses only its sequence.
        decision_seq, outcome = data.get("decision", {}).get("seq"), data.get("outcome")
        generation, binding = current["generation"], current["connection"]
        slot = self._robots[robot_id]
        if not slot.lock.acquire(blocking=False):
            raise TelemetryError("telemetry_rate_limited", 429)
        try:
            if decision_seq is not None and slot.decision_key is not None:
                last_generation, last_binding, last_seq = slot.decision_key
                if (generation, binding) == (last_generation, last_binding) and decision_seq <= last_seq:
                    decision_seq = None
            if decision_seq is None and outcome is None:
                return
            if len(slot.signals) >= 16:
                raise TelemetryError("telemetry_rate_limited", 429)
            if decision_seq is not None:
                slot.decision_key = generation, binding, decision_seq
            slot.signals.append(RobotDebugSignal(generation, float(sim_time), binding, decision_seq, outcome))
        finally:
            slot.lock.release()

    def drain_signals(self):
        """Consume a bounded batch on the match thread without waiting on ingress."""
        if not self._signals:
            return
        for robot_id, slot in self._robots.items():
            for _ in range(len(slot.signals)):
                yield robot_id, slot.signals.popleft()

    def submit(self, robot_id: str, generation: int, now: float, binding: int,
               payload, *, sim_time: float) -> Sample:
        if not is_json_number(sim_time) or not -1e-8 <= now - sim_time <= TTL_S + 1e-8:
            raise TelemetryError("stale_telemetry", 409)
        slot = self._robots[robot_id]
        if not slot.lock.acquire(blocking=False):
            raise TelemetryError("telemetry_rate_limited", 429)
        try:
            wall = self._clock()
            if wall < slot.next_at:
                raise TelemetryError("telemetry_rate_limited", 429)
            slot.next_at = wall + 1 / RATE_HZ
            old = slot.sample
            if (old is not None and old.binding == binding and old.generation == generation
                    and sim_time < old.sim_time):
                raise TelemetryError("stale_telemetry", 409)
            channels, size = normalize_channels(payload)
            sample = Sample(generation, float(sim_time), binding, channels, size)
            slot.sample = sample
            return sample
        finally:
            slot.lock.release()

    def sample(self, robot_id: str, generation: int, sim_time: float, binding: int | None) -> Sample | None:
        sample = self._robots[robot_id].sample
        if (sample and sample.telemetry and sample.generation == generation and sample.binding == binding
                and -1e-8 <= sim_time - sample.sim_time <= TTL_S + 1e-8):
            return sample
        return None

    def live(self, selected: str | None = None) -> dict:
        boundary = self._boundary
        players = {}
        if boundary.playing:
            for robot_id, binding in boundary.bindings.items():
                if selected is not None and robot_id != selected:
                    continue
                sample = self.sample(robot_id, boundary.generation, boundary.sim_time, binding)
                if sample is not None:
                    players[robot_id] = {"generation": sample.generation, "sim_time": sample.sim_time,
                                     "telemetry": sample.telemetry}
        return {"generation": boundary.generation, "sim_time": boundary.sim_time,
                "paused": boundary.paused, "players": players}
