"""Schedules, time windows and the new rule types."""
import sqlite3
from datetime import datetime

import numpy as np
import pytest
from conftest import ROOT, FakeDetector, person
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vpatrol.api.app import create_app
from vpatrol.contracts import CameraState, MaxCount, SceneMatches, SiteCfg, Window, ZoneEmpty, load_site
from vpatrol.patrol.checks import evaluate
from vpatrol.patrol.clock import SiteClock
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.scene import References
from vpatrol.store.db import Store


def st(dets, online=True):
    return CameraState(camera="x", online=online, last_frame_at=1.0, detections=dets)


def rules_site(site, **tour_overrides):
    """The test site plus windows, a reference and rules on cam2/cam3."""
    cfg = site.model_dump()
    cfg["windows"] = {"night": {"start": "19:00", "end": "07:00"}, "late": {"start": "23:00", "end": "06:00"},
                      "day": {"start": "07:00", "end": "19:00"}}
    cfg["references"] = {"corridor_clear": {"camera": "cam3"}}
    t = cfg["tours"][0]
    t["active"] = ["night"]
    t["checkpoints"] = [
        {"camera": "cam2", "dwell_seconds": 1, "checks": [
            "camera_online", {"zone_empty": "driveway", "labels": ["person"]},
            {"max_count": {"zone": "driveway", "label": "car", "max": 0}, "when": "late"}]},
        {"camera": "cam3", "dwell_seconds": 1, "checks": [{"scene_matches": "corridor_clear", "max_change": 0.2}]},
    ]
    t.update(tour_overrides)
    return SiteCfg.model_validate(cfg)


# ---------------- windows & clock ----------------
@pytest.mark.parametrize("when,expected", [
    ("2026-12-11 20:00", True),    # Fri evening, window starts Fri
    ("2026-12-12 03:00", True),    # Sat early morning belongs to Fri's window
    ("2026-12-12 20:00", False),   # Sat evening: window not on Sat
    ("2026-12-11 03:00", False),   # Fri early morning belongs to Thu's window
    ("2026-12-11 19:00", True),    # start is inclusive
    ("2026-12-12 07:00", False),   # end is exclusive
])
def test_overnight_window_belongs_to_the_day_it_starts(when, expected):
    w = Window(start="19:00", end="07:00", days=["fri"])
    assert w.contains(datetime.fromisoformat(when)) is expected


def test_bad_time_format_is_rejected():
    with pytest.raises(ValidationError):
        Window(start="7pm", end="07:00")


def test_simulated_clock_drives_active_windows(site):
    s = rules_site(site)
    clock = SiteClock(s)
    clock.simulate("02:00")
    assert clock.simulated and clock.now().strftime("%H:%M") == "02:00"
    assert clock.active_windows() == {"night", "late"}
    clock.simulate("14:00")
    assert clock.active_windows() == {"day"}
    clock.simulate(None)
    assert not clock.simulated


def test_tour_only_scheduled_inside_its_windows(site, tmp_path):
    s = rules_site(site)
    eng = PatrolEngine(s, FakeDetector([c.id for c in s.cameras]), Store(tmp_path / "p.db"), tmp_path / "snaps")
    eng.clock.simulate("14:00")
    assert not eng.tour_active(s.tours[0])
    eng.clock.simulate("21:00")
    assert eng.tour_active(s.tours[0])


# ---------------- rule types ----------------
def test_rule_outside_its_window_is_skipped_not_failed(site):
    s = rules_site(site)
    car = person(0.1, 0.4, 0.4, 0.9, label="car")
    checks = s.tours[0].checkpoints[0].checks
    res = {r.check: r for r in evaluate(checks, [st([car])], s.camera("cam2"), None, {"night"})}
    r = res["max_count:driveway:car"]
    assert r.skipped and r.passed
    res = {r.check: r for r in evaluate(checks, [st([car])], s.camera("cam2"), None, {"night", "late"})}
    assert not res["max_count:driveway:car"].passed and not res["max_count:driveway:car"].skipped


