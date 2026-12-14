"""Shared data contracts. Every module talks through these types only."""
from __future__ import annotations

import re
from datetime import datetime, time
from pathlib import Path
from typing import Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Point = tuple[float, float]  # normalised 0..1 (x, y)
Rect = tuple[float, float, float, float]  # normalised x1, y1, x2, y2


class CameraCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a typo in config/site.yaml must fail at start, not be ignored
    id: str
    name: str
    zones: dict[str, list[Point]] = Field(default_factory=dict)
    ptz_presets: dict[str, Rect] = Field(default_factory=dict)
    # Only for a REAL ONVIF camera: preset name -> the camera's own preset token. Moves the camera for real.
    ptz_tokens: dict[str, str] = Field(default_factory=dict)

    @field_validator("ptz_tokens", mode="before")
    @classmethod
    def _tokens_text(cls, v: object) -> object:
        # YAML turns an unquoted 1 into a number; the camera's preset number is text to us
        if isinstance(v, dict):
            return {k: str(t) if isinstance(t, int) and not isinstance(t, bool) else t for k, t in v.items()}
        return v

    @model_validator(mode="after")
    def _tokens_match(self) -> "CameraCfg":
        for name, tok in self.ptz_tokens.items():
            if name not in self.ptz_presets:
                raise ValueError(f"camera {self.id}: ptz_tokens names unknown preset {name!r}")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", str(tok)):
                raise ValueError(f"camera {self.id}: preset token for {name!r} has unusual characters")
        return self


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
def _all_days() -> list[Day]:
    return ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


_HHMM = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


class Window(BaseModel):
    """A daily time window in site-local time. start > end means it runs past midnight;
    `days` names the day the window STARTS on (Fri 19:00-07:00 covers Sat 03:00)."""
    model_config = ConfigDict(extra="forbid")
    start: str
    end: str
    days: list[Day] = Field(default_factory=lambda: _all_days())

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not _HHMM.fullmatch(v):
            raise ValueError(f"time must be HH:MM (24h), got {v!r}")
        return v

    def contains(self, now: datetime) -> bool:
        def t(v: str) -> time:
            return time(int(v[:2]), int(v[3:]))
        s, e, cur = t(self.start), t(self.end), now.time()
        today, yesterday = DAYS[now.weekday()], DAYS[(now.weekday() - 1) % 7]
        if s == e:  # 24h window
            return today in self.days
        if s < e:
            return today in self.days and s <= cur < e
        # crosses midnight: evening part belongs to today, early-morning part to yesterday's window
        return (today in self.days and cur >= s) or (yesterday in self.days and cur < e)


class ReferenceCfg(BaseModel):
    """An expected view (e.g. fire exit clear), captured from the console and compared each patrol."""
    model_config = ConfigDict(extra="forbid")
    camera: str
    preset: str | None = None
    roi: Rect = (0.0, 0.0, 1.0, 1.0)  # part of the (preset) view to compare
    description: str = ""

    @field_validator("roi")
    @classmethod
    def _roi_ok(cls, r: Rect) -> Rect:
        if not (0 <= r[0] < r[2] <= 1 and 0 <= r[1] < r[3] <= 1):
            raise ValueError(f"roi {list(r)} must be x1,y1,x2,y2 within 0..1 with x1<x2 and y1<y2")
        return r


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    when: str | None = None  # window name; outside it the rule is skipped


class ZoneEmpty(_Rule):
    zone_empty: str
    labels: list[str] | None = None  # only these object types count (None = any object or sustained motion)

    @field_validator("labels")
    @classmethod
    def _labels_ok(cls, v: list[str] | None) -> list[str] | None:
        if v is not None and (not v or "motion" in v):
            raise ValueError("labels must list object types such as [person, car]; omit it to also flag motion")
        return v


class MaxCountSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone: str
    label: str
    max: int = Field(ge=0)


class MaxCount(_Rule):
    max_count: MaxCountSpec


class SceneMatches(_Rule):
    scene_matches: str  # reference name
    max_change: float = Field(0.2, gt=0, le=1)


