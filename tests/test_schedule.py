"""Console schedule editor: timings only, admin only, audited, saved across restarts."""
import time

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.auth.service import AuthService
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import ScheduleManager
from vpatrol.store.db import Store

PW = "correct horse battery"


@pytest.fixture
def site():
    """The demo site (it has windows and scheduled tours); the shared fixture is an older, unscheduled copy."""
    from conftest import ROOT

    from vpatrol.contracts import load_site
    return load_site(ROOT / "config" / "site.yaml")


@pytest.fixture
def stack(site, fake, tmp_path):
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    mgr = ScheduleManager(site, store, eng)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn", schedule_mgr=mgr))
    return c, site, store, eng, mgr


def tour_id(site):
    return next(t.id for t in site.tours if t.active)


def test_edit_window_and_tour_applies_live(stack):
    c, site, store, eng, mgr = stack
    tid = tour_id(site)
    old = next(t for t in site.tours if t.id == tid)
    wname = old.active[0]
    r = c.put("/api/schedule", json={
        "windows": {wname: {"start": "20:00", "end": "05:30", "days": ["fri", "mon"]}},
        "tours": {tid: {"every_seconds": 45, "active": [wname]}}})
    assert r.status_code == 200 and r.json() == {"changed": True}
    w = site.windows[wname]
    assert (w.start, w.end, w.days) == ("20:00", "05:30", ["mon", "fri"])      # days normalised to week order
    assert old.every_seconds == 45 and old.active == [wname]
    s = c.get("/api/schedule").json()
    assert s["customised"] is True and s["editable"] is True
    ev = [e for e in store.audit_events() if e["action"] == "schedule_changed"]
    assert len(ev) == 1 and ev[0]["data"]["after"]["tours"][tid]["every_seconds"] == 45
    assert ev[0]["data"]["before"]["windows"][wname]["start"] != "20:00"


def test_no_change_writes_nothing(stack):
    c, site, store, *_ = stack
    cur = mgr_current = stack[4].current()
    r = c.put("/api/schedule", json={"windows": cur["windows"], "tours": cur["tours"]})
    assert r.json() == {"changed": False} and mgr_current
    assert not store.audit_events({"schedule_changed"})


@pytest.mark.parametrize("body", [
    {"windows": {"business_hours": {"start": "25:00", "end": "07:00", "days": ["mon"]}}},
    {"windows": {"business_hours": {"start": "7:00", "end": "19:00", "days": ["mon"]}}},
    {"windows": {"business_hours": {"start": "07:00", "end": "19:00", "days": []}}},
    {"windows": {"business_hours": {"start": "07:00", "end": "19:00", "days": ["funday"]}}},
    {"windows": {"nonexistent": {"start": "07:00", "end": "19:00", "days": ["mon"]}}},
    {"windows": {"business_hours": {"start": "07:00", "end": "19:00", "days": ["mon"], "extra": 1}}},
    {"tours": {"night_round": {"every_seconds": 5, "active": ["after_hours"]}}},
    {"tours": {"night_round": {"every_seconds": 10 ** 7, "active": ["after_hours"]}}},
    {"tours": {"night_round": {"every_seconds": 60, "active": []}}},
    {"tours": {"night_round": {"every_seconds": 60, "active": ["nope"]}}},
    {"tours": {"night_round": {"every_seconds": 60, "active": ["after_hours", "after_hours"]}}},
    {"tours": {"ghost": {"every_seconds": 60, "active": ["after_hours"]}}},
    {"cameras": []}, {"tours": {"night_round": {"every_seconds": 60, "active": ["after_hours"], "checkpoints": []}}},
])
def test_bad_edits_are_refused_and_change_nothing(stack, body):
    c, site, store, eng, mgr = stack
    before = mgr.current()
    assert c.put("/api/schedule", json=body).status_code == 422
    assert mgr.current() == before and mgr.store.get_setting("schedule_overrides") is None
    assert not store.audit_events({"schedule_changed"})


def test_partial_edit_is_all_or_nothing(stack):
    c, site, store, eng, mgr = stack
    before = mgr.current()
    r = c.put("/api/schedule", json={
        "windows": {"business_hours": {"start": "08:00", "end": "18:00", "days": ["mon"]}},
        "tours": {"ghost": {"every_seconds": 60, "active": ["after_hours"]}}})
    assert r.status_code == 422 and mgr.current() == before


