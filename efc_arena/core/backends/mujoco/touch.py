"""Ball-touch attribution for the MuJoCo scene.

The referee needs to know *who touched the ball last* to decide throw-in
direction, corners and goal kicks.  MuJoCo already solves the contacts; this
module maps a contact pair onto a robot and remembers the newest one.
"""

from __future__ import annotations

from collections.abc import Iterator

from .scene import MujocoScene


class TouchTracker:
    """Scans ``data.contact`` after each physics step."""

    def __init__(self, scene: MujocoScene, *, ball_name: str = "ball") -> None:
        self._scene = scene
        self._ball_name = ball_name
        self._ball_geom: int | None = None
        self._root_to_robot: dict[int, str] = {}
        self._last: tuple[str, float] | None = None
        self._touching: tuple[str, ...] = ()
        self.touch_count = 0
        self._rebuild()

    def _rebuild(self) -> None:
        model = self._scene.model
        try:
            self._ball_geom = int(model.geom(f"{self._ball_name}_geom").id)
        except KeyError:
            self._ball_geom = None
        self._root_to_robot = {
            int(plant.binding.root_body_id): robot_id
            for robot_id, plant in self._scene.plants.items()
        }

    @property
    def last(self) -> tuple[str, float] | None:
        return self._last

    def reset(self) -> None:
        self._last = None
        self._touching = ()
        self.touch_count = 0

    def touching(self) -> tuple[str, ...]:
        """Robots whose body currently touches the ball."""

        return tuple(dict.fromkeys(self._contacts()))

    @property
    def sampled_contacts(self) -> tuple[str, ...]:
        """Distinct robots that touched the ball in the last sampled step."""
        return self._touching

    def update(self) -> tuple[str, float] | None:
        """Return the newest touch in the current contacts and remember it."""

        if self._ball_geom is None:
            self._rebuild()
            if self._ball_geom is None:
                return None
        contacts = tuple(self._contacts())
        self._touching = tuple(dict.fromkeys(contacts))
        if not contacts:
            return None
        self.touch_count += len(contacts)
        self._last = contacts[-1], float(self._scene.data.time)
        return self._last

    def _contacts(self) -> Iterator[str]:
        if self._ball_geom is None:
            return
        model, data = self._scene.model, self._scene.data
        for index in range(int(data.ncon)):
            contact = data.contact[index]
            # MuJoCo can include separated pairs within a geom's margin and
            # excluded contacts with no active constraint in the contact list.
            if contact.dist > 0 or contact.efc_address < 0:
                continue
            a, b = map(int, contact.geom)
            if self._ball_geom not in (a, b):
                continue
            body = model.geom_bodyid[b if a == self._ball_geom else a]
            robot = self._root_to_robot.get(int(model.body_rootid[body]))
            if robot is not None:
                yield robot
