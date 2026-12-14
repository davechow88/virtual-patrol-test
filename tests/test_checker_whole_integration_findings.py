"""Checker 1 (whole codebase: interactions and lifecycle). Each test FAILS on the current code and passes once
the bug it names is fixed. Everything is offline and uses tmp_path."""
import hashlib
import json
import sqlite3
import threading
import time

import pytest
import yaml
from conftest import ROOT, person
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vpatrol.api.app import create_app
from vpatrol.contracts import SiteCfg, load_site
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import ScheduleManager
from vpatrol.store.db import Store


class RecordingNotifier:
    configured = True

    def __init__(self):
        self.notices = []

    def submit(self, n):
        self.notices.append(n)

    def status(self):
        return {"configured": True, "channel": "test", "recipients": 1, "sent": 0, "failed": 0, "last": None}


# ---------------------------------------------------------------------------------------------------------
# 1. verify_audit reads the audit rows and the tables under two separate lock acquisitions. Anything the
#    patrol writes in between (a round starting) makes the replay disagree with the tables, so the console
#    ("AUDIT LOG BROKEN", polled every 3 s) and the daily PDF report a tampered log while nothing was tampered.
# ---------------------------------------------------------------------------------------------------------
def test_verify_audit_is_not_fooled_by_a_round_written_during_the_check(tmp_path):
    s = Store(tmp_path / "p.db")
    rid = s.start_round("t")
    s.finish_round(rid, "all_clear")
    assert s.verify_audit()["ok"]
    orig = s._replay_matches_tables

    def interleaved(rows, tables=None):
        # the patrol thread gets the store lock between the two phases of verify_audit
        t = threading.Thread(target=lambda: s.start_round("t"))
        t.start()
        t.join(0.5)   # builder note: with the fix the writer must WAIT for the check (it holds the lock), so
        #               joining forever would deadlock the test itself; the check must still come out clean
        pending.append(t)
        return orig(rows, tables)

    pending: list[threading.Thread] = []
    s._replay_matches_tables = interleaved
    r = s.verify_audit()
    for t in pending:
        t.join(5)
    assert r["ok"], f"honest log reported as tampered: {r}"


def test_verify_audit_under_concurrent_patrol_writes_threaded(tmp_path):
    """Same bug without any patching: a writer thread doing rounds while the console verifies."""
    s = Store(tmp_path / "p.db")
    for i in range(1500):     # a few days of entries makes the window between the two phases wide
        s.audit("x", "filler", {"i": i})
    stop = threading.Event()

    def writer():
        while not stop.is_set():
            s.finish_round(s.start_round("t"), "all_clear")

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    try:
        results = [s.verify_audit() for _ in range(10)]
    finally:
        stop.set()
        t.join(5)
    bad = [r for r in results if not r["ok"]]
    assert not bad, f"{len(bad)}/10 checks reported a tampered log while the patrol was just writing: {bad[0]}"