def test_saved_across_restart_and_restore(stack, site, fake, tmp_path):
    c, site, store, eng, mgr = stack
    tid = tour_id(site)
    orig = mgr.current()
    c.put("/api/schedule", json={"tours": {tid: {"every_seconds": 77, "active": [orig["tours"][tid]["active"][0]]}}})
    # simulate a restart: a fresh site and engine on the same database
    from conftest import ROOT

    from vpatrol.contracts import load_site
    site2 = load_site(ROOT / "config" / "site.yaml")
    eng2 = PatrolEngine(site2, fake, store, tmp_path / "sn2", time_scale=0.01)
    mgr2 = ScheduleManager(site2, store, eng2)
    assert mgr2.current() == orig                      # defaults captured before overrides
    mgr2.load_saved()
    assert next(t for t in site2.tours if t.id == tid).every_seconds == 77
    mgr2.restore_defaults("tester")
    assert mgr2.current() == orig and store.get_setting("schedule_overrides") is None
    mgr3 = ScheduleManager(site2, store, eng2)
    mgr3.load_saved()
    assert mgr3.current() == orig                      # nothing saved any more
    assert [e["action"] for e in store.audit_events({"schedule_restored"})] == ["schedule_restored"]


def test_stale_saved_changes_are_ignored_not_fatal(stack):
    c, site, store, eng, mgr = stack
    store.set_setting("schedule_overrides", {"windows": {"gone": {"start": "01:00", "end": "02:00", "days": ["mon"]}},
                                             "tours": {}})
    before = mgr.current()
    mgr.load_saved()
    assert mgr.current() == before


def test_shorter_interval_pulls_next_round_forward(stack):
    c, site, store, eng, mgr = stack
    tid = tour_id(site)
    t = next(t for t in site.tours if t.id == tid)
    eng.next_due[tid] = time.time() + 3000
    c.put("/api/schedule", json={"tours": {tid: {"every_seconds": 60, "active": list(t.active)}}})
    assert eng.next_due[tid] <= time.time() + 61


def test_schedule_window_change_changes_when_patrol_runs(stack):
    c, site, store, eng, mgr = stack
    tid = tour_id(site)
    t = next(t for t in site.tours if t.id == tid)
    eng.clock.simulate("12:00")
    c.put("/api/schedule", json={"windows": {t.active[0]: {"start": "11:00", "end": "13:00", "days":
                                                          ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}}})
    assert eng.tour_active(t)


def test_lab_mode_refuses_editing(site, tmp_path):
    from conftest import ROOT

    from vpatrol.detection.scripted import ScriptedDetector
    from vpatrol.lab.api import LabContext
    from vpatrol.lab.scenarios import ScenarioRunner
    store = Store(tmp_path / "l.db")
    runner = ScenarioRunner(store)
    det = ScriptedDetector(site, runner, stills_dir=ROOT / "lab" / "stills")
    det.start()
    eng = PatrolEngine(site, det, store, tmp_path / "sn", time_scale=0.0)
    tok = "t" * 24
    c = TestClient(create_app(site, det, store, eng, tmp_path / "sn", LabContext(tok, runner)),
                   headers={"X-Lab-Token": tok})
    assert c.get("/api/schedule").json()["editable"] is False
    assert c.put("/api/schedule", json={}).status_code == 403
    assert c.post("/api/schedule/restore").status_code == 403


def test_roles_admin_edits_operator_reads(site, fake, tmp_path):
    store = Store(tmp_path / "r.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    auth = AuthService(store)
    app = create_app(site, fake, store, eng, tmp_path / "sn", auth=auth)
    a = TestClient(app)
    r = a.post("/api/auth/setup", json={"username": "david", "password": PW, "code": auth._setup_code})
    a.headers["X-VP-CSRF"] = r.json()["csrf"]
    a.post("/api/users", json={"username": "olivia", "password": PW + "1", "role": "operator"})
    o = TestClient(app)
    ro = o.post("/api/auth/login", json={"username": "olivia", "password": PW + "1"})
    o.headers["X-VP-CSRF"] = ro.json()["csrf"]
    tid = tour_id(site)
    body = {"tours": {tid: {"every_seconds": 90, "active": next(t for t in site.tours if t.id == tid).active}}}
    assert o.get("/api/schedule").status_code == 200
    assert o.put("/api/schedule", json=body).status_code == 403
    assert o.post("/api/schedule/restore").status_code == 403
    assert TestClient(app).put("/api/schedule", json=body).status_code == 401
    assert a.put("/api/schedule", json=body).status_code == 200
    assert store.audit_events({"schedule_changed"})[0]["actor"] == "david"