Rule = Union[ZoneEmpty, MaxCount, SceneMatches]
Check = Union[Literal["camera_online"], ZoneEmpty, MaxCount, SceneMatches]


class CheckpointCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a typo in config/site.yaml must fail at start, not be ignored
    camera: str
    preset: str | None = None
    dwell_seconds: float = 4
    checks: list[Check]


class TourCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a typo in config/site.yaml must fail at start, not be ignored
    id: str
    name: str
    every_seconds: int = Field(ge=10)
    active: list[str] | None = None  # window names; scheduled rounds only run inside one (None = always)
    checkpoints: list[CheckpointCfg]


class AlertsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a typo in config/site.yaml must fail at start, not be ignored
    cooldown_seconds: int = 300


class SiteCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a typo in config/site.yaml must fail at start, not be ignored
    site: str
    rtsp_base: str
    timezone: str = "Asia/Singapore"
    windows: dict[str, Window] = Field(default_factory=dict)
    references: dict[str, ReferenceCfg] = Field(default_factory=dict)
    cameras: list[CameraCfg]
    tours: list[TourCfg]
    alerts: AlertsCfg = AlertsCfg()

    @model_validator(mode="after")
    def _cross_check(self) -> SiteCfg:
        """Catch config typos at load time instead of mid-patrol."""
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(self.timezone)
        except Exception:
            raise ValueError(f"unknown timezone {self.timezone!r} (use e.g. Asia/Singapore)") from None
        cams = {c.id: c for c in self.cameras}
        for name, ref in self.references.items():
            if ref.camera not in cams:
                raise ValueError(f"reference {name}: unknown camera {ref.camera!r}")
            if ref.preset is not None and ref.preset not in cams[ref.camera].ptz_presets:
                raise ValueError(f"reference {name}: camera {ref.camera} has no preset {ref.preset!r}")
        for t in self.tours:
            for w in t.active or []:
                if w not in self.windows:
                    raise ValueError(f"tour {t.id}: unknown window {w!r}")
            for i, cp in enumerate(t.checkpoints):
                where = f"tour {t.id} checkpoint {i}"
                cam = cams.get(cp.camera)
                if cam is None:
                    raise ValueError(f"{where}: unknown camera {cp.camera!r}")
                if cp.preset is not None and cp.preset not in cam.ptz_presets:
                    raise ValueError(f"{where}: camera {cam.id} has no preset {cp.preset!r}")
                names = [check_name(c) for c in cp.checks]
                if len(names) != len(set(names)):
                    raise ValueError(f"{where}: duplicate checks {names}")
                for c in cp.checks:
                    if isinstance(c, str):
                        continue
                    if c.when is not None and c.when not in self.windows:
                        raise ValueError(f"{where}: unknown window {c.when!r}")
                    zone = c.zone_empty if isinstance(c, ZoneEmpty) else (
                        c.max_count.zone if isinstance(c, MaxCount) else None)
                    if zone is not None and zone not in cam.zones:
                        raise ValueError(f"{where}: camera {cam.id} has no zone {zone!r}")
                    if isinstance(c, SceneMatches):
                        sref = self.references.get(c.scene_matches)
                        if sref is None:
                            raise ValueError(f"{where}: unknown reference {c.scene_matches!r}")
                        if (sref.camera, sref.preset) != (cp.camera, cp.preset):
                            raise ValueError(f"{where}: reference {c.scene_matches} is for "
                                             f"{sref.camera}/{sref.preset}, not {cp.camera}/{cp.preset}")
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
    skipped: bool = False  # rule not active right now (outside its window); never raises or resolves alerts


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
    """Stable name: used as the alert key, so it must not change between rounds."""
    if isinstance(c, str):
        return c
    if isinstance(c, ZoneEmpty):
        return f"zone_empty:{c.zone_empty}" + (f"[{','.join(sorted(c.labels))}]" if c.labels else "")
    if isinstance(c, MaxCount):
        return f"max_count:{c.max_count.zone}:{c.max_count.label}"
    return f"scene_matches:{c.scene_matches}"
