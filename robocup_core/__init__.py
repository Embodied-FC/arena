"""Core layers of the RoboCup workbench.

The package is split along the same boundaries as the MujoVerse mods:

* :mod:`robocup_core.contracts` -- pure data/protocol contracts, no physics, no torch.
* :mod:`robocup_core.robot`     -- robot assets, skill packs, sensors, authority (MujoBots).
* :mod:`robocup_core.arena`     -- match state machine and refereeing (MineArena), later stage.
* :mod:`robocup_core.backends`  -- MuJoCo / real-robot plants (MujoCraft), later stage.
* :mod:`robocup_core.pilots`    -- in-process research pilots and gateway.

Applications inject robot assets and skills; the kernel does not load plugins.
"""

__all__ = ["contracts", "robot"]
