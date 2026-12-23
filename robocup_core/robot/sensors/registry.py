"""Sensor capability registry.

The robot layer owns *what a robot can sense*; backends own *how it is sensed*.
Registering a feed makes a declared sensor available; unregistering it (a dropped
camera, an unsupported real-robot sensor) makes skill packs that depend on it
refuse to run instead of silently consuming stale data.
"""

from __future__ import annotations

from typing import Iterable, Mapping

from ...contracts.sensors import SensorCapability, SensorKind, SensorSpec


class SensorRegistry:
    """Declared sensor specs plus their current availability."""

    def __init__(self, specs: Iterable[SensorSpec] = ()) -> None:
        self._specs: dict[str, SensorSpec] = {}
        self._unavailable: dict[str, str] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: SensorSpec) -> None:
        self._specs[spec.name] = spec
        self._unavailable.pop(spec.name, None)

    def register_all(self, specs: Iterable[SensorSpec]) -> None:
        for spec in specs:
            self.register(spec)

    def mark_unavailable(self, name: str, reason: str) -> None:
        if name not in self._specs:
            raise KeyError(f"unknown sensor {name!r}")
        self._unavailable[name] = reason

    def mark_available(self, name: str) -> None:
        self._unavailable.pop(name, None)

    def names(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def spec(self, name: str) -> SensorSpec:
        try:
            return self._specs[name]
        except KeyError as exc:
            raise KeyError(f"unknown sensor {name!r}") from exc

    def available(self, name: str) -> bool:
        return name in self._specs and name not in self._unavailable

    def missing(self, required: Iterable[str]) -> tuple[str, ...]:
        return tuple(name for name in required if not self.available(name))

    def capabilities(self) -> tuple[SensorCapability, ...]:
        return tuple(
            SensorCapability(
                name=spec.name,
                kind=spec.kind,
                rate_hz=spec.rate_hz,
                available=spec.name not in self._unavailable,
                reason=self._unavailable.get(spec.name, ""),
            )
            for spec in self._specs.values()
        )

    def by_kind(self, kind: SensorKind) -> tuple[SensorSpec, ...]:
        return tuple(spec for spec in self._specs.values() if spec.kind is kind)


def proprio_sensor_specs() -> tuple[SensorSpec, ...]:
    """Sensors every supported body reports through the simulator or SDK."""

    return (
        SensorSpec("proprio", SensorKind.PROPRIO, 500.0, payload={"fields": ["dof_pos", "dof_vel"]}),
        SensorSpec(
            "imu",
            SensorKind.PROPRIO,
            500.0,
            payload={"fields": ["base_ang_vel", "projected_gravity", "base_yaw"]},
        ),
        SensorSpec("odometry", SensorKind.ODOMETRY, 50.0, frame_id="field"),
        SensorSpec("ball", SensorKind.BALL, 50.0, frame_id="base_link"),
        SensorSpec("team_radio", SensorKind.TEAM_RADIO, 4.0, frame_id="field"),
        SensorSpec("match", SensorKind.MATCH, 2.0, frame_id="field"),
        SensorSpec("feedback", SensorKind.FEEDBACK, 50.0, frame_id="base_link"),
    )


def simulator_extra_specs() -> tuple[SensorSpec, ...]:
    """Sensors only a simulator can provide; flagged so pilots cannot assume them."""

    return (
        SensorSpec("ball_truth", SensorKind.BALL, 500.0, frame_id="field", ground_truth=True),
        SensorSpec("rgb", SensorKind.IMAGE, 30.0, frame_id="head_camera_optical"),
        SensorSpec("depth", SensorKind.DEPTH, 30.0, frame_id="head_camera_optical"),
        SensorSpec("detection", SensorKind.DETECTION, 30.0, frame_id="head_camera_optical"),
    )


def default_sensor_registry(backend_kind: str = "mujoco") -> SensorRegistry:
    registry = SensorRegistry(proprio_sensor_specs())
    if backend_kind in {"mujoco", "sim"}:
        registry.register_all(simulator_extra_specs())
    else:
        for spec in simulator_extra_specs():
            registry.register(spec)
            registry.mark_unavailable(spec.name, f"ground-truth sensor is unavailable on {backend_kind}")
    return registry


def capabilities_from(registry: SensorRegistry) -> Mapping[str, bool]:
    """Small helper for tests and capability payloads."""

    return {sensor.name: sensor.available for sensor in registry.capabilities()}
