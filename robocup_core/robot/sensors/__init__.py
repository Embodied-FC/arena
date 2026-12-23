"""Sensor declarations and providers."""

from __future__ import annotations

from .providers import CompositeSensorProvider, ScriptedSensorProvider
from .registry import (
    SensorRegistry,
    capabilities_from,
    default_sensor_registry,
    proprio_sensor_specs,
    simulator_extra_specs,
)

__all__ = [
    "CompositeSensorProvider",
    "ScriptedSensorProvider",
    "SensorRegistry",
    "capabilities_from",
    "default_sensor_registry",
    "proprio_sensor_specs",
    "simulator_extra_specs",
]
