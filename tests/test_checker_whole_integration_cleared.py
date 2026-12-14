"""Checker 1 (whole codebase: interactions and lifecycle). Attacks tried that the code handles. All PASS.
Everything is offline and uses tmp_path."""
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from conftest import person
from fastapi.testclient import TestClient

from vpatrol import main as vmain
from vpatrol.api.app import create_app
from vpatrol.describe.worker import DescribeWorker
from vpatrol.lab.api import LabContext
from vpatrol.lab.scenarios import ScenarioRunner
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import ScheduleManager
from vpatrol.reports.mailer import KEY as REPORT_KEY
from vpatrol.reports.mailer import ReportMailer
from vpatrol.retention import RetentionWorker
from vpatrol.store.db import Store, _hash

# ---- upgrade from the 8fa6e79 / cb9d619-era schema (before site_time, description, users, settings) --------
V2_SCHEMA = """
CREATE TABLE rounds(id INTEGER PRIMARY KEY, tour TEXT, started_at REAL, finished_at REAL, status TEXT);
CREATE TABLE checkpoints(id INTEGER PRIMARY KEY, round_id INTEGER, seq INTEGER, camera TEXT, preset TEXT,
  started_at REAL, finished_at REAL, passed INTEGER, results TEXT, snapshot TEXT);
CREATE TABLE alerts(id INTEGER PRIMARY KEY, created_at REAL, camera TEXT, check_name TEXT, detail TEXT,
  snapshot TEXT, round_id INTEGER, status TEXT, acked_at REAL, acked_by TEXT, note TEXT);
CREATE TABLE audit(id INTEGER PRIMARY KEY, at REAL, actor TEXT, action TEXT, data TEXT, prev_hash TEXT, hash TEXT);
"""


