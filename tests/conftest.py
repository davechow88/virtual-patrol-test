import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vpatrol.contracts import CameraState, Detection, load_site  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def site():
    return load_site(ROOT / "tests" / "site_test.yaml")  # fixed: tests must not change with the demo site


class FakeDetector:
    """Scripted detector: set .dets[cam] and .online[cam] from a test."""

    def __init__(self, cams):
        self.dets = {c: [] for c in cams}
        self.online = {c: True for c in cams}

    def start(self): ...
    def stop(self): ...

    def state(self, cam):
        return CameraState(camera=cam, online=self.online[cam], last_frame_at=1.0,
                           detections=self.dets[cam] if self.online[cam] else [])

    def frame(self, cam):
        return np.zeros((90, 160, 3), np.uint8) if self.online[cam] else None


@pytest.fixture
def fake(site):
    return FakeDetector([c.id for c in site.cameras])


def person(x1, y1, x2, y2, label="person"):
    return Detection(label=label, box=(x1, y1, x2, y2), score=0.8)
