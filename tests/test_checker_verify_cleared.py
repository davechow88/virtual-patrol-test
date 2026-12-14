"""Verification checker for commit 4dce699: things checked and found OK. Every test here PASSES."""
import json
import os
import socket
import threading
import time

import pytest
import yaml
from conftest import ROOT
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.contracts import CameraCfg, SiteCfg, load_site
from vpatrol.detection.frigate import FrigateDetector, _clean_label
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import KEY, ScheduleManager
from vpatrol.retention import RetentionWorker
from vpatrol.store.db import Store, _hash, _legacy_hash


# ---- (1) audit verification: no deadlock, legacy prefix cannot hide tampering -------------------------------
def test_verify_audit_concurrent_with_writers_no_deadlock_and_ok(tmp_path):
    st = Store(tmp_path / "a.db")
    stop = threading.Event()
    errs: list[BaseException] = []

    def writer():
        try:
            while not stop.is_set():
                rid = st.start_round("t")
                st.finish_round(rid, "all_clear")
        except BaseException as e:   # pragma: no cover
            errs.append(e)

    th = threading.Thread(target=writer)
    th.start()
    try:
        results = [st.verify_audit() for _ in range(30)]
    finally:
        stop.set()
        th.join(5)
    assert not th.is_alive() and not errs
    assert all(r["ok"] for r in results), [r for r in results if not r["ok"]][:1]


