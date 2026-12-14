"""CHECKER: attacks on the console schedule editor that were tried and CLEARED (these pass)."""
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.auth.service import AuthService
from vpatrol.contracts import load_site
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import KEY, ScheduleManager
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"


@pytest.fixture
def site():
    return load_site(ROOT / "config" / "site.yaml")


@pytest.fixture
def stack(site, fake, tmp_path):
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    mgr = ScheduleManager(site, store, eng)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn", schedule_mgr=mgr),
                   raise_server_exceptions=False)
    return c, site, store, eng, mgr


def tour(s, tid):
    return next(t for t in s.tours if t.id == tid)


W = "business_hours"


def wb(**kw):
    d = {"start": "07:00", "end": "19:00", "days": ["mon"]}
    d.update(kw)
    return {"windows": {W: d}}


def tb(**kw):
    d = {"every_seconds": 60, "active": ["after_hours"]}
    d.update(kw)
    return {"tours": {"night_round": d}}


BAD = [wb(start="24:00"), wb(start="07:60"), wb(start=" 07:00"), wb(start="07:00\n"), wb(start="7:00\n"),
       wb(start=700), wb(start=None), wb(days=["ｍｏｎ"]), wb(days=["mon "]), wb(days="mon"), wb(days=[1]),
       wb(days=["mon"] * 8), wb(days=None), {"windows": {W: None}}, {"windows": []}, {"windows": None},
       tb(every_seconds=True), tb(every_seconds=None), tb(every_seconds=60.5), tb(every_seconds=-60),
       tb(every_seconds=10 ** 40), tb(every_seconds=29), tb(every_seconds=86401), tb(every_seconds=[60]),
       tb(active="after_hours"), tb(active=[None]), tb(active=["AFTER_HOURS"]), tb(active=["after_hours"] * 51),
       {"tours": {"night_round": None}}, {"__proto__": {}}, {"constructor": {"prototype": {}}},
       {"windows": {f"w{i}": {"start": "07:00", "end": "08:00", "days": ["mon"]} for i in range(51)}},
       {"windows": {}, "tours": {}, "zones": {}}]


@pytest.mark.parametrize("body", BAD)
def test_bad_shapes_give_clean_422_and_change_nothing(stack, body):
    c, site, store, eng, mgr = stack
    before = mgr.current()
    r = c.put("/api/schedule", json=body)
    assert r.status_code == 422, r.text
    assert mgr.current() == before and store.get_setting(KEY) is None


@pytest.mark.parametrize("raw", ['[]', '"x"', '5', 'null', '{"tours":{"night_round":{"every_seconds":NaN,'
                                 '"active":["after_hours"]}}}', '{"tours":{"night_round":{"every_seconds":'
                                 'Infinity,"active":["after_hours"]}}}', '{bad json'])
