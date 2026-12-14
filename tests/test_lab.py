"""Lab mode: scenarios, scripted detector, camera feed, token, fast-forward clock, reset, checks."""
from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.contracts import Detection
from vpatrol.detection.scripted import ScriptedDetector, check_feed_url
from vpatrol.lab.api import LabConfigError, LabContext, context_from_env
from vpatrol.lab.camera_feed import make_server
from vpatrol.lab.scenarios import SCENARIOS, ScenarioDef, ScenarioRunner, ScenarioRunning
from vpatrol.main import make_notifier
from vpatrol.patrol import clock as clock_mod
from vpatrol.patrol.clock import SiteClock
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
STILLS = ROOT / "lab" / "stills"
TOKEN = "t" * 24


@pytest.fixture
def lab(site, tmp_path):
    store = Store(tmp_path / "l.db")
    runner = ScenarioRunner(store)
    det = ScriptedDetector(site, runner, stills_dir=STILLS)
    det.start()
    eng = PatrolEngine(site, det, store, tmp_path / "snaps", time_scale=0.0)
    ctx = LabContext(TOKEN, runner)
    client = TestClient(create_app(site, det, store, eng, tmp_path / "snaps", ctx), headers={"X-Lab-Token": TOKEN})
    store.audit("lab", "lab_started", {"detector": "scripted"})
    return client, eng, store, runner, det, tmp_path


# ---- scenarios -------------------------------------------------------------------------------
def test_scenario_start_conflict_unknown_and_clear(lab):
    c, _, store, runner, _, _ = lab
    assert c.post("/api/lab/scenarios/nope").status_code == 404
    assert c.post("/api/lab/scenarios/person_at_gate").status_code == 200
    r = c.post("/api/lab/scenarios/camera_offline")
    assert r.status_code == 409 and "person_at_gate" in r.json()["detail"]
    assert c.get("/api/lab/scenarios").json()["running"]["name"] == "person_at_gate"
    assert c.post("/api/lab/scenarios/clear").status_code == 200   # the way to stop one early
    assert c.get("/api/lab/scenarios").json()["running"] is None
    assert c.post("/api/lab/scenarios/camera_offline").status_code == 200
    actions = [e["action"] for e in store.audit_events()]
    assert actions.count("scenario_started") == 3 and "scenario_ended" in actions


def test_two_starts_at_once_only_one_wins(lab):
    c, _, _, runner, _, _ = lab
    results = []

    def go():
        try:
            runner.start("person_at_gate")
            results.append("ok")
        except ScenarioRunning:
            results.append("busy")
    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results.count("ok") == 1 and results.count("busy") == 11


def test_scenario_stops_itself(tmp_path):
    store = Store(tmp_path / "s.db")
    short = ScenarioDef("blip", "short", 0.1)
    runner = ScenarioRunner(store, {"blip": short})
    runner.start("blip")
    assert runner.active() is short
    time.sleep(0.25)
    assert runner.active() is None
    assert [e["data"]["reason"] for e in store.audit_events({"scenario_ended"})] == ["finished"]


def test_duration_bounds(lab):
    c, *_ = lab
    assert c.post("/api/lab/scenarios/person_at_gate", json={"duration_s": 1}).status_code == 422
    assert c.post("/api/lab/scenarios/person_at_gate", json={"duration_s": 99999}).status_code == 422
    assert c.post("/api/lab/scenarios/person_at_gate", json={"duration_s": 30}).status_code == 200


# ---- scripted detector -----------------------------------------------------------------------
def test_scripted_detector_follows_scenarios(lab):
    _, _, _, runner, det, _ = lab
    assert all(det.state(c).online and not det.state(c).detections for c in ("cam1", "cam2", "cam3", "cam4"))
    assert det.frame("cam2") is not None
    runner.start("person_at_gate")
    d = det.state("cam2").detections
    assert [x.label for x in d] == ["person"] and not det.state("cam1").detections
    runner.start("clear")
    runner.start("camera_offline")
    assert not det.state("cam1").online and det.frame("cam1") is None and det.state("cam2").online
    runner.start("clear")
    assert det.state("cam1").online and det.frame("cam1") is not None


def test_person_at_gate_is_inside_the_driveway_zone(site):
    from vpatrol.patrol.checks import evaluate
    d: Detection = SCENARIOS["person_at_gate"].detections["cam2"][0]
    cam = site.camera("cam2")
    from vpatrol.contracts import CameraState, ZoneEmpty
    st = CameraState(camera="cam2", online=True, last_frame_at=1.0, detections=[d])
    res = evaluate([ZoneEmpty(zone_empty=next(iter(cam.zones)))], [st, st], cam, None)
    assert not res[0].passed


