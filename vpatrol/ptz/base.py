"""Moving a REAL camera to a saved view (PTZ preset). The simulated camera uses a virtual crop instead."""
from __future__ import annotations

from typing import Protocol


class PtzError(Exception):
    """The camera could not be moved. The message never contains addresses, users or passwords."""


class PtzController(Protocol):
    def controls(self, camera_id: str) -> bool:
        """True if this camera is physically moved (its presets are not virtual crops)."""

    def goto(self, camera_id: str, preset: str) -> None:
        """Move to the named preset. Raises PtzError."""

    def status(self) -> dict[str, object]: ...


class NullPtz:
    def controls(self, camera_id: str) -> bool:
        return False

    def goto(self, camera_id: str, preset: str) -> None:
        raise PtzError("PTZ is not enabled")

    def status(self) -> dict[str, object]:
        return {"enabled": False, "cameras": []}
