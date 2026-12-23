"""Robot gateway: the only object the rest of the program needs.

It wires one plant, one sensor provider, one authority, one executor and one
recovery guard into a single ``tick()``.  Workbench players and research agents talk to a
gateway, never to MuJoCo directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

from ..contracts.control import ControlSource, PilotIdentity, RobotCapabilities
from ..contracts.embodiment import ActuatorCommand, BackendKind, RobotPlant
from ..contracts.observation import PublicMatchState, SeatObservation
from ..contracts.sensors import SensorProvider
from ..contracts.skills import SkillCommand, SkillReceipt
from .authority import SingleSourceAuthority
from .executor import SkillExecutor


_MATCH_STATE_HISTORY = 64


@dataclass(frozen=True, slots=True)
class ControlFrame:
    """What one control tick saw, requested and selected, before physics steps."""

    observation: SeatObservation
    source: ControlSource | None
    requested: SkillCommand | None
    executing: SkillCommand | None
    receipt: SkillReceipt | None
    # The pilot-facing receipt may still describe a previous task or rejection.
    step_receipt: SkillReceipt | None = None
    recovery: dict | None = None


@dataclass(frozen=True, slots=True)
class PreparedDecision:
    """A sampled request that may wait at a simulator decision boundary."""

    observation: SeatObservation
    requested: SkillCommand | None
    authority_revision: int


class RobotGateway:
    """Drives exactly one seat."""

    def __init__(
        self,
        *,
        plant: RobotPlant,
        sensors: SensorProvider,
        capabilities: RobotCapabilities,
        authority: SingleSourceAuthority,
        executor: SkillExecutor,
    ) -> None:
        if capabilities.robot_id != plant.robot_id:
            raise ValueError(
                f"capabilities are for {capabilities.robot_id!r}, plant is {plant.robot_id!r}"
            )
        if capabilities.backend is not plant.backend_kind:
            raise ValueError(
                f"capabilities backend {capabilities.backend.value} does not match plant "
                f"{plant.backend_kind.value}"
            )
        self._plant = plant
        self._sensors = sensors
        self._capabilities = capabilities
        self._authority = authority
        self._executor = executor
        self._observation: SeatObservation | None = None
        self._control_frame: ControlFrame | None = None
        self._last_request: SkillCommand | None = None
        self._match_updates: tuple[tuple[int, PublicMatchState], ...] = ()
        self._control_lock = Lock()
        self._authority_revision = 0

    # -- read-only surface for SDK / arena -------------------------------
    @property
    def robot_id(self) -> str:
        return self._plant.robot_id

    @property
    def backend_kind(self) -> BackendKind:
        return self._plant.backend_kind

    @property
    def capabilities(self) -> RobotCapabilities:
        return self._capabilities

    @property
    def observation(self) -> SeatObservation | None:
        return self._observation

    @property
    def control_frame(self) -> ControlFrame | None:
        return self._control_frame

    def _recovery_status(self, observation: SeatObservation) -> dict | None:
        """Read the body-owned attempt budget on the control thread."""
        guard = self._executor.guard
        if not guard.attempts and not guard.failing_reason:
            return None
        if self.active_skill != "get_up" and observation.proprio.upright_cos >= guard.config.ready_upright_cos:
            return None
        status = {"attempt": guard.attempts, "limit": guard.config.max_attempts}
        if guard.failing_reason and self.active_skill != "get_up":
            status["failure"] = guard.failing_reason
        if guard.retry_at is not None:
            status["retry_s"] = round(max(0., guard.retry_at - observation.sim_time), 3)
        return status

    def match_state_updates(self, after: int | None = None) -> tuple[tuple[int, PublicMatchState], ...]:
        """Return the latest snapshot, or retained changes after a known revision."""
        updates = self._match_updates
        if after is None:
            return updates[-1:]
        if not updates or after >= updates[-1][0]:
            return ()
        return updates[max(0, after - updates[0][0] + 1):]

    @property
    def latest_receipt(self) -> SkillReceipt | None:
        return self._executor.latest_receipt

    @property
    def active_skill(self) -> str | None:
        return self._executor.active_skill

    @property
    def active_pilot(self) -> PilotIdentity | None:
        return self._authority.active_identity

    @property
    def last_command(self) -> SkillCommand | None:
        return self._executor.last_accepted_command

    # -- control surfaces ------------------------------------------------
    def claim(self, source: ControlSource, *, force: bool = False) -> bool:
        with self._control_lock:
            previous = self._authority.active_source
            claimed = self._authority.claim(source, force=force)
            if claimed and previous is not source:
                self._authority_revision += 1
                self._last_request = None
                self._executor.stand_down("control_taken")
            return claimed

    def release(self, pilot_id: str, reason: str = "released") -> bool:
        with self._control_lock:
            released = self._authority.release(pilot_id, reason)
            if released:
                self._authority_revision += 1
                self._last_request = None
                self._executor.stand_down(reason)
            return released

    def heartbeat(self) -> bool:
        with self._control_lock:
            return self._authority.heartbeat()

    def reset_motion(self) -> None:
        """Reset the controller after a physical reset without changing its pilot."""
        with self._control_lock:
            self._authority_revision += 1
            self._last_request = None
            self._executor.reset()

    def affordances(self):
        self._require_observation()
        return self._executor.affordances(self._observation)  # type: ignore[arg-type]

    def submit(self, command: SkillCommand) -> None:
        """Inject a command directly, bypassing the pilot polling loop.

        Used by in-process pilots (behavior-tree adapter, scripted tests) and by
        the arena when it must issue a safety command.
        """

        source = self._authority.active_source
        if source is None:
            raise RuntimeError(f"{self._plant.robot_id}: no active pilot to accept a command")
        queue = getattr(source, "push_command", None)
        if queue is None:
            raise RuntimeError(f"{self._plant.robot_id}: active pilot does not accept pushed commands")
        queue(command)

    # -- main loop -------------------------------------------------------
    def tick(self) -> ActuatorCommand:
        observation = self._sample()
        with self._control_lock:
            return self._apply(self._poll(observation))

    def sample_decision(self) -> PreparedDecision:
        observation = self._sample()
        with self._control_lock:
            return self._poll(observation)

    def apply_decision(self, decision: PreparedDecision) -> ActuatorCommand:
        with self._control_lock:
            return self._apply(decision)

    def _sample(self) -> SeatObservation:
        proprio = self._plant.read_proprio()
        observation = self._sensors.observe(self._plant.robot_id, proprio)
        self._observation = observation
        # Publish immutable revisions so a socket polling more slowly than the
        # control loop still sees short-lived changes between its pushes.
        updates = self._match_updates
        if not updates or updates[-1][1].status_key() != observation.match.status_key():
            revision = updates[-1][0] + 1 if updates else 1
            self._match_updates = updates[-(_MATCH_STATE_HISTORY - 1):] + ((revision, observation.match),)
        return observation

    def _poll(self, observation: SeatObservation) -> PreparedDecision:
        last = self._control_frame
        if last is not None and last.observation.match.generation != observation.match.generation:
            self._last_request = None
        previous = self._authority.active_source
        requested = self._authority.poll(observation, self._executor.latest_receipt)
        if previous is not None and self._authority.active_source is None:
            self._authority_revision += 1
            self._last_request = None
            self._executor.stand_down("lease_expired")
        return PreparedDecision(observation, requested, self._authority_revision)

    def _apply(self, decision: PreparedDecision) -> ActuatorCommand:
        observation = decision.observation
        # A disconnected or replaced pilot cannot apply an old command when
        # a Playtest resumes from a decision boundary.
        requested = decision.requested if decision.authority_revision == self._authority_revision else None
        if requested is not None:
            self._last_request = requested
        command = self._executor.step(observation, requested)
        self._plant.apply_command(command)
        self._control_frame = ControlFrame(
            observation, self._authority.active_source, self._last_request,
            self._executor.last_executed_command, self._executor.latest_receipt,
            self._executor.last_step_receipt, self._recovery_status(observation),
        )
        return command

    def _require_observation(self) -> None:
        if self._observation is None:
            raise RuntimeError(f"{self._plant.robot_id}: tick() must run before reading affordances")
