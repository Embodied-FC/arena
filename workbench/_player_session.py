"""Browser player claims shared by the player socket and authenticated views."""

from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Mapping

from robocup_core.contracts.control import PilotIdentity, PilotKind
from robocup_core.contracts.skills import SkillParamError
from robocup_core.robot.gateway import RobotGateway

from ._player_queue import QueuedPilot
from ._player_payloads import (
    capabilities_payload,
    command_from_payload,
    observation_payload,
)


class SessionError(Exception):
    """A player request error with a code understood by the browser."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_payload(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(slots=True)
class PilotSession:
    token: str
    seat: str
    pilot_id: str
    pilot: QueuedPilot
    gateway: RobotGateway
    _recent: Deque[float] = field(default_factory=deque)


class PilotSessionManager:
    """Owns seat claims and the per-session command channel.

    When a forced takeover succeeds, it also revokes the previous player's token.
    """

    def __init__(
        self,
        gateways: Mapping[str, RobotGateway],
        *,
        token_factory: Callable[[], str] | None = None,
        command_rate_limit_hz: float = 200.0,
        clock: Callable[[], float] = time.monotonic,
        human_only: bool = False,
        seat_fallbacks: Mapping[str, PilotIdentity] | None = None,
    ) -> None:
        self._gateways = dict(gateways)
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(16))
        self._rate_limit_hz = float(command_rate_limit_hz)
        self._clock = clock
        self._human_only = human_only
        self._seat_fallbacks = None if seat_fallbacks is None else dict(seat_fallbacks)
        self._lock = threading.Lock()
        self._sessions: dict[str, PilotSession] = {}

    # -- session lifecycle ----------------------------------------------
    def open(
        self,
        seat: str,
        *,
        pilot_id: str,
        kind: PilotKind | str = PilotKind.LLM_AGENT,
        display_name: str = "",
        force: bool = False,
    ) -> tuple[PilotSession, dict[str, Any]]:
        gateway = self._gateway(seat)
        identity = PilotIdentity(
            pilot_id=pilot_id,
            kind=PilotKind(kind) if isinstance(kind, str) else kind,
            display_name=display_name or pilot_id,
        )
        if self._human_only and identity.kind is not PilotKind.HUMAN:
            raise SessionError("human_only", "this seat is for a human player")
        pilot = QueuedPilot(identity)
        token = self._token_factory()
        session = PilotSession(
            token=token,
            seat=seat,
            pilot_id=pilot_id,
            pilot=pilot,
            gateway=gateway,
        )
        with self._lock:
            if self._seat_fallbacks is None:
                claimed = gateway.claim(pilot, force=force)
            else:
                # All human room claims go through this lock. The room simulation
                # can only fill an empty seat with its own fallback between reads.
                claimed = gateway.claim(pilot)
                active = gateway.active_pilot
                if not claimed and active is not None and active is self._seat_fallbacks.get(seat):
                    claimed = gateway.claim(pilot, force=True)
                elif not claimed and active is None:
                    claimed = gateway.claim(pilot)
            if not claimed:
                active = gateway.active_pilot
                raise SessionError(
                    "seat_controlled",
                    f"seat {seat!r} is controlled by {active.pilot_id if active else 'unknown'}",
                )
            self._reap_other_tokens(seat, keep=token)
            self._sessions[token] = session
        return session, self._hello(session)

    def close(self, token: str, reason: str = "client_release") -> bool:
        with self._lock:
            session = self._sessions.pop(token, None)
            if session is None:
                return False
            if session.gateway.active_pilot is session.pilot.identity:
                session.gateway.release(session.pilot_id, reason)
            return True

    def clear(self) -> None:
        with self._lock:
            for session in self._sessions.values():
                if session.gateway.active_pilot is session.pilot.identity:
                    session.gateway.release(session.pilot_id, "console_stopped")
            self._sessions.clear()

    def validate(self, token: str) -> PilotSession:
        """A push transport must verify ownership even when the pilot is idle."""

        session = self._session(token)
        self._assert_authority(session)
        return session

    # -- message dispatch -----------------------------------------------
    def handle(self, token: str, message: Mapping[str, Any]) -> dict[str, Any]:
        session = self.validate(token)
        kind = message.get("type")
        if kind == "ping":
            return {"alive": session.gateway.heartbeat()}
        if kind == "command":
            return self._command(session, message.get("command"))
        raise SessionError("unknown_message_type", f"unknown message type {kind!r}")

    # -- helpers ---------------------------------------------------------
    def _gateway(self, seat: str) -> RobotGateway:
        try:
            return self._gateways[seat]
        except KeyError as exc:
            raise SessionError("unknown_seat", f"no such seat {seat!r}") from exc

    def _session(self, token: str) -> PilotSession:
        with self._lock:
            session = self._sessions.get(token)
        if session is None:
            raise SessionError("unauthorized", "unknown or released token")
        return session

    def _assert_authority(self, session: PilotSession) -> None:
        active = session.gateway.active_pilot
        if active is not session.pilot.identity:
            raise SessionError(
                "not_authority",
                f"seat {session.seat!r} is no longer controlled by {session.pilot_id!r}",
            )

    def _hello(self, session: PilotSession) -> dict[str, Any]:
        gateway = session.gateway
        return {
            "seat": session.seat,
            "robot_id": gateway.robot_id,
            "pilot_id": session.pilot_id,
            "capabilities": capabilities_payload(gateway.capabilities),
            "observation": None if gateway.observation is None else observation_payload(gateway.observation),
        }

    def _command(self, session: PilotSession, payload: Any) -> dict[str, Any]:
        self._check_rate(session)
        try:
            command = command_from_payload(payload)
        except SkillParamError as exc:
            raise SessionError("invalid_command", str(exc)) from exc
        if not session.pilot.push(command):
            raise SessionError("stale_seq", f"seq {command.seq} is not newer than the accepted one")
        return {"accepted": True, "seq": command.seq, "skill": command.skill}

    def _check_rate(self, session: PilotSession) -> None:
        now = self._clock()
        window = 1.0
        while session._recent and now - session._recent[0] > window:
            session._recent.popleft()
        limit = max(1, int(self._rate_limit_hz * window))
        if len(session._recent) >= limit:
            raise SessionError("rate_limited", "too many commands")
        session._recent.append(now)

    def _reap_other_tokens(self, seat: str, *, keep: str) -> None:
        for token, session in list(self._sessions.items()):
            if session.seat == seat and token != keep:
                self._sessions.pop(token, None)