def test_camera_feed_stop_takes_cameras_offline_and_start_recovers(site):
    srv = make_server(STILLS, 0, "127.0.0.1")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    store = Store(":memory:") if False else None  # runner needs a store only for audit; use a temp one below
    del store
    import tempfile
    runner = ScenarioRunner(Store(Path(tempfile.mkdtemp()) / "f.db"))
    det = ScriptedDetector(site, runner, feed_url=f"http://127.0.0.1:{port}", offline_after_s=0.6, poll_s=0.1)
    det.start()
    try:
        _wait(lambda: det.state("cam1").online and det.frame("cam4") is not None)
        srv.shutdown()
        srv.server_close()                       # "docker stop camera-feed"
        _wait(lambda: not det.state("cam1").online)
        assert det.frame("cam2") is None and det.state("cam3").detections == []
        srv2 = make_server(STILLS, port, "127.0.0.1")   # "docker start camera-feed"
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            _wait(lambda: det.state("cam1").online and det.frame("cam1") is not None)
        finally:
            srv2.shutdown()
            srv2.server_close()
    finally:
        det.stop()


def _wait(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("condition not reached in time")


def test_feed_url_must_be_internal():
    assert check_feed_url("http://camera-feed:8090/") == "http://camera-feed:8090"
    assert check_feed_url("http://127.0.0.1:9") == "http://127.0.0.1:9"
    for bad in ("https://camera-feed:8090", "http://example.com", "http://8.8.8.8:80", "http://api.telegram.org",
                "file:///etc/passwd", "camera-feed:8090", ""):
        with pytest.raises(ValueError):
            check_feed_url(bad)


# ---- token and mode --------------------------------------------------------------------------
def test_lab_endpoints_need_the_token(lab):
    c = TestClient(lab[0].app)   # no default token header
    calls = [("get", "/api/lab/scenarios"), ("post", "/api/lab/scenarios/clear"), ("post", "/api/lab/reset"),
             ("get", "/api/lab/checks")]
    for bad in ({}, {"X-Lab-Token": "wrong"}, {"X-Lab-Token": TOKEN[:-1]}, {"X-Lab-Token": TOKEN + "x"}):
        for method, url in calls:
            r = getattr(c, method)(url, headers=bad)
            assert r.status_code == 401 and TOKEN not in r.text
    assert c.get("/api/lab/checks", headers={"X-Lab-Token": TOKEN}).status_code == 200
    # the token must not come back in any normal response either
    for url in ("/api/status", "/api/schedule", "/api/audit?limit=50", "/api/lab/scenarios", "/api/lab/checks"):
        assert TOKEN not in c.get(url, headers={"X-Lab-Token": TOKEN}).text


def test_lab_endpoints_do_not_exist_in_normal_mode(site, fake, tmp_path):
    store = Store(tmp_path / "n.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps")
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "snaps"))
    for method, url in (("get", "/api/lab/scenarios"), ("post", "/api/lab/reset"), ("get", "/api/lab/checks"),
                        ("post", "/api/lab/scenarios/person_at_gate")):
        assert getattr(c, method)(url, headers={"X-Lab-Token": TOKEN}).status_code == 404
    assert c.post("/api/clock", json={"simulate": "21:00", "speed": 60}).status_code == 400
    assert c.post("/api/clock", json={"simulate": "21:00"}).status_code == 200   # unchanged behaviour
    assert [e["data"] for e in store.audit_events({"clock_simulated"})] == [{"time": "21:00"}]


def test_lab_mode_refuses_to_start_without_a_usable_token(monkeypatch, tmp_path):
    runner = ScenarioRunner(Store(tmp_path / "t.db"))
    monkeypatch.delenv("VP_LAB_TOKEN", raising=False)
    with pytest.raises(LabConfigError):
        context_from_env(runner)
    monkeypatch.setenv("VP_LAB_TOKEN", "short-secret")
    with pytest.raises(LabConfigError) as e:
        context_from_env(runner)
    assert "short-secret" not in str(e.value)
    monkeypatch.setenv("VP_LAB_TOKEN", TOKEN)
    assert context_from_env(runner).token_ok(TOKEN)


def test_lab_mode_ignores_telegram_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("VP_TELEGRAM_TOKEN", "123:abc")
    monkeypatch.setenv("VP_TELEGRAM_CHATS", "42")
    store = Store(tmp_path / "x.db")
    assert make_notifier(store, lab_mode=True).configured is False
    assert make_notifier(store, lab_mode=False).configured is True


# ---- fast-forward clock ----------------------------------------------------------------------
class _T:
    now = 1_700_000_000.0

    def time(self):
        return self.now


