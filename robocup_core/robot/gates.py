"""Rule gates.

Stage 1 ships two: ``AllowAllGate`` for tests and ``MatchPhaseGate`` for real
runs.  A full arena will add penalty, set-play and generation checks; they all
return the same :class:`GateDecision` shape, so the executor does not change.
"""

from __future__ import annotations

from ..contracts.observation import SeatObservation
from ..contracts.rules import GateDecision, MatchPhase
from ..contracts.skills import SkillCommand

class AllowAllGate:
    """Test/fixture gate: everything the pilot asks for is allowed."""

    def evaluate(self, observation: SeatObservation, requested: SkillCommand | None) -> GateDecision:
        return GateDecision.allow()


class MatchPhaseGate:
    """Block motion outside PLAY; recovery and holding stay available."""

    def __init__(
        self,
        *,
        hold_skill: str = "hold",
        exempt_skills: tuple[str, ...] = ("get_up", "hold"),
        ready_motion: bool = False,
        recover_in_set: bool = False,
    ) -> None:
        self.hold_skill = hold_skill
        self.exempt_skills = exempt_skills
        self.motion_phases = (
            (MatchPhase.PLAY, MatchPhase.READY) if ready_motion else (MatchPhase.PLAY,)
        )
        self.recover_in_set = recover_in_set

    def evaluate(self, observation: SeatObservation, requested: SkillCommand | None) -> GateDecision:
        if requested is None:
            return GateDecision.allow()
        if requested.skill in self.exempt_skills:
            return GateDecision.allow()
        phase = observation.match.phase
        if observation.match.can_act and phase in self.motion_phases:
            return GateDecision.allow()
        if (
            self.recover_in_set and phase is MatchPhase.SET and not observation.match.paused
            and observation.match.penalty is None and requested.skill == "get_up"
            and requested.issuer == "recovery_guard"
        ):
            return GateDecision.allow()
        return GateDecision.replace(self._hold(requested), f"motion_blocked:{phase.value}")

    def _hold(self, requested: SkillCommand) -> SkillCommand:
        return SkillCommand(
            skill=self.hold_skill,
            seq=requested.seq,
            params={},
            issued_sim_time=requested.issued_sim_time,
            issuer="rule_gate",
        )
