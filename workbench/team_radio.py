"""Delayed, bounded team broadcast for the Workbench; no access to the scene."""

from collections import deque
from copy import deepcopy
from dataclasses import replace
import json
import math
from threading import Lock
from typing import Any, Mapping

from robocup_core.contracts import SensorProvider


class TeamRadio:
    """One channel per team. A release revokes that sender's pending packets."""

    delay = 0.08
    period = 0.20
    ttl = 0.75

    def __init__(self, seats, *, period: float = period, ttl: float = ttl):
        if not (math.isfinite(period) and math.isfinite(ttl) and period > 0 and ttl >= self.delay):
            raise ValueError("radio period must be positive and TTL must cover transmission latency")
        self.period, self.ttl = period, ttl
        self._messages = {seat: deque(maxlen=5) for seat in seats}
        self._lock = Lock()

    def send(self, sender: str, message: Mapping[str, Any] | None) -> None:
        packet = None
        if message is not None:
            packet = {**message, "sender": sender}
            when, generation = packet.get("sent"), packet.get("generation")
            if (type(when) not in (int, float) or not math.isfinite(when)
                    or type(generation) is not int):
                raise ValueError("radio packets require a finite sent time and integer generation")
            # Validate the browser/replay wire representation, while retaining
            # in-process types such as tuple coordinates in the observation.
            json.dumps(packet, allow_nan=False)
            packet = deepcopy(packet)
        with self._lock:
            queue = self._messages[sender]
            if packet is None:
                queue.clear()
                return
            if queue and queue[-1]["generation"] != packet["generation"]:
                queue.clear()
            if not queue or packet["sent"] - queue[-1]["sent"] >= self.period - 1e-8:
                queue.append(packet)

    def receive(self, seat: str, now: float, generation: int) -> tuple[dict, ...]:
        if seat not in self._messages:
            return ()
        result = []
        with self._lock:
            for sender, queue in self._messages.items():
                if sender == seat:
                    continue
                for packet in reversed(queue):
                    age = now - packet["sent"]
                    if packet["generation"] == generation and self.delay - 1e-8 <= age <= self.ttl:
                        result.append(deepcopy(packet))
                        break
        return tuple(result)


class RadioSensors:
    def __init__(self, sensors: SensorProvider, channel: TeamRadio):
        self.sensors = sensors
        self.channel = channel

    def observe(self, robot_id, proprio):
        obs = self.sensors.observe(robot_id, proprio)
        if not obs.can_act:
            return obs
        messages = self.channel.receive(robot_id, obs.sim_time, obs.match.generation)
        return replace(obs, team_radio=messages) if messages else obs
