"""Per-seat virtual hardware with sensor and motor messages only."""

from .geometric import GeometricObserver
from .t2 import T2HardwareSeat, configure_t2_hardware

__all__ = ["GeometricObserver", "T2HardwareSeat", "configure_t2_hardware"]
