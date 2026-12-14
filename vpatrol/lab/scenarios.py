"""Named scenarios for lab mode. They only change what the scripted detector reports; everything
after that (rounds, rules, alerts, audit) is the real engine, because the course teaches that the
engine decides."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from vpatrol.contracts import Detection
from vpatrol.store.db import Store

MIN_DURATION_S, MAX_DURATION_S = 5.0, 900.0


@dataclass(frozen=True)
class ScenarioDef:
    name: str
    description: str
    default_duration_s: float
    detections: dict[str, list[Detection]] = field(default_factory=dict)  # camera -> what it reports
    offline: frozenset[str] = frozenset()                                 # cameras that report offline


SCENARIOS: dict[str, ScenarioDef] = {s.name: s for s in (
    ScenarioDef(
        "person_at_gate",
        "A person stands in the carpark driveway (camera cam2), clearly inside the driveway zone.",
        180.0,
        # box centre-bottom sits well inside the driveway zone [0..1] x [0.3..1] of cam2
        {"cam2": [Detection(label="person", box=(0.42, 0.42, 0.52, 0.86), score=0.93)]}),
    ScenarioDef(
        "camera_offline",
        "The lobby camera (cam1) stops reporting, as if its cable was pulled.",
        180.0,
        offline=frozenset({"cam1"})),
    ScenarioDef(
        "clear",
        "Nothing is detected anywhere. Ends any running scenario straight away.",
        0.0),
)}


@dataclass
class _Running:
    scenario: ScenarioDef
    started: float
    ends: float


class ScenarioRunning(Exception):
    """A scenario is already running."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


class ScenarioRunner:
    """At most one scenario runs at a time. It stops itself after its duration. Starting and ending
    are written to the audit log so the checks endpoint can derive facts from it."""

    def __init__(self, store: Store, scenarios: dict[str, ScenarioDef] | None = None):
        self.store = store
        self.scenarios = scenarios or SCENARIOS
        self._lock = threading.Lock()
        self._run: _Running | None = None

    def _expire_locked(self) -> None:
        if self._run is not None and time.monotonic() >= self._run.ends:
            name = self._run.scenario.name
            self._run = None
            self.store.audit("lab", "scenario_ended", {"name": name, "reason": "finished"})

    def start(self, name: str, duration_s: float | None = None, actor: str = "lab") -> dict[str, object]:
        """Raises KeyError for an unknown name, ScenarioRunning if one is already running,
        ValueError for a duration outside the allowed range."""
        sc = self.scenarios[name]
        dur = sc.default_duration_s if duration_s is None else float(duration_s)
        if duration_s is not None and name != "clear" and not (MIN_DURATION_S <= dur <= MAX_DURATION_S):
            raise ValueError(f"duration must be between {MIN_DURATION_S:g} and {MAX_DURATION_S:g} seconds")
        with self._lock:
            self._expire_locked()
            if name == "clear":
                if self._run is not None:
                    ended = self._run.scenario.name
                    self._run = None
                    self.store.audit(actor, "scenario_ended", {"name": ended, "reason": "cleared"})
                self.store.audit(actor, "scenario_started", {"name": "clear", "duration_s": 0})
                return {"name": "clear", "running": False}
            if self._run is not None:
                raise ScenarioRunning(self._run.scenario.name)
            now = time.monotonic()
            self._run = _Running(sc, now, now + dur)
            self.store.audit(actor, "scenario_started", {"name": name, "duration_s": dur})
            return {"name": name, "running": True, "duration_s": dur}

    def active(self) -> ScenarioDef | None:
        with self._lock:
            self._expire_locked()
            return self._run.scenario if self._run else None

    def running(self) -> dict[str, object] | None:
        with self._lock:
            self._expire_locked()
            if self._run is None:
                return None
            return {"name": self._run.scenario.name,
                    "ends_in_s": max(0, round(self._run.ends - time.monotonic()))}

    def listing(self) -> list[dict[str, object]]:
        return [{"name": s.name, "description": s.description, "default_duration_s": s.default_duration_s}
                for s in self.scenarios.values()]

    def forget(self) -> None:
        """Used by reset: drop any running scenario without writing to the (about to be wiped) audit log."""
        with self._lock:
            self._run = None
