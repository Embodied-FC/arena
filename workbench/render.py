"""Renderer hook: publish kernel state to the browser without touching physics.

Rendering is read-only.  The workbench calls ``publish(data)`` once per control
tick; the renderer may drop frames or be absent entirely (headless runs).

The kernel never imports this module, and this module only touches
``mujoco.studio`` when a renderer is actually constructed -- so a headless
install (``requirements/core.txt``) runs without the rendering stack.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from robocup_core.contracts import PilotKind

from ._filament import filament_isolation_headers, handle_seat_filament_get

class RendererUnavailable(RuntimeError):
    """Raised when 3D rendering is requested without ``mujoco-studio``."""


def ensure_studio_available() -> None:
    """Fail with a clear message instead of a deep ImportError."""

    try:
        import mujoco.studio  # noqa: F401
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise RendererUnavailable(
            "3D rendering requires the 'mujoco-studio' package "
            "(pip install mujoco-studio). The headless kernel does not need it; "
            "see requirements/core.txt vs requirements/workbench.txt."
        ) from exc


class FilamentRenderer:
    """Thin wrapper over the MuJoCo Studio renderer."""

    def __init__(self, scene, **kwargs: Any) -> None:
        ensure_studio_available()
        from ._filament import WebFilament

        self._filament = WebFilament(scene.model, scene.data, **kwargs)
        self.published = 0

    def publish(self, data) -> None:
        self._filament.publish(data)
        self.published += 1

    def status(self) -> dict[str, object]:
        return dict(self._filament.status())

    def close(self) -> None:
        self._filament.close()


class PlayerRenderer:
    """Studio only sees a per-seat geometry snapshot, not live physics."""

    def __init__(self, scene, gateways, field_length: float, ground_footprint, player_numbers) -> None:
        ensure_studio_available()
        from ._seat_filament import MATCH_VIEW, SeatFilament

        self._gateways = gateways
        self._ground_footprint = ground_footprint
        self.distance = max(5.0, 1.14 * field_length)
        self._pilots = dict.fromkeys(gateways)
        self.ready_pilots = {}
        robots = []
        for seat, gateway in gateways.items():
            binding = scene.plant(gateway.robot_id).binding
            team = scene.team_of(gateway.robot_id)
            robots.append(SimpleNamespace(
                name=gateway.robot_id, base_qpos_adr=binding.root_qpos_address,
                joint_qpos_addresses=list(binding.qpos_addresses),
                team_id=team, team_color="blue" if team == 1 else "red",
                player_id=str(player_numbers[seat]),
            ))
        ball_joint = scene.model.joint("ball_free").id
        ball_root = int(scene.model.jnt_qposadr[ball_joint])
        self._stream = SeatFilament(
            scene.model, robots, ball_root, roles=(*gateways, MATCH_VIEW),
            distance=self.distance,
        )
        ports = self._stream.ports()
        self.spectator_port = ports.pop(MATCH_VIEW)
        self.ports = ports

    def publish_spectator(self, data, generation: int) -> None:
        self._stream.publish_spectator(data, generation=generation)

    def publish(self, data) -> None:
        self._stream.seq += 1
        for seat, gateway in self._gateways.items():
            pilot = gateway.active_pilot
            obs = gateway.observation
            if pilot is not None and pilot.kind is PilotKind.HUMAN and obs is not None:
                names = (gateway.robot_id, *(p.robot_id for p in obs.players if p.visible))
                self._stream.publish_view(
                    seat, data.qpos, names, obs.ball.visible, data.time,
                    generation=obs.match.generation, ground_polygon=self._ground_footprint(gateway.robot_id),
                )
                self._pilots[seat] = pilot
            elif self._pilots[seat] is not None:
                self._stream.publish_view(seat, data.qpos, (), False, data.time, generation=None)
                self._pilots[seat] = None

    def close(self) -> None:
        self._stream.close()