def test_fast_forward_clock(site, monkeypatch):
    ft = _T()
    monkeypatch.setattr(clock_mod, "time", ft)
    ck = SiteClock(site)
    ck.simulate("21:00", 60)
    t0 = ck.now()
    assert (t0.hour, t0.minute) == (21, 0) and ck.simulated and ck.speed == 60
    ft.now += 120                         # two real minutes = two simulated hours
    assert (ck.now() - t0).total_seconds() == 7200
    assert ck.now().hour == 23
    ck.simulate(None)
    assert not ck.simulated and ck.speed == 1.0


def test_clock_api_fast_forward(lab):
    c, eng, store, *_ = lab
    r = c.post("/api/clock", json={"simulate": "21:00", "speed": 60, "by": "launcher"})
    assert r.status_code == 200 and eng.clock.speed == 60
    assert "×60" in eng.site_time_label()
    assert store.audit_events({"clock_simulated"})[-1]["data"] == {"time": "21:00", "speed": 60.0}
    bare = TestClient(c.app)
    assert bare.post("/api/clock", json={"simulate": "21:00", "speed": 60}).status_code == 401
    assert bare.post("/api/clock", json={"simulate": "21:00", "speed": 60},
                     headers={"X-Lab-Token": "x"}).status_code == 401
    assert c.post("/api/clock", json={"simulate": None, "speed": 60}).status_code == 422
    assert c.post("/api/clock", json={"simulate": "21:00", "speed": 0.5}).status_code == 422
    assert c.post("/api/clock", json={"simulate": "21:00", "speed": 100000}).status_code == 422
    assert c.post("/api/clock", json={"simulate": None}).status_code == 200 and not eng.clock.simulated


# ---- the real engine decides; checks derived from the audit log ------------------------------
def _round(eng, site):
    return eng.run_round(eng._tour(site.tours[0].id))


def _checks(c):
    return {x["name"]: x["ok"] for x in c.get("/api/lab/checks").json()["checks"]}


def test_scenario_flows_through_engine_alerts_and_checks(lab, site):
    c, eng, store, runner, _, _ = lab
    k = _checks(c)
    assert k["lab_started"] and not any(v for n, v in k.items() if n != "lab_started")
    _round(eng, site)                                  # nothing happening: clean
    assert store.alerts("open") == [] and not _checks(c)["alert_raised"]
    c.post("/api/lab/scenarios/person_at_gate")
    k = _checks(c)
    assert k["scenario_started:person_at_gate"] and not k["alert_after_scenario:person_at_gate"]
    _round(eng, site)                                  # the engine, not the lab code, raises the alert
    alerts = store.alerts("open")
    assert any(a["camera"] == "cam2" for a in alerts)
    k = _checks(c)
    assert k["detection_seen"] and k["alert_raised"] and k["alert_after_scenario:person_at_gate"]
    assert not k["alert_acknowledged"] and not k["camera_offline_alert"]
    aid = next(a["id"] for a in alerts if a["camera"] == "cam2")
    assert c.post(f"/api/alerts/{aid}/ack", json={"by": "Jane Learner", "note": "my private note"}).status_code == 200
    assert _checks(c)["alert_acknowledged"]
    body = c.get("/api/lab/checks").text
    assert "Jane" not in body and "private" not in body       # no personal data
    ev = [e["event"] for e in c.get("/api/lab/checks").json()["events"]]
    assert ev.index("scenario_started:person_at_gate") < ev.index("alert_raised") < ev.index("alert_acknowledged")


def test_alert_before_scenario_does_not_count(lab, site):
    c, eng, store, runner, _, _ = lab
    c.post("/api/lab/scenarios/camera_offline")
    _round(eng, site)
    k = _checks(c)
    assert k["alert_raised"] and k["camera_offline_alert"] and not k["detection_seen"]
    c.post("/api/lab/scenarios/clear")
    c.post("/api/lab/scenarios/person_at_gate")
    assert not _checks(c)["alert_after_scenario:person_at_gate"]   # the earlier alert came BEFORE this start
    _round(eng, site)
    assert _checks(c)["alert_after_scenario:person_at_gate"]


def test_checks_cannot_be_forged_through_normal_endpoints(lab):
    c, *_ = lab
    # facts come from the audit log, which only the system writes: acking a missing alert or setting the
    # clock must not make a fact true
    assert c.post("/api/alerts/999/ack", json={"by": "x"}).status_code == 404
    assert not _checks(c)["alert_acknowledged"] and not _checks(c)["alert_raised"]