def test_label_filter_ignores_other_objects_and_motion(site):
    cam = site.camera("cam2")
    rule = [ZoneEmpty(zone_empty="driveway", labels=["person"])]
    car = person(0.1, 0.4, 0.4, 0.9, label="car")
    motion = person(0.1, 0.4, 0.4, 0.9, label="motion")
    assert evaluate(rule, [st([car, motion]), st([motion])], cam, None)[0].passed
    assert not evaluate(rule, [st([person(0.5, 0.4, 0.6, 0.9)])], cam, None)[0].passed


def test_max_count_allows_up_to_the_limit(site):
    cam = site.camera("cam2")
    rule = [MaxCount.model_validate({"max_count": {"zone": "driveway", "label": "car", "max": 2}})]
    cars = [person(0.1 * i, 0.4, 0.1 * i + 0.1, 0.9, label="car") for i in range(3)]
    assert evaluate(rule, [st(cars[:2])], cam, None)[0].passed
    r = evaluate(rule, [st(cars)], cam, None)[0]
    assert not r.passed and "3 cars" in r.detail


def test_scene_without_reference_fails_and_says_how_to_fix(site):
    r = evaluate([SceneMatches(scene_matches="x")], [st([])], site.camera("cam3"), None, None, {"x": None})[0]
    assert not r.passed and "capture" in r.detail


# ---------------- reference pictures ----------------
def _scene(blocked: bool) -> np.ndarray:
    img = np.full((432, 768, 3), 90, np.uint8)
    img[200:, :, :] = 150                      # floor
    img[100:160, 300:340, :] = 30              # door
    if blocked:
        img[220:430, 200:560, :] = 10          # a big box in the escape route
    return img


def test_reference_detects_a_lasting_obstruction(site, tmp_path):
    s = rules_site(site)
    refs = References(s, tmp_path / "refs")
    assert refs.score("corridor_clear", _scene(False)) is None
    refs.capture("corridor_clear", _scene(False))
    assert refs.score("corridor_clear", _scene(False)) == 0.0
    assert refs.score("corridor_clear", _scene(True)) > 0.2


class SceneDet(FakeDetector):
    """cam3 shows a scripted sequence of frames (blocked or clear)."""

    def __init__(self, cams, sequence):
        super().__init__(cams)
        self.seq, self.i = sequence, 0

    def frame(self, cam):
        if cam != "cam3":
            return super().frame(cam)
        f = _scene(self.seq[min(self.i, len(self.seq) - 1)])
        self.i += 1
        return f


@pytest.mark.parametrize("sequence,should_pass", [
    ([True, False, False], True),     # someone/something passes through briefly: not an obstruction
    ([True, True, True], False),      # blocked for the whole dwell: obstruction
])
def test_scene_check_needs_the_change_to_last(site, tmp_path, sequence, should_pass):
    s = rules_site(site)
    det = SceneDet([c.id for c in s.cameras], sequence)
    eng = PatrolEngine(s, det, Store(tmp_path / "p.db"), tmp_path / "snaps", time_scale=0.4)
    eng.refs.capture("corridor_clear", _scene(False))
    res = eng.run_checkpoint(1, 1, s.tours[0].checkpoints[1])
    assert res.results[0].passed is should_pass


def test_skipped_rule_neither_raises_nor_clears_alerts(site, tmp_path):
    s = rules_site(site)
    det = FakeDetector([c.id for c in s.cameras])
    store = Store(tmp_path / "p.db")
    eng = PatrolEngine(s, det, store, tmp_path / "snaps", time_scale=0.01)
    eng.refs.capture("corridor_clear", det.frame("cam3"))  # the fake camera's normal view
    det.dets["cam2"] = [person(0.1, 0.4, 0.4, 0.9, label="car")]
    eng.clock.simulate("02:00")
    eng.run_round(s.tours[0])
    assert [a["check_name"] for a in store.alerts("open")] == ["max_count:driveway:car"]
    eng.clock.simulate("21:00")   # rule now outside its window: the car is still there, alert must stay open
    eng.run_round(s.tours[0])
    assert [a["check_name"] for a in store.alerts("open")] == ["max_count:driveway:car"]
    det.dets["cam2"] = []
    eng.clock.simulate("02:00")   # back in the window and the car has gone: alert resolves
    eng.run_round(s.tours[0])
    assert store.alerts("open") == []


