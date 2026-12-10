"""Detector interface: anything that can report per-camera state and frames."""
from __future__ import annotations

from typing import Protocol

import numpy as np

from vpatrol.contracts import CameraState


class Detector(Protocol):
    def state(self, camera: str) -> CameraState: ...
    def frame(self, camera: str) -> np.ndarray | None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