# ---- reset -----------------------------------------------------------------------------------
def test_reset_leaves_nothing_behind(lab, site):
    c, eng, store, runner, _, tmp = lab
    c.post("/api/lab/scenarios/person_at_gate")
    _round(eng, site)
    c.post("/api/clock", json={"simulate": "21:00", "speed": 60})
    assert store.rounds(5) and store.alerts() and any((tmp / "snaps").iterdir())
    r = c.post("/api/lab/reset")
    assert r.status_code == 200 and r.json()["took_s"] < 5
    assert store.rounds(5) == [] and store.alerts() == []
    assert list((tmp / "snaps").iterdir()) == []
    assert not eng.clock.simulated and runner.running() is None
    assert [e["action"] for e in store.audit_events()] == ["lab_reset", "lab_started"]
    assert store.verify_audit()["ok"] and c.get("/api/audit").json()["integrity"]["ok"]
    k = _checks(c)
    assert k.pop("lab_started") and not any(k.values())
    assert c.get("/api/lab/scenarios").json()["running"] is None
    _round(eng, site)                                   # and the patrol works again straight away
    assert len(store.rounds(5)) == 1 and store.verify_audit()["ok"]


def test_reset_during_a_running_round_leaves_no_stragglers(site, tmp_path):
    store = Store(tmp_path / "r.db")
    runner = ScenarioRunner(store)
    det = ScriptedDetector(site, runner, stills_dir=STILLS)
    det.start()
    eng = PatrolEngine(site, det, store, tmp_path / "snaps", time_scale=1.0)   # real dwell: a round takes seconds
    ctx = LabContext(TOKEN, runner)
    c = TestClient(create_app(site, det, store, eng, tmp_path / "snaps", ctx), headers={"X-Lab-Token": TOKEN})
    runner.start("person_at_gate")
    t = threading.Thread(target=lambda: eng.run_round(eng._tour(site.tours[0].id)))
    t.start()
    _wait(lambda: eng.current is not None)
    t0 = time.monotonic()
    assert c.post("/api/lab/reset").status_code == 200
    assert time.monotonic() - t0 < 5
    t.join(5)
    assert not t.is_alive()
    time.sleep(0.5)
    assert store.rounds(5) == [] and store.alerts() == [] and list((tmp_path / "snaps").iterdir()) == []
    assert [e["action"] for e in store.audit_events()] == ["lab_reset", "lab_started"]
    assert store.verify_audit()["ok"]


# ---- no outbound network ---------------------------------------------------------------------
def test_lab_flow_makes_no_outbound_connections(lab, site, monkeypatch):
    c, eng, *_ = lab
    real_connect = socket.socket.connect

    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else None
        if host not in ("127.0.0.1", "::1", "localhost", None):
            raise AssertionError(f"outbound connection attempted to {address!r}")
        return real_connect(self, address)
    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError(f"DNS lookup attempted for {a[0]!r}")))
    for name in ("person_at_gate", "clear", "camera_offline", "clear"):
        assert c.post(f"/api/lab/scenarios/{name}").status_code == 200
        _round(eng, site)
    c.post("/api/clock", json={"simulate": "02:00", "speed": 60})
    _round(eng, site)
    assert c.post("/api/lab/reset").status_code == 200
    assert json.loads(c.get("/api/lab/checks").text)["checks"]


# ---- starting state: reference pictures are seeded ------------------------------------------
@pytest.fixture
def demo_lab(tmp_path):
    from vpatrol.contracts import load_site
    site = load_site(ROOT / "config" / "site.yaml")        # the real demo site has the corridor reference
    store = Store(tmp_path / "d.db")
    runner = ScenarioRunner(store)
    det = ScriptedDetector(site, runner, stills_dir=STILLS)
    det.start()
    eng = PatrolEngine(site, det, store, tmp_path / "snaps", time_scale=0.0)
    c = TestClient(create_app(site, det, store, eng, tmp_path / "snaps", LabContext(TOKEN, runner)),
                   headers={"X-Lab-Token": TOKEN})
    return c, eng, store, site


def test_fresh_lab_patrols_clean_and_reset_restores_that(demo_lab):
    c, eng, store, site = demo_lab
    assert all(r["captured_at"] for r in eng.refs.status())          # seeded at start
    for tour in (t.id for t in site.tours):
        eng.run_round(eng._tour(tour))
    assert store.alerts("open") == []                                # no "no reference picture" noise
    c.post("/api/lab/scenarios/person_at_gate")
    eng.run_round(eng._tour("night_round"))
    assert store.alerts("open")
    assert c.post("/api/lab/reset").status_code == 200
    assert all(r["captured_at"] for r in eng.refs.status())          # still part of the starting state
    assert [e["action"] for e in store.audit_events()] == ["lab_reset", "lab_started"]
    eng.run_round(eng._tour("night_round"))
    assert store.alerts("open") == []


def test_scripted_detector_is_required_for_lab(site, fake, tmp_path):
    store = Store(tmp_path / "x.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps")
    with pytest.raises(ValueError):
        create_app(site, fake, store, eng, tmp_path / "snaps", LabContext(TOKEN, ScenarioRunner(store)))
