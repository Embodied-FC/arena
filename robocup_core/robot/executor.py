"""Skill executor: the single place where priority is decided.

Order of precedence on every tick is fixed and independent of who is flying the
robot:

1. body-owned recovery (fall detected) -- highest, cannot be preempted;
2. rule gate (referee phase, penalties) -- may replace or deny the request;
3. the active pilot's latest command;
4. the default safety skill (``hold``).

Every transition produces a :class:`SkillReceipt`, so a human HUD, a behavior
tree's ``RUNNING/SUCCESS/FAILURE`` and an agent's decision loop read the same
outcome.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts.control import RobotCapabilities
from ..contracts.observation import SeatObservation
from ..contracts.rules import CommandRuleGate
from ..contracts.embodiment import ActuatorCommand
from ..contracts.skills import (
    Affordance,
    SkillSpec,
    SkillCommand,
    SkillKind,
    SkillPack,
    SkillPhase,
    SkillReceipt,
)
from .recovery_guard import RecoveryGuard


@dataclass(frozen=True, slots=True)
class ExecutorConfig:
    default_skill: str = "hold"
    recovery_skill: str = "get_up"
    default_seq: int = 0


class SkillExecutor:
    """Resolves a pilot request into one skill pack and one actuator command."""

    def __init__(
        self,
        *,
        capabilities: RobotCapabilities,
        packs: dict[str, SkillPack],
        gate: CommandRuleGate,
        guard: RecoveryGuard | None = None,
        config: ExecutorConfig | None = None,
    ) -> None:
        self._capabilities = capabilities
        self._packs = dict(packs)
        self._gate = gate
        self._guard = guard or RecoveryGuard()
        self._config = config or ExecutorConfig()
        if self._config.default_skill not in self._packs:
            raise ValueError(f"default skill {self._config.default_skill!r} is not registered")
        self._active: SkillPack | None = None
        self._active_cmd: SkillCommand | None = None
        self._started_at = 0.0
        self._internal_seq = 0
        self._recovery_seq = -1
        self._notice: SkillReceipt | None = None
        self._sticky: SkillReceipt | None = None
        self._generation: int | None = None
        self.latest_receipt: SkillReceipt | None = None
        self.last_step_receipt: SkillReceipt | None = None
        self.last_executed_command: SkillCommand | None = None

    # -- introspection ---------------------------------------------------
    @property
    def capabilities(self) -> RobotCapabilities:
        return self._capabilities

    @property
    def active_skill(self) -> str | None:
        return None if self._active is None else self._active.spec.name

    @property
    def guard(self) -> RecoveryGuard:
        return self._guard

    @property
    def last_accepted_command(self) -> SkillCommand | None:
        """The pilot command currently driving the robot (None when on hold)."""

        return self._active_cmd

    @property
    def packs(self) -> dict[str, SkillPack]:
        return dict(self._packs)

    def affordances(self, observation: SeatObservation) -> tuple[Affordance, ...]:
        """Cheap "may this seat use it now" answer for pilots and HUDs."""

        result: list[Affordance] = []
        for name, pack in sorted(self._packs.items()):
            if not pack.spec.supports(self._capabilities.backend):
                result.append(Affordance(name, False, "backend_unsupported"))
                continue
            missing = self._capabilities.requires(pack.spec.required_sensors)
            if missing:
                result.append(Affordance(name, False, f"missing_sensor:{','.join(missing)}"))
                continue
            result.append(Affordance(name, True, params=self._affordance_params(name, pack.spec, observation)))
        return tuple(result)

    def _affordance_params(self, name: str, spec: SkillSpec, observation: SeatObservation) -> dict:
        """Server-computed parameters, so pilots and UIs share one source."""

        params: dict = dict(spec.params)
        if name == "walk":
            params["limits"] = {
                axis: [float(low), float(high)]
                for axis, (low, high) in self._capabilities.velocity_limits.items()
            }
        if name in ("shoot", "shoot_stream", "chase", "dribble", "pass"):
            params["ball_visible"] = bool(observation.ball.visible)
        if name == "get_up":
            params["fallen"] = bool(observation.proprio.upright_cos < 0.6)
        return params

    def stand_down(self, reason: str = "control_released") -> None:
        """Stop the active skill now, without waiting for its watchdog."""

        if self._active is None:
            return
        finished = self._active.status()
        if self.active_skill == self._config.recovery_skill and not finished.terminal:
            return
        self._active.on_exit(reason)
        if not finished.terminal:
            self._notice = SkillReceipt(
                skill=finished.skill,
                seq=finished.seq,
                phase=SkillPhase.PREEMPTED,
                reason=reason,
                sim_time=finished.sim_time,
            )
        self._active = None
        self._active_cmd = None
        self._sticky = None

    def reset(self) -> None:
        for pack in self._packs.values():
            pack.reset()
        self._guard.reset()
        self._active = None
        self._active_cmd = None
        self._started_at = 0.0
        self._recovery_seq = -1
        self._notice = None
        self._sticky = None
        self.latest_receipt = None
        self.last_step_receipt = None
        self.last_executed_command = None
        self._generation = None

    # -- main loop -------------------------------------------------------
    def step(
        self, observation: SeatObservation, requested: SkillCommand | None
    ) -> ActuatorCommand:
        now = observation.sim_time
        self._internal_seq += 1
        self._notice = None
        generation = observation.match.generation
        if self._generation is not None and self._generation != generation:
            if self.active_skill not in (None, self._config.recovery_skill):
                self.stand_down("match_restarted")
        self._generation = generation
        if requested is not None and (
            self._active_cmd is None or requested.seq != self._active_cmd.seq
        ):
            # A fresh pilot command clears the previously shown outcome.
            self._sticky = None

        requested = self._recovery_override(observation, requested)

        candidate = requested
        if candidate is None and self._active is not None and not self._active.status().terminal:
            candidate = self._active_cmd
        decision = self._gate.evaluate(observation, candidate)
        if decision.override is not None:
            if candidate is not None and decision.reason:
                self._notice = SkillReceipt(
                    skill=candidate.skill,
                    seq=candidate.seq,
                    phase=SkillPhase.REJECTED,
                    reason=decision.reason,
                    sim_time=now,
                )
            requested = decision.override
        elif not decision.allowed:
            if requested is None:
                self.stand_down(decision.reason)
            requested = None

        requested = self._enforce_watchdog(observation, requested)

        pack, command = self._resolve(observation, requested, now)
        if command.skill == self._config.recovery_skill and command.issuer == "recovery_guard":
            if self._recovery_seq != command.seq:
                # A gate may hold a down robot or the pack may reject entry.
                # Neither starts an attempt until the recovery pack will run.
                self._guard.begin(now)
                self._recovery_seq = command.seq
        elif self._recovery_seq >= 0:
            self._guard.interrupt()
            self._recovery_seq = -1
        actuator = pack.step(observation, command)
        self.last_executed_command = command
        status = pack.status()
        self.last_step_receipt = status
        if status.terminal:
            self._sticky = status
            # Settle now: a lease handoff can clear the pack before the next tick.
            if command.skill == self._config.recovery_skill:
                if status.phase is SkillPhase.SUCCEEDED:
                    self._guard.mark_ready()
                else:
                    self._guard.fail(status.reason, status.sim_time)
                self._recovery_seq = -1
        # A terminal outcome stays readable until the next accepted pilot
        # command, so a slow (sub-Hz) agent cannot miss it between polls.
        self.latest_receipt = self._notice or self._sticky or status
        return actuator

    # -- precedence stages ----------------------------------------------
    def _recovery_override(
        self, observation: SeatObservation, requested: SkillCommand | None
    ) -> SkillCommand | None:
        name = self._config.recovery_skill
        pack = self._packs.get(name)
        if pack is None:
            return requested

        if self._active is pack:
            receipt = pack.status()
            if not receipt.terminal:
                if (self._recovery_seq < 0 and requested is not None
                        and requested.skill == name):
                    return requested
                return self._active_cmd
            return requested

        self._guard.update(observation.proprio)
        if self._guard.may_request():
            return self._recovery_command(observation, self._internal_seq)
        return requested

    def _recovery_command(self, observation: SeatObservation, seq: int) -> SkillCommand:
        return SkillCommand(
            skill=self._config.recovery_skill,
            seq=max(0, seq),
            params={"trigger": "auto", "trigger_manual": True},
            issued_sim_time=observation.sim_time,
            issuer="recovery_guard",
        )

    def _enforce_watchdog(
        self, observation: SeatObservation, requested: SkillCommand | None
    ) -> SkillCommand | None:
        if requested is not None:
            return requested
        pack = self._active
        if pack is None or pack.spec.kind is not SkillKind.STREAMING:
            return None
        if pack is self._packs.get(self._config.default_skill):
            return None
        command_timeout = None if self._active_cmd is None else self._active_cmd.timeout_s
        timeout = command_timeout if command_timeout is not None else pack.spec.watchdog_s
        if timeout is None or observation.sim_time - self._started_at <= timeout:
            return None
        seq = -1 if self._active_cmd is None else self._active_cmd.seq
        self._notice = SkillReceipt(
            skill=pack.spec.name,
            seq=seq,
            phase=SkillPhase.EXPIRED,
            reason="watchdog_expired",
            sim_time=observation.sim_time,
        )
        pack.on_exit("watchdog_expired")
        self._active = None
        self._active_cmd = None
        return None

    # -- resolution ------------------------------------------------------
    def _resolve(
        self,
        observation: SeatObservation,
        requested: SkillCommand | None,
        now: float,
    ) -> tuple[SkillPack, SkillCommand]:
        if requested is not None:
            name, command = requested.skill, requested
        elif (
            self._active is not None
            and self._active_cmd is not None
            and not self._active.status().terminal
        ):
            # Streaming packs keep running until a newer command or the
            # watchdog supersedes them; tasks continue to their terminal phase.
            name, command = self._active.spec.name, self._active_cmd
        else:
            name = self._config.default_skill
            command = self._default_command(now)

        pack = self._packs.get(name)
        if pack is None:
            return self._fallback(observation, now, "unknown_skill", name, command)
        missing = self._capabilities.requires(pack.spec.required_sensors)
        if missing:
            return self._fallback(
                observation, now, f"missing_sensor:{','.join(missing)}", name, command
            )

        if self._active is pack:
            if self._active_cmd is not None and command.seq == self._active_cmd.seq:
                return pack, command
            if pack.spec.kind is SkillKind.TASK:
                # A new command for the same task is a *restart*, not a no-op:
                # timers and terminal state must not leak into the new attempt.
                finished = pack.status()
                pack.on_exit("superseded")
                if self._notice is None and finished.terminal:
                    self._notice = finished
                ok, reason = pack.can_enter(observation, command)
                if not ok:
                    return self._fallback(observation, now, reason, name, command)
                pack.on_enter(observation, command)
                self._active_cmd = command
                self._started_at = now
                return pack, command
            ok, reason = pack.can_enter(observation, command)
            if not ok:
                return self._fallback(observation, now, reason, name, command)
            self._active_cmd = command
            self._started_at = now
            return pack, command

        if self._active is not None:
            finished = self._active.status()
            self._active.on_exit("superseded")
            if self._notice is None and finished.terminal:
                # Surface the task outcome exactly once before falling back.
                self._notice = finished
            self._active = None
            self._active_cmd = None

        ok, reason = pack.can_enter(observation, command)
        if not ok:
            return self._fallback(observation, now, reason, name, command)

        pack.on_enter(observation, command)
        self._active = pack
        self._active_cmd = command
        self._started_at = now
        return pack, command

    def _fallback(
        self,
        observation: SeatObservation,
        now: float,
        reason: str,
        name: str,
        command: SkillCommand,
    ) -> tuple[SkillPack, SkillCommand]:
        self._notice = SkillReceipt(
            skill=name,
            seq=command.seq,
            phase=SkillPhase.REJECTED,
            reason=reason,
            sim_time=now,
        )
        if self._active is not None and self._active.spec.name != self._config.default_skill:
            self._active.on_exit(f"rejected:{reason}")
            self._active = None
            self._active_cmd = None

        default_cmd = self._default_command(now)
        hold = self._packs[self._config.default_skill]
        if self._active is not hold:
            ok, why = hold.can_enter(observation, default_cmd)
            if not ok:
                raise RuntimeError(f"default skill {self._config.default_skill!r} cannot run: {why}")
            hold.on_enter(observation, default_cmd)
            self._active = hold
            self._active_cmd = default_cmd
            self._started_at = now
        return hold, self._active_cmd or default_cmd

    def _default_command(self, now: float) -> SkillCommand:
        return SkillCommand(
            skill=self._config.default_skill,
            seq=self._config.default_seq,
            params={},
            issued_sim_time=now,
            issuer="executor",
        )