def test_non_dict_and_nan_bodies_422(stack, raw):
    c, *_ = stack
    r = c.put("/api/schedule", content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 422


def test_case_duplicate_days_normalised(stack):
    c, site, *_ = stack
    assert c.put("/api/schedule", json=wb(days=["MON", "mon", "Fri"])).status_code == 200
    assert site.windows[W].days == ["mon", "fri"]


def test_failed_save_changes_nothing_live(stack, monkeypatch):
    c, site, store, eng, mgr = stack
    before = mgr.current()

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(store, "change_setting_audited", boom)
    assert c.put("/api/schedule", json=tb(every_seconds=600)).status_code == 500
    assert mgr.current() == before and not store.audit_events({"schedule_changed"})


def test_always_on_tour_not_editable_or_exposed(site, fake, tmp_path):
    tour(site, "day_round").active = None
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    mgr = ScheduleManager(site, store, eng)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn", schedule_mgr=mgr))
    assert "day_round" not in mgr.current()["tours"]
    assert c.put("/api/schedule", json={"tours": {"day_round": {"every_seconds": 60, "active": [W]}}}
                 ).status_code == 422
    mgr.restore_defaults("t")
    assert tour(site, "day_round").active is None


def test_overrides_accumulate_and_restore_returns_yaml_and_pulls_due(stack):
    c, site, store, eng, mgr = stack
    orig = mgr.current()
    c.put("/api/schedule", json=wb(start="08:00"))
    c.put("/api/schedule", json=tb(every_seconds=600))
    c.put("/api/schedule", json=wb(start="09:00"))
    saved = store.get_setting(KEY)
    assert saved["windows"][W]["start"] == "09:00" and saved["tours"]["night_round"]["every_seconds"] == 600
    eng.next_due["night_round"] = time.time() + 5000
    assert c.post("/api/schedule/restore").status_code == 200
    assert mgr.current() == orig and store.get_setting(KEY) is None
    assert eng.next_due["night_round"] <= time.time() + 121           # back to 120 s pulled the round in


def test_audit_before_after_only_changed_and_chain_ok_and_noop_silent(stack):
    c, site, store, eng, mgr = stack
    cur = mgr.current()
    body = {"windows": cur["windows"], "tours": cur["tours"]}
    body["windows"][W] = {"start": "08:00", "end": "19:00", "days": cur["windows"][W]["days"]}
    assert c.put("/api/schedule", json=body).json() == {"changed": True}
    ev = store.audit_events({"schedule_changed"})
    assert len(ev) == 1 and list(ev[0]["data"]["after"]["windows"]) == [W] and ev[0]["data"]["after"]["tours"] == {}
    assert ev[0]["data"]["before"]["windows"][W]["start"] == "07:00"
    n = len(store.audit_events())
    assert c.put("/api/schedule", json=body).json() == {"changed": False}
    assert len(store.audit_events()) == n
    c.post("/api/schedule/restore")
    assert c.get("/api/audit").json()["integrity"]["ok"] is True
    assert len(json.dumps(ev[0]["data"])) < 4000


def test_shorter_interval_without_next_due_does_not_crash(stack):
    c, site, store, eng, mgr = stack
    eng.next_due.clear()
    assert c.put("/api/schedule", json=tb(every_seconds=30)).status_code == 200


def test_hammer_puts_restores_vs_engine_and_readers(stack):
    c, site, store, eng, mgr = stack
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                eng.clock.active_windows()
                for t in site.tours:
                    assert t.active                                  # never None/empty for scheduled tours
                    eng.tour_active(t)
                    assert 30 <= t.every_seconds <= 86400
            except BaseException as e:   # noqa: BLE001
                errors.append(e)

    def writer(i):
        for k in range(20):
            try:
                if k % 10 == 9:
                    mgr.restore_defaults(f"w{i}")
                else:
                    mgr.update(f"w{i}", {"windows": {W: {"start": f"0{k % 10}:00", "end": "19:00", "days": ["mon"]}},
                                          "tours": {"night_round": {"every_seconds": 30 + k + i,
                                                                    "active": ["after_hours"]}}})
            except BaseException as e:   # noqa: BLE001
                errors.append(e)

    for t in site.tours:
        eng.next_due[t.id] = 0
    eng.start()
    rs = [threading.Thread(target=reader) for _ in range(3)]
    ws = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in rs + ws:
        t.start()
    for t in ws:
        t.join()
    stop.set()
    for t in rs:
        t.join()
    eng.stop()
    assert not errors, errors[:3]
    assert eng._thread.is_alive() or eng._stop.is_set()
    assert store.verify_audit()["ok"]


def test_auth_admin_only_and_csrf(site, fake, tmp_path):
    store = Store(tmp_path / "r.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    auth = AuthService(store)
    a = TestClient(create_app(site, fake, store, eng, tmp_path / "sn", auth=auth))
    r = a.post("/api/auth/setup", json={"username": "david", "password": PW, "code": auth._setup_code})
    body = tb(every_seconds=90)
    assert a.put("/api/schedule", json=body).status_code == 403               # no CSRF header
    assert a.post("/api/schedule/restore").status_code == 403
    a.headers["X-VP-CSRF"] = r.json()["csrf"]
    for path in ("/api/schedule/", "/api//schedule", "/API/schedule"):
        assert TestClient(a.app).put(path, json=body).status_code in (401, 404, 405)
    assert a.put("/api/schedule", json=body).status_code == 200
    assert a.post("/api/schedule/restore").status_code == 200
    assert {e["actor"] for e in store.audit_events({"schedule_changed", "schedule_restored"})} == {"david"}


def test_main_takes_defaults_before_load_and_load_before_engine_start():
    src = (ROOT / "vpatrol" / "main.py").read_text()
    i_mgr, i_load = src.index("ScheduleManager(site, store, engine)"), src.index("sched.load_saved()")
    i_start = src.index("engine.start()")
    i_app = src.index("create_app(site, det, store, engine, snaps, lab, auth, sched, mailer, retention)")
    assert i_mgr < i_load < i_start < i_app


def test_editor_html_admin_only_and_escaped_and_js_parses(tmp_path):
    html = (ROOT / "vpatrol" / "api" / "static" / "index.html").read_text()
    assert re.search(r'class="[^"]*admin-only[^"]*" id="sched-edit"', html)
    assert 'data-w="${esc(name)}"' in html and 'data-t="${esc(t.id)}"' in html
    node = shutil.which("node") or "/opt/node22/bin/node"
    if not Path(node).exists():
        pytest.skip("no node")
    js = re.search(r"<script>(.*)</script>", html, re.S).group(1)
    f = tmp_path / "c.js"
    f.write_text(js)
    subprocess.run([node, "--check", str(f)], check=True)


def test_lab_get_shape_compatible(site, tmp_path):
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
    s = c.get("/api/schedule").json()
    assert {"site_time", "timezone", "simulated", "windows", "tours"} <= set(s)
    assert s["editable"] is False and s["customised"] is False
    assert c.put("/api/schedule", json=tb()).status_code == 403