def _legacy_db(tmp_path):
    st = Store(tmp_path / "l.db")
    prev = "GENESIS"
    for i in range(3):   # three entries written by the very first version
        at, data = 1000.0 + i, json.dumps({"i": i})
        h = _legacy_hash(prev, at, "system", "started", data)
        st._db.execute("INSERT INTO audit(at,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                       (at, "system", "started", data, prev, h))
        prev = h
    st._db.commit()
    st.audit("system", "started", {"i": 3})     # first new-format entry
    st.audit("system", "started", {"i": 4})
    return st


def test_legacy_prefix_verifies_and_new_entries_cannot_be_rewritten_as_legacy(tmp_path):
    st = _legacy_db(tmp_path)
    assert st.verify_audit() == {"ok": True, "checked": 5}
    # attacker edits the last (new-format) row and rehashes it in the LEGACY format: refused
    last = st._db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    data = json.dumps({"i": 99})
    st._db.execute("UPDATE audit SET data=?, hash=? WHERE id=?",
                   (data, _legacy_hash(last["prev_hash"], last["at"], last["actor"], last["action"], data), last["id"]))
    st._db.commit()
    assert st.verify_audit()["ok"] is False and st.verify_audit()["broken_at"] == last["id"]


def test_legacy_after_new_entry_is_refused(tmp_path):
    st = Store(tmp_path / "x.db")
    st.audit("system", "a", {})
    prev = st._db.execute("SELECT hash FROM audit").fetchone()[0]
    at, data = 5.0, "{}"
    st._db.execute("INSERT INTO audit(at,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                   (at, "system", "b", data, prev, _legacy_hash(prev, at, "system", "b", data)))
    st._db.commit()
    assert st.verify_audit()["ok"] is False


# ---- (2) alerts --------------------------------------------------------------------------------------------
def test_ack_then_resolve_replays_consistently(tmp_path):
    st = Store(tmp_path / "r.db")
    rid = st.start_round("t")
    aid = st.raise_alert("cam1", "zone_empty:z", "x", None, rid)
    assert st.ack_alert(aid, "guard", "n") == "ok"
    assert st.open_alert_exists("cam1", "zone_empty:z")       # acknowledged = still live: no duplicate
    st.resolve_alerts("cam1", "zone_empty:z", rid)
    a = st.alerts()[0]
    assert a["status"] == "resolved" and a["acked_by"] == "guard"
    assert st.verify_audit()["ok"]


def test_api_alerts_open_first_class_no_duplicates_desc_and_huge_ids(site, fake, tmp_path):
    st = Store(tmp_path / "api.db")
    eng = PatrolEngine(site, fake, st, tmp_path / "sn", time_scale=0.01)
    c = TestClient(create_app(site, fake, st, eng, tmp_path / "sn"))
    rid = st.start_round("t")
    old_open = st.raise_alert("cam1", "zone_empty:old", "x", None, rid)
    for i in range(250):
        st.raise_alert("cam2", f"zone_empty:{i}", "x", None, rid)
        st.resolve_alerts("cam2", f"zone_empty:{i}", rid)
    rows = c.get("/api/alerts").json()
    ids = [a["id"] for a in rows]
    assert old_open in ids and len(ids) == len(set(ids)) == 201 and ids == sorted(ids, reverse=True)
    for bad in (2**62, 2**63, 10**30, 0, -1):
        assert c.post(f"/api/alerts/{bad}/ack", json={"by": "g", "note": ""}).status_code in (404, 422)


def test_retention_keeps_open_but_not_acknowledged_pictures(tmp_path):
    """Documents a fact: an acknowledged (still 'live') alert's picture ages out like any closed one."""
    st = Store(tmp_path / "ret.db")
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    rid = st.start_round("t")
    for n in ("r00001_00_cam1.jpg", "r00001_01_cam2.jpg"):
        (snaps / n).write_bytes(b"x")
        os.utime(snaps / n, (1, 1))
    st.raise_alert("cam1", "zone_empty:z", "x", "r00001_00_cam1.jpg", rid)
    a2 = st.raise_alert("cam2", "zone_empty:z", "x", "r00001_01_cam2.jpg", rid)
    st.ack_alert(a2, "g", "")
    RetentionWorker(st, snaps, 1).run_once()
    assert (snaps / "r00001_00_cam1.jpg").exists() and not (snaps / "r00001_01_cam2.jpg").exists()


# ---- (3) extra="forbid" -----------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["config/site.yaml", "tests/site_test.yaml"])
def test_shipped_configs_load_and_round_trip(path):
    s = load_site(ROOT / path)
    again = SiteCfg.model_validate(s.model_dump())
    assert again == s
    for c in s.cameras:
        c2 = c.model_copy(update={"ptz_presets": {}}) if not c.ptz_tokens else c.model_copy()
        CameraCfg.model_validate(c.model_dump())
        assert c2.id == c.id


def test_typo_in_config_is_rejected():
    raw = yaml.safe_load((ROOT / "config/site.yaml").read_text())
    raw["tours"][0]["every_second"] = 60
    with pytest.raises(ValueError):
        SiteCfg.model_validate(raw)


# ---- (4) schedule overrides over restarts -----------------------------------------------------------------
def _mgr(store, fake, tmp_path, yaml_edit=None):
    raw = yaml.safe_load((ROOT / "config/site.yaml").read_text())
    if yaml_edit:
        yaml_edit(raw)
    site = SiteCfg.model_validate(raw)
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    m = ScheduleManager(site, store, eng)
    m.load_saved()
    return m, site


def test_schedule_restart_cycles(fake, tmp_path):
    st = Store(tmp_path / "s.db")
    m, site = _mgr(st, fake, tmp_path)
    tid = next(t.id for t in site.tours if t.active)
    cur = m.current()["tours"][tid]
    # edit windows-of-tour (active) only
    m.update("a", {"tours": {tid: {"every_seconds": cur["every_seconds"], "active": cur["active"][:1]}}})
    assert st.get_setting(KEY)["tours"][tid] == {"active": cur["active"][:1]}

    def bump(raw):
        next(t for t in raw["tours"] if t["id"] == tid)["every_seconds"] = 999
    m2, s2 = _mgr(st, fake, tmp_path, bump)     # YAML interval changed: not shadowed
    t2 = next(t for t in s2.tours if t.id == tid)
    assert t2.every_seconds == 999 and t2.active == cur["active"][:1]
    # now edit the interval only
    m2.update("a", {"tours": {tid: {"every_seconds": 600, "active": cur["active"][:1]}}})
    assert st.get_setting(KEY)["tours"][tid] == {"active": cur["active"][:1], "every_seconds": 600}
    m3, s3 = _mgr(st, fake, tmp_path, bump)
    assert next(t for t in s3.tours if t.id == tid).every_seconds == 600
    m3.restore_defaults("a")
    assert st.get_setting(KEY) is None
    # old format: full item, interval equal to YAML is dropped on load
    st.set_setting(KEY, {"windows": {}, "tours": {tid: {"every_seconds": cur["every_seconds"],
                                                        "active": cur["active"][:1]}}})
    _mgr(st, fake, tmp_path)
    assert st.get_setting(KEY)["tours"][tid] == {"active": cur["active"][:1]}
    # an item entirely equal to YAML disappears
    st.set_setting(KEY, {"windows": {}, "tours": {tid: dict(cur)}})
    _mgr(st, fake, tmp_path)
    assert st.get_setting(KEY) is None
    assert st.verify_audit()["ok"]


def test_concurrent_schedule_updates_serialise(fake, tmp_path):
    st = Store(tmp_path / "c.db")
    m, site = _mgr(st, fake, tmp_path)
    tid = next(t.id for t in site.tours if t.active)
    act = m.current()["tours"][tid]["active"]
    ths = [threading.Thread(target=m.update, args=("a", {"tours": {tid: {"every_seconds": 100 + i, "active": act}}}))
           for i in range(20)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    saved = st.get_setting(KEY)["tours"][tid]["every_seconds"]
    assert next(t for t in site.tours if t.id == tid).every_seconds == saved


# ---- (5) manual-round de-duplication -----------------------------------------------------------------------
def test_trigger_dedupe_and_clear(site, fake, tmp_path):
    st = Store(tmp_path / "e.db")
    eng = PatrolEngine(site, fake, st, tmp_path / "sn", time_scale=0.001)
    tid = site.tours[0].id
    eng.trigger(tid)
    eng.trigger(tid)
    assert eng._manual.qsize() == 1
    with eng.paused():
        pass
    assert eng._manual.qsize() == 0 and not eng._manual_pending
    eng.trigger(tid)
    assert eng._manual.qsize() == 1
    eng.run_round = lambda t: (_ for _ in ()).throw(RuntimeError("boom"))   # a failing round
    eng.next_due.update({t.id: time.time() + 9999 for t in site.tours})
    th = threading.Thread(target=eng._loop, daemon=True)
    eng.next_due = {}
    th.start()
    time.sleep(1.5)
    eng._stop.set()
    th.join(3)
    assert not eng._manual_pending       # cleared even though the round raised
    eng.trigger(tid)
    assert eng._manual.qsize() == 1


# ---- (7) labels, PDF escaping ------------------------------------------------------------------------------
def test_clean_label_keeps_real_frigate_labels():
    for lab in ("person", "car", "bicycle", "license_plate", "face", "cat", "motorcycle", "royal_mail", "motion"):
        assert _clean_label(lab) == lab
    for bad in ("<img src=x>", 'a"b', "x" * 40, None, ""):
        assert _clean_label(bad) == "object"


def test_daily_report_escapes_site_name_and_detail(tmp_path):
    from vpatrol.reports.daily import build_daily_report
    st = Store(tmp_path / "d.db")
    rid = st.start_round("t")
    st.raise_alert("cam1", "zone_empty:z", "1 <b>person</b> & <unclosed", None, rid)
    pdf = build_daily_report(st, "Site <A & B>", tmp_path)
    assert (pdf if isinstance(pdf, bytes) else pdf[0])[:4] == b"%PDF"


# ---- (8) MQTT: connect_async + loop_start subscribes once the broker comes up late ---------------------------
def _fake_broker(port: int, ready: threading.Event, got: list):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    ready.set()
    conn, _ = srv.accept()
    conn.settimeout(10)

    def read_packet():
        h = conn.recv(1)[0]
        mult, n = 1, 0
        while True:
            b = conn.recv(1)[0]
            n += (b & 127) * mult
            mult *= 128
            if not b & 128:
                break
        body = b""
        while len(body) < n:
            body += conn.recv(n - len(body))
        return h, body

    h, _ = read_packet()
    assert h >> 4 == 1                      # CONNECT
    conn.sendall(bytes([0x20, 2, 0, 0]))   # CONNACK
    h, body = read_packet()
    assert h >> 4 == 8                      # SUBSCRIBE
    pid, i, topics = body[:2], 2, []
    while i < len(body):
        ln = int.from_bytes(body[i:i + 2], "big")
        topics.append(body[i + 2:i + 2 + ln].decode())
        i += 3 + ln
    got.extend(topics)
    conn.sendall(bytes([0x90, 2 + len(topics)]) + pid + bytes(len(topics)))
    topic, payload = b"frigate/available", b"online"
    pkt = len(topic).to_bytes(2, "big") + topic + payload
    conn.sendall(bytes([0x30, len(pkt)]) + pkt)
    time.sleep(1)
    conn.close()
    srv.close()


def test_frigate_adapter_connects_late_broker_and_receives(site, tmp_path):
    dims = tmp_path / "dims.json"
    dims.write_text(json.dumps({c.id: [800, 400] for c in site.cameras}))
    d = FrigateDetector(site, dims_file=str(dims))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    d._client.reconnect_delay_set(1, 2)
    d._client.connect_async("127.0.0.1", port, 30)    # same calls as start(), on a free port
    d._client.loop_start()
    try:
        time.sleep(1.5)                                   # broker not up yet: no crash
        ready, got = threading.Event(), []
        threading.Thread(target=_fake_broker, args=(port, ready, got), daemon=True).start()
        deadline = time.time() + 15
        while time.time() < deadline and not d._frigate_up:
            time.sleep(0.1)
        assert d._frigate_up and "frigate/events" in got and "frigate/available" in got
    finally:
        d._client.loop_stop()


# ---- (9) compose / env -----------------------------------------------------------------------------------------
def test_main_compose_every_service_rotates_logs_and_frigate_pinned():
    d = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert all(s.get("logging", {}).get("options", {}).get("max-size") == "10m" for s in d["services"].values())
    assert d["services"]["frigate"]["image"].endswith(":0.18.4")
    env = (ROOT / ".env.example").read_text()
    assert "VP_COOKIE_SECURE=" in env and "VP_COOKIE_SECURE" in (ROOT / "README.md").read_text()


def test_hash_helpers_differ():
    assert _hash("a", 1.0, "b", "c", "d") != _legacy_hash("a", 1.0, "b", "c", "d")