# ---------------------------------------------------------------------------------------------------------
# 2. GET /api/alerts always returns only the newest 200 alerts (no limit parameter, no 'open first'). An older
#    still-OPEN alert drops out of the console entirely (cannot be seen or acknowledged), while /api/status
#    still counts it as open.
# ---------------------------------------------------------------------------------------------------------
def test_old_open_alert_is_still_shown_after_many_newer_closed_alerts(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    old = store.raise_alert("cam2", "zone_empty:driveway", "person in driveway", None, 1)
    for i in range(200):
        aid = store.raise_alert("cam1", f"check{i}", "x", None, 1)
        store.ack_alert(aid, "olivia", "seen")
    c = TestClient(create_app(site, fake, store, eng, snaps))
    assert c.get("/api/status").json()["open_alerts"] == 1
    listed = c.get("/api/alerts").json()      # exactly what index.html fetches
    assert any(a["id"] == old for a in listed), "open alert is invisible in the console (cannot be acknowledged)"


# ---------------------------------------------------------------------------------------------------------
# 3. Acknowledging an alert whose condition persists does not stick: the very next round raises a NEW open
#    alert and sends a NEW phone/email notice (open_alert_exists only looks at status 'open'). Each acknowledge
#    of a parked car / offline camera buys one round (2 min) of quiet, then a fresh alert + message. Measured:
#    1 acknowledge + 3 more rounds = 2 alerts and 2 notifications. (Low; may be a design question.)
# ---------------------------------------------------------------------------------------------------------
def test_acknowledged_but_still_failing_check_does_not_realert_every_round(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    notifier = RecordingNotifier()
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=0.01, notifier=notifier)
    fake.dets["cam1"] = [person(0.4, 0.5, 0.5, 0.9)]
    eng.run_round(site.tours[0])
    (a,) = store.alerts("open")
    assert store.ack_alert(a["id"], "olivia", "known, contractor working late") == "ok"
    for _ in range(3):                    # same person, same place, three more rounds
        eng.run_round(site.tours[0])
    lobby = [x for x in store.alerts() if x["camera"] == "cam1"]
    assert len(lobby) == 1, f"{len(lobby)} alerts for one unchanged condition: the acknowledge did not stick"
    assert len(notifier.notices) == 1, f"{len(notifier.notices)} notifications sent for one unchanged condition"


# ---------------------------------------------------------------------------------------------------------
# 4. Upgrade from the very first version (5fdef41): its audit hash was sha256("prev|at|actor|action|data").
#    8fa6e79 changed the encoding without migrating, so an old database reads "AUDIT LOG BROKEN" at entry 1
#    forever (README: "the old database is migrated automatically"). Because verify stops at the first break,
#    any real tampering added later can no longer be told apart.
# ---------------------------------------------------------------------------------------------------------
V1_SCHEMA = """
CREATE TABLE rounds(id INTEGER PRIMARY KEY, tour TEXT, started_at REAL, finished_at REAL, status TEXT);
CREATE TABLE checkpoints(id INTEGER PRIMARY KEY, round_id INTEGER, seq INTEGER, camera TEXT, preset TEXT,
  started_at REAL, finished_at REAL, passed INTEGER, results TEXT, snapshot TEXT);
CREATE TABLE alerts(id INTEGER PRIMARY KEY, created_at REAL, camera TEXT, check_name TEXT, detail TEXT,
  snapshot TEXT, round_id INTEGER, status TEXT, acked_at REAL, acked_by TEXT, note TEXT);
CREATE TABLE audit(id INTEGER PRIMARY KEY, at REAL, actor TEXT, action TEXT, data TEXT, prev_hash TEXT, hash TEXT);
"""


def _v1_hash(prev, at, actor, action, data):   # git show 5fdef41:vpatrol/store/db.py
    return hashlib.sha256(f"{prev}|{at:.6f}|{actor}|{action}|{data}".encode()).hexdigest()


def _write_v1_db(path):
    db = sqlite3.connect(path)
    db.executescript(V1_SCHEMA)
    db.execute("INSERT INTO rounds VALUES(1,'night_round',100.0,110.0,'all_clear')")
    prev = "GENESIS"
    for at, actor, action, data in [(99.0, "system", "started", {"detector": "lite", "site": "S"}),
                                    (100.0, "patrol", "round_started", {"round": 1, "tour": "night_round"}),
                                    (110.0, "patrol", "round_finished", {"round": 1, "status": "all_clear"})]:
        payload = json.dumps(data, sort_keys=True)
        h = _v1_hash(prev, at, actor, action, payload)
        db.execute("INSERT INTO audit(at,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                   (at, actor, action, payload, prev, h))
        prev = h
    db.commit()
    db.close()


def test_database_from_first_version_still_verifies_after_upgrade(tmp_path):
    p = tmp_path / "patrol.db"
    _write_v1_db(p)
    s = Store(p)
    assert [r["status"] for r in s.rounds()] == ["all_clear"]       # the data itself survives
    r = s.verify_audit()
    assert r["ok"], f"untouched first-version database reported as tampered after upgrade: {r}"


# ---------------------------------------------------------------------------------------------------------
# 5. site.yaml typos are silently ignored for tours, checkpoints, cameras and the top level (only windows,
#    rules and references forbid unknown keys). `activ:` instead of `active:` makes a night-only tour run
#    24/7; `dwell_second:` silently uses 4 s; `time_zone:` silently uses Asia/Singapore.
# ---------------------------------------------------------------------------------------------------------
def _demo_cfg():
    return yaml.safe_load((ROOT / "config" / "site.yaml").read_text())


@pytest.mark.parametrize("typo", ["tour_activ", "checkpoint_dwell", "top_timezone", "camera_ptz"])
def test_site_yaml_typos_fail_at_start(typo):
    cfg = _demo_cfg()
    if typo == "tour_activ":
        cfg["tours"][0]["activ"] = cfg["tours"][0].pop("active")
    elif typo == "checkpoint_dwell":
        cp = cfg["tours"][0]["checkpoints"][3]
        cp["dwell_second"] = cp.pop("dwell_seconds")
    elif typo == "top_timezone":
        cfg["time_zone"] = cfg.pop("timezone")
    else:
        cfg["cameras"][3]["ptz_token"] = cfg["cameras"][3].pop("ptz_tokens")
    with pytest.raises(ValidationError):
        SiteCfg.model_validate(cfg)


def test_tour_with_misspelt_active_would_patrol_around_the_clock():
    """Shows the consequence of the typo above: the tour is treated as always active."""
    cfg = _demo_cfg()
    cfg["tours"][0]["activ"] = cfg["tours"][0].pop("active")
    try:
        site = SiteCfg.model_validate(cfg)
    except ValidationError:
        return   # fixed: rejected at load
    assert site.tours[0].active is not None, "night-only tour silently became a 24/7 tour"


# ---------------------------------------------------------------------------------------------------------
# 6. Saved console schedule vs an updated site.yaml: the editor saves the WHOLE tour item (interval and
#    windows) even when only the windows were changed. After the integrator changes every_seconds in the YAML
#    and restarts, the stale interval saved in the database silently wins over the new YAML value.
# ---------------------------------------------------------------------------------------------------------
def test_yaml_interval_change_survives_an_unrelated_console_edit(fake, tmp_path):
    cfg_path = ROOT / "config" / "site.yaml"
    store = Store(tmp_path / "p.db")
    site1 = load_site(cfg_path)
    eng1 = PatrolEngine(site1, fake, store, tmp_path / "snaps", time_scale=0.01)
    ScheduleManager(site1, store, eng1).update("admin1", {"tours": {"night_round": {
        "every_seconds": 120, "active": ["after_hours"]}}})          # admin only changed the windows
    # integrator edits config/site.yaml: night_round every 60 s; restart
    site2 = load_site(cfg_path)
    site2.tours[0].every_seconds = 60
    eng2 = PatrolEngine(site2, fake, store, tmp_path / "snaps", time_scale=0.01)
    ScheduleManager(site2, store, eng2).load_saved()
    assert site2.tours[0].active == ["after_hours"]
    assert site2.tours[0].every_seconds == 60, "new YAML interval silently replaced by a value nobody edited"


# ---------------------------------------------------------------------------------------------------------
# 7. Describer backlog is in memory only: alerts raised just before a restart (or dropped from a full queue)
#    are never described; nothing re-queues alerts with a snapshot and no description at start.
# ---------------------------------------------------------------------------------------------------------
class EchoDescriber:
    def describe(self, snapshot, context):
        return "a person near the door"


def test_alert_waiting_for_a_description_is_described_after_restart(site, fake, tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    (snaps / "r00001_00_cam1.jpg").write_bytes(b"\xff\xd8 not really a jpeg")
    store = Store(tmp_path / "p.db")
    aid = store.raise_alert("cam1", "zone_empty:lobby_floor", "person", "r00001_00_cam1.jpg", 1)
    # --- restart: new engine with the describer switched on
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01, describer=EchoDescriber())
    eng.start()
    try:
        end = time.time() + 2.5
        while time.time() < end and store.alerts()[0]["description"] is None:
            time.sleep(0.1)
    finally:
        eng.stop()
    a = [x for x in store.alerts() if x["id"] == aid][0]
    assert a["description"] is not None, "alert queued for a description before the restart is never described"


# ---------------------------------------------------------------------------------------------------------
# 8. "Run now" has no de-duplication or bound: every click queues another full round, and while the manual
#    queue is non-empty the scheduler never looks at due tours (the loop `continue`s). 30 clicks = 30
#    back-to-back rounds of the same tour before any scheduled tour runs again.
# ---------------------------------------------------------------------------------------------------------
def test_repeated_run_now_does_not_queue_duplicate_rounds(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    c = TestClient(create_app(site, fake, store, eng, snaps))
    for _ in range(30):
        assert c.post("/api/tours/night_round/run").status_code == 200
    assert eng._manual.qsize() <= len(site.tours), f"{eng._manual.qsize()} identical rounds queued"


# ---------------------------------------------------------------------------------------------------------
# 9. An alert id larger than SQLite's 64-bit integer crashes the ack route with an unhandled OverflowError
#    (HTTP 500) instead of 404/422. Any signed-in operator can trigger it.
# ---------------------------------------------------------------------------------------------------------
def test_ack_with_huge_alert_id_is_a_clean_error_not_500(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    c = TestClient(create_app(site, fake, store, eng, snaps), raise_server_exceptions=False)
    code = c.post("/api/alerts/99999999999999999999/ack", json={"by": "op"}).status_code
    assert code in (404, 422), f"got HTTP {code}"