def _write_v2_db(path):
    now = time.time()
    res = [{"check": "zone_empty:lobby_floor", "passed": False, "detail": "1 person"}]
    db = sqlite3.connect(path)
    db.executescript(V2_SCHEMA)
    db.execute("INSERT INTO rounds VALUES(1,'night_round',?,?,'exceptions')", (now - 600, now - 590))
    db.execute("INSERT INTO rounds VALUES(2,'night_round',?,NULL,'running')", (now - 100,))   # killed mid-round
    db.execute("INSERT INTO checkpoints VALUES(1,1,0,'cam1',NULL,?,?,0,?,'r00001_00_cam1.jpg')",
               (now - 600, now - 596, json.dumps(res)))
    db.execute("INSERT INTO alerts VALUES(1,?,'cam1','zone_empty:lobby_floor','1 person','r00001_00_cam1.jpg',1,"
               "'acknowledged',?,'op','seen')", (now - 595, now - 500))
    db.execute("INSERT INTO alerts VALUES(2,?,'cam2','camera_online','offline',NULL,1,'open',NULL,NULL,NULL)",
               (now - 595,))
    prev = "GENESIS"
    for at, actor, action, data in [
            (now - 700, "system", "started", {"detector": "lite", "site": "S"}),
            (now - 600, "patrol", "round_started", {"round": 1, "tour": "night_round"}),
            (now - 596, "patrol", "checkpoint", {"round": 1, "seq": 0, "camera": "cam1", "preset": None,
                                                 "passed": False, "snapshot": "r00001_00_cam1.jpg", "results": res}),
            (now - 595, "patrol", "alert_raised", {"alert": 1, "camera": "cam1", "check": "zone_empty:lobby_floor",
                                                   "detail": "1 person", "snapshot": "r00001_00_cam1.jpg",
                                                   "round": 1}),
            (now - 595, "patrol", "alert_raised", {"alert": 2, "camera": "cam2", "check": "camera_online",
                                                   "detail": "offline", "snapshot": None, "round": 1}),
            (now - 590, "patrol", "round_finished", {"round": 1, "status": "exceptions"}),
            (now - 500, "op", "alert_acknowledged", {"alert": 1, "note": "seen"}),
            (now - 100, "patrol", "round_started", {"round": 2, "tour": "night_round"})]:
        payload = json.dumps(data, sort_keys=True)
        h = _hash(prev, at, actor, action, payload)
        db.execute("INSERT INTO audit(at,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                   (at, actor, action, payload, prev, h))
        prev = h
    db.commit()
    db.close()


def test_upgrade_from_pre_users_schema_keeps_data_and_console_works(site, fake, tmp_path):
    p = tmp_path / "patrol.db"
    _write_v2_db(p)
    store = Store(p)
    assert store.verify_audit()["ok"]
    assert {r["id"]: r["status"] for r in store.rounds()} == {1: "exceptions", 2: "interrupted"}
    assert [a["id"] for a in store.alerts("open")] == [2] and store.alerts()[0]["description"] is None
    assert store.user_count() == 0 and store.get_setting("x") is None
    store.set_setting("x", {"a": 1})
    assert store.get_setting("x") == {"a": 1}
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    c = TestClient(create_app(site, fake, store, eng, snaps))
    for url in ["/api/status", "/api/alerts", "/api/rounds", "/api/schedule", "/api/references"]:
        assert c.get(url).status_code == 200, url
    assert c.get("/api/audit").json()["integrity"]["ok"]
    assert c.get("/api/reports/daily.pdf").content[:4] == b"%PDF"     # snapshot file missing: still a PDF
    assert c.post("/api/alerts/2/ack", json={"by": "op2", "note": "fixed"}).status_code == 200
    eng.run_round(site.tours[0])                                       # new rounds after the upgrade
    assert store.verify_audit()["ok"]
    Store(p)                                                           # second restart: nothing re-migrated
    assert Store(p).verify_audit()["ok"]


# ---- concurrency on the store -------------------------------------------------------------------------
def test_concurrent_audit_writers_never_fork_the_chain(tmp_path):
    s = Store(tmp_path / "p.db")

    def w(i):
        for k in range(40):
            s.audit(f"t{i}", "x", {"k": k})
    ts = [threading.Thread(target=w, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    rows = sqlite3.connect(tmp_path / "p.db").execute("SELECT prev_hash FROM audit").fetchall()
    assert len(rows) == 320 and len({r[0] for r in rows}) == 320
    assert s.verify_audit() == {"ok": True, "checked": 320}


def test_concurrent_acks_on_one_alert_exactly_one_wins(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    aid = store.raise_alert("cam1", "camera_online", "offline", None, 1)
    c = TestClient(create_app(site, fake, store, eng, snaps))
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda i: c.post(f"/api/alerts/{aid}/ack", json={"by": f"op{i}"}).status_code,
                            range(16)))
    assert sorted(codes) == [200] + [409] * 15
    assert [e["action"] for e in store.audit_events({"alert_acknowledged"})] == ["alert_acknowledged"]
    assert store.verify_audit()["ok"]


def test_lab_pause_during_a_running_round_neither_deadlocks_nor_leaks_data(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=1.0)   # round takes ~20 s
    t = threading.Thread(target=eng.run_round, args=(site.tours[0],), daemon=True)
    t.start()
    time.sleep(0.5)
    t0 = time.time()
    with eng.paused():
        store.reset()
    assert time.time() - t0 < 5
    t.join(5)
    assert not t.is_alive()
    assert store.rounds() == [] and store.verify_audit()["ok"]       # nothing from the old round after the wipe


def test_schedule_edit_while_a_round_runs(fake, tmp_path):
    from conftest import ROOT

    from vpatrol.contracts import load_site
    site = load_site(ROOT / "config" / "site.yaml")
    store = Store(tmp_path / "p.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=0.05)
    sched = ScheduleManager(site, store, eng)
    t = threading.Thread(target=eng.run_round, args=(site.tours[0],))
    t.start()
    for _ in range(5):
        sched.update("admin1", {"windows": {"late_night": {"start": "22:00", "end": "05:00", "days": ["mon"]}}})
        sched.restore_defaults("admin1")
    t.join(30)
    assert store.rounds()[0]["status"] in ("all_clear", "exceptions") and store.verify_audit()["ok"]


# ---- restart / lifecycle ------------------------------------------------------------------------------
def test_restart_mid_round_marks_interrupted_and_schedule_resumes(site, fake, tmp_path):
    p = tmp_path / "p.db"
    s1 = Store(p)
    s1.start_round("night_round", "Mon 02:00")
    s1._db.close()                                    # process killed
    s2 = Store(p)
    assert s2.rounds()[0]["status"] == "interrupted" and s2.verify_audit()["ok"]
    eng = PatrolEngine(site, fake, s2, tmp_path / "snaps", time_scale=0.01)
    eng.start()
    try:
        time.sleep(1.2)
        assert eng.next_due and all(d > time.time() for d in eng.next_due.values())
    finally:
        eng.stop()


def test_report_mailer_restart_does_not_resend_and_simulated_clock_never_sends(site, tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    store = Store(tmp_path / "p.db")
    sent = []
    monkeypatch.setattr(ReportMailer, "_send", lambda self, what, actor: sent.append(what) or True)
    now = datetime(2026, 12, 14, 8, 0, tzinfo=ZoneInfo("Asia/Singapore"))
    m1 = ReportMailer(None, ["a@example.com"], "07:00", store, None, "S", tmp_path, "Asia/Singapore")
    assert m1.tick(now, simulated=True) is False
    assert m1.tick(now, simulated=False) is True and store.get_setting(REPORT_KEY) == "2026-12-14"
    m2 = ReportMailer(None, ["a@example.com"], "07:00", store, None, "S", tmp_path, "Asia/Singapore")  # restart
    assert m2.tick(now.replace(hour=9), simulated=False) is False
    assert sent == ["scheduled"]


def test_retention_after_restart_keeps_open_alert_pictures_only(tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    store = Store(tmp_path / "p.db")
    old = time.time() - 40 * 86400
    for n in ("r00001_00_cam1.jpg", "r00001_01_cam2.jpg", "r00002_00_cam1.jpg"):
        (snaps / n).write_bytes(b"x")
        os.utime(snaps / n, (old, old))
    store.raise_alert("cam1", "c", "d", "r00001_00_cam1.jpg", 1)                       # still open
    a = store.raise_alert("cam2", "c", "d", "r00001_01_cam2.jpg", 1)
    store.ack_alert(a, "op", "")
    store = Store(tmp_path / "p.db")                                                   # restart
    RetentionWorker(store, snaps, 30).run_once()
    assert sorted(p.name for p in snaps.iterdir()) == ["r00001_00_cam1.jpg"]
    assert store.verify_audit()["ok"]


# ---- lab mode never enables an outbound feature ---------------------------------------------------------
def test_lab_mode_ignores_every_outbound_setting(site, fake, tmp_path, monkeypatch):
    for k, v in {"VP_TELEGRAM_TOKEN": "123:abc", "VP_TELEGRAM_CHATS": "1", "VP_SMTP_HOST": "mail.example.com",
                 "VP_SMTP_FROM": "a@example.com", "VP_EMAIL_ALERTS_TO": "b@example.com",
                 "VP_EMAIL_REPORT_TO": "b@example.com", "VP_DESCRIBER": "ollama"}.items():
        monkeypatch.setenv(k, v)
    store = Store(tmp_path / "p.db")
    n = vmain.make_notifier(store, lab_mode=True)
    assert not n.configured
    assert vmain.make_describer(True) is None
    assert vmain.make_report_mailer(True, store, None, site, tmp_path) is None
    from vpatrol.auth.service import AuthService
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=0.01)
    try:
        create_app(site, fake, store, eng, tmp_path / "snaps", lab=LabContext("x" * 20, ScenarioRunner(store)),
                   auth=AuthService(store))
        raise AssertionError("lab + logins accepted")
    except ValueError:
        pass


# ---- API robustness and the fields index.html reads -------------------------------------------------------
def test_odd_requests_are_rejected_cleanly(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    c = TestClient(create_app(site, fake, store, eng, snaps))
    for url in ["/api/rounds?limit=-1", "/api/rounds?limit=0", "/api/rounds?limit=99999999999",
                "/api/audit?limit=-5", "/api/reports/daily.pdf?hours=nan", "/api/reports/daily.pdf?hours=-1"]:
        assert c.get(url).status_code == 422, url
    assert c.put("/api/schedule", json=[1, 2]).status_code == 422
    assert c.put("/api/schedule", content=b"{" * 5000, headers={"content-type": "application/json"}).status_code == 422
    assert c.post("/api/alerts/1/ack", json={"by": "x", "note": "n" * 501}).status_code == 422
    assert c.get("/api/alerts?status=%00weird").json() == []
    assert c.post("/api/clock", json={"simulate": "24:00"}).status_code == 422
    assert store.verify_audit()["ok"]


class _Desc:
    def describe(self, snapshot, context):
        return "x"


def test_console_js_fields_are_all_returned(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    eng.describe_worker = DescribeWorker(_Desc(), store)
    fake.dets["cam1"] = [person(0.4, 0.5, 0.5, 0.9)]
    eng.run_round(site.tours[0])
    mailer = ReportMailer(None, ["a@example.com"], "07:00", store, eng.clock, "S", snaps, "Asia/Singapore")
    c = TestClient(create_app(site, fake, store, eng, snaps, mailer=mailer,
                              retention=RetentionWorker(store, snaps, 30)))
    s = c.get("/api/status").json()
    assert {"site", "tours", "cameras", "current"} <= s.keys()
    assert {"id", "name", "online", "objects", "real", "ptz"} <= s["cameras"][0].keys()
    a = c.get("/api/alerts").json()[0]
    assert {"id", "status", "camera", "check_name", "created_at", "detail", "description", "snapshot",
            "acked_by", "acked_at", "note"} <= a.keys()
    r = c.get("/api/rounds?limit=8").json()[0]
    assert {"id", "tour", "site_time", "status", "started_at", "checkpoints"} <= r.keys()
    cp = r["checkpoints"][0]
    assert {"passed", "results", "snapshot", "camera", "preset"} <= cp.keys()
    assert {"skipped", "passed", "detail"} <= cp["results"][0].keys()
    assert {"ok", "checked"} <= c.get("/api/audit?limit=1").json()["integrity"].keys()
    sc = c.get("/api/schedule").json()
    assert {"editable", "simulated", "site_time", "timezone", "windows", "tours"} <= sc.keys()
    assert {"id", "name", "every_seconds", "active_windows", "running_now", "next_round_in_s",
            "checkpoints"} <= sc["tours"][0].keys()
    ref_keys = {"name", "captured_at", "camera", "preset", "description"}
    assert all(ref_keys <= x.keys() for x in c.get("/api/references").json())
    assert {"configured", "channel", "recipients", "last"} <= c.get("/api/notifications").json().keys()
    assert {"configured", "at", "recipients", "last"} <= c.get("/api/reports/email").json().keys()
    assert {"enabled", "model", "queued", "failed"} <= c.get("/api/describer").json().keys()
    assert {"setting_error", "enabled", "days", "last_error"} <= c.get("/api/retention").json().keys()