def test_round_records_site_time(site, tmp_path):
    s = rules_site(site)
    store = Store(tmp_path / "p.db")
    eng = PatrolEngine(s, FakeDetector([c.id for c in s.cameras]), store, tmp_path / "snaps", time_scale=0.01)
    eng.clock.simulate("02:00")
    eng.run_round(s.tours[0])
    assert store.rounds()[0]["site_time"].endswith("02:00 (simulated)")


# ---------------- config validation ----------------
@pytest.mark.parametrize("mutate", [
    lambda c: c["tours"][0].update(active=["nope"]),
    lambda c: c["tours"][0]["checkpoints"][0]["checks"].append({"zone_empty": "driveway", "when": "nope"}),
    lambda c: c["references"].update(corridor_clear={"camera": "cam1"}),   # reference on another camera
    lambda c: c["tours"][0]["checkpoints"][0]["checks"].append({"zone_empty": "driveway", "labels": ["person"]}),
    lambda c: c.update(timezone="Mars/Olympus"),
])
def test_config_mistakes_are_rejected(site, mutate):
    cfg = rules_site(site).model_dump()
    mutate(cfg)
    with pytest.raises(ValidationError):
        SiteCfg.model_validate(cfg)


def test_shipped_site_config_is_valid():
    s = load_site(ROOT / "config" / "site.yaml")
    assert {t.id for t in s.tours} == {"night_round", "day_round"}


# ---------------- API ----------------
def test_api_clock_schedule_and_reference_capture(site, tmp_path):
    s = rules_site(site)
    det = FakeDetector([c.id for c in s.cameras])
    store = Store(tmp_path / "p.db")
    eng = PatrolEngine(s, det, store, tmp_path / "snaps", time_scale=0.01)
    c = TestClient(create_app(s, det, store, eng, tmp_path / "snaps"))
    assert c.post("/api/clock", json={"simulate": "25:00"}).status_code == 422
    assert c.post("/api/clock", json={"simulate": "02:00"}).json()["simulated"]
    sch = c.get("/api/schedule").json()
    assert sch["simulated"] and {w["name"] for w in sch["windows"] if w["active"]} == {"night", "late"}
    assert sch["tours"][0]["running_now"]
    assert c.get("/api/references").json()[0]["captured_at"] is None
    assert c.post("/api/references/nope/capture", json={}).status_code == 404
    assert c.post("/api/references/corridor_clear/capture", json={"by": "op"}).status_code == 200
    assert c.get("/api/references/corridor_clear.png").status_code == 200
    det.online["cam3"] = False
    assert c.post("/api/references/corridor_clear/capture", json={}).status_code == 503
    actions = [e["action"] for e in store.audit_log()]
    assert "clock_simulated" in actions and "reference_captured" in actions
    assert store.verify_audit()["ok"]


def test_old_database_is_migrated(tmp_path):
    db = sqlite3.connect(tmp_path / "p.db")
    db.executescript("""
      CREATE TABLE rounds(id INTEGER PRIMARY KEY, tour TEXT, started_at REAL, finished_at REAL, status TEXT);
      CREATE TABLE alerts(id INTEGER PRIMARY KEY, created_at REAL, camera TEXT, check_name TEXT, detail TEXT,
        snapshot TEXT, round_id INTEGER, status TEXT, acked_at REAL, acked_by TEXT, note TEXT);""")
    db.commit()
    s = Store(tmp_path / "p.db")
    rid = s.start_round("t", "Fri 02:00")
    s.raise_alert("cam1", "c", "d", None, rid, "a man in a dark jacket")
    assert s.alerts()[0]["description"] == "a man in a dark jacket"
    assert s.rounds()[0]["site_time"] == "Fri 02:00"
