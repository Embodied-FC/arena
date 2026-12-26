"""Physics, hardware and match contracts for EFC Arena.

Subpackages:

* :mod:`efc_arena.core.contracts` -- pure data/protocol contracts, no physics, no torch.
* :mod:`efc_arena.core.robot`     -- physical robot assets, profiles, and sensors.
* :mod:`efc_arena.core.arena`     -- match state machine, refereeing, and scheduling.
* :mod:`efc_arena.core.backends`  -- MuJoCo plants and simulation sensor providers.
Applications inject assets and robot controllers; the kernel does not load plugins.
"""

__all__ = ["contracts", "robot"]
