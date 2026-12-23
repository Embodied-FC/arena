"""robocup_mujoco workbench: the outer layer around the headless kernel.

The kernel (``robocup_core``) never imports this package.  The workbench owns
composition and presentation: MuJoCo scene, arena runner, pilot console, the
read-only spectator stream and the renderer hook (Filament).
"""

from __future__ import annotations

from importlib import import_module

from .app import Workbench, WorkbenchConfig
from .spectator import SpectatorServer

_RENDER_EXPORTS = (
    "FilamentRenderer",
    "RendererUnavailable",
    "ensure_studio_available",
)
__all__ = ["SpectatorServer", "Workbench", "WorkbenchConfig", *_RENDER_EXPORTS]


def __getattr__(name: str):
    if name not in _RENDER_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(".render", __name__), name)
    globals()[name] = value
    return value
