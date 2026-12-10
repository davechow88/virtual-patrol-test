"""Shared data contracts. Every module talks through these types only."""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Union

import yaml
from pydantic import BaseModel, Field, model_validator

Point = tuple[float, float]  # normalised 0..1 (x, y)
Rect = tuple[float, float, float, float]  # normalised x1, y1, x2, y2


class CameraCfg(BaseModel):
    id: str
    name: str
    zones: dict[str, list[Point]] = Field(default_factory=dict)
    ptz_presets: dict[str, Rect] = Field(default_factory=dict)


class ZoneEmpty(BaseModel):
    zone_empty: str


Check = Union[Literal["camera_online"], ZoneEmpty]


class CheckpointCfg(BaseModel):
    camera: str
    preset: str | None = None
    dwell_seconds: float = 4
    checks: list[Check]


class TourCfg(BaseModel):
    id: str
    name: str
    every_seconds: int
    checkpoints: list[CheckpointCfg]


class AlertsCfg(BaseModel):
    cooldown_seconds: int = 300


class SiteCfg(BaseModel):
    site: str
    rtsp_base: str
    cameras: list[CameraCfg]
    tours: list[TourCfg]
    alerts: AlertsCfg = AlertsCfg()

    @model_validator(mode="after")
    def _cross_check(self) -> SiteCfg:
        """Catch config typos at load time instead of mid-patrol."""
        cams = {c.id: c for c in self.cameras}
        for t in self.tours:
            for i, cp in enumerate(t.checkpoints):
                where = f"tour {t.id} checkpoint {i}"
                cam = cams.get(cp.camera)
                if cam is None:
                    raise ValueError(f"{where}: unknown camera {cp.camera!r}")
                if cp.preset is not None and cp.preset not in cam.ptz_presets:
                    raise ValueError(f"{where}: camera {cam.id} has no preset {cp.preset!r}")
                for c in cp.checks:
                    if isinstance(c, ZoneEmpty) and c.zone_empty not in cam.zones:
                        raise ValueError(f"{where}: camera {cam.id} has no zone {c.zone_empty!r}")
        return self

    def camera(self, cam_id: str) -> CameraCfg:
        for c in self.cameras:
            if c.id == cam_id:
                return c
        raise KeyError(cam_id)


def load_site(path: str | Path) -> SiteCfg:
    return SiteCfg.model_validate(yaml.safe_load(Path(path).read_text()))


class Detection(BaseModel):
    label: str  # "person", "car", ... or "motion" (unclassified movement)
    box: Rect  # normalised, full camera frame
    score: float


class CameraState(BaseModel):
    camera: str
    online: bool
    last_frame_at: float | None
    detections: list[Detection]


class CheckResult(BaseModel):
    check: str
    passed: bool
    detail: str


class CheckpointResult(BaseModel):
    round_id: int
    seq: int
    camera: str
    preset: str | None
    started_at: float
    finished_at: float
    passed: bool
    results: list[CheckResult]
    snapshot: str | None  # file name under var/snapshots


def check_name(c: Check) -> str:
    return c if isinstance(c, str) else f"zone_empty:{c.zone_empty}"
