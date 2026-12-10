"""Checker-written tests: each FAILS on the current code and passes once the bug is fixed."""
import json
import sqlite3
import time

import numpy as np
import pytest
from conftest import ROOT, FakeDetector, person
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vpatrol.api.app import create_app
from vpatrol.contracts import CameraState, SiteCfg, load_site
from vpatrol.detection.frigate import FrigateDetector
from vpatrol.patrol.checks import evaluate
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store


def make(site, fake, tmp_path, scale=0.01):
    store = Store(tmp_path / "p.db")
    return PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=scale), store


# ---------------- engine ----------------
class FlakyDet(FakeDetector):
    def __init__(self, cams):
        super().__init__(cams)
        self.boom = True

    def state(self, cam):
        if self.boom and cam == "cam2":
            self.boom = False
            raise RuntimeError("transient detector error")
        return super().state(cam)


def test_exception_in_checkpoint_does_not_kill_scheduler_thread(site, tmp_path):
    det = FlakyDet([c.id for c in site.cameras])
    eng, store = make(site, det, tmp_path)
    eng.start()
    try:
        eng.trigger("night_round")
        time.sleep(3)
        assert eng._thread.is_alive(), "patrol thread died after one exception; no more rounds will ever run"
    finally:
        eng.stop()


def test_round_not_left_running_after_exception(site, tmp_path):
    det = FlakyDet([c.id for c in site.cameras])
    eng, store = make(site, det, tmp_path)
    with pytest.raises(RuntimeError):
        eng.run_round(site.tours[0])
    assert store.rounds()[0]["status"] != "running"


def test_config_rejects_checkpoint_with_unknown_camera_preset_or_zone():
    base = json.loads(json.dumps(load_site(ROOT / "config" / "site.yaml").model_dump()))
    for mutate in (
        lambda t: t["checkpoints"][0].update(camera="camX"),
        lambda t: t["checkpoints"][3].update(preset="nope"),
        lambda t: t["checkpoints"][0].update(checks=[{"zone_empty": "nozone"}]),
    ):
        cfg = json.loads(json.dumps(base))
        mutate(cfg["tours"][0])
        with pytest.raises(ValidationError):
            SiteCfg.model_validate(cfg)


def test_open_alert_not_duplicated_after_cooldown_while_still_open(site, fake, tmp_path):
    # config/site.yaml: "one open alert per camera+check at a time"
    eng, store = make(site, fake, tmp_path)
    fake.dets["cam1"] = [person(0.4, 0.3, 0.5, 0.8)]
    eng.run_round(site.tours[0])
    db = sqlite3.connect(tmp_path / "p.db")
    db.execute("UPDATE alerts SET created_at=created_at-400")
    db.commit()
    eng.run_round(site.tours[0])
    assert len(store.alerts("open")) == 1


def test_new_intrusion_after_area_cleared_raises_new_alert(site, fake, tmp_path):
    eng, store = make(site, fake, tmp_path)
    fake.dets["cam1"] = [person(0.4, 0.3, 0.5, 0.8)]
    eng.run_round(site.tours[0])
    fake.dets["cam1"] = []
    eng.run_round(site.tours[0])  # patrol confirms lobby is clear
    fake.dets["cam1"] = [person(0.4, 0.3, 0.5, 0.8)]
    eng.run_round(site.tours[0])  # second, separate intrusion
    assert len([a for a in store.alerts() if a["camera"] == "cam1"]) == 2


class ScriptedDet(FakeDetector):
    """cam1 sees a person for the first 3 samples only, then leaves."""
    def __init__(self, cams):
        super().__init__(cams)
        self.n = 0

    def state(self, cam):
        if cam == "cam1":
            self.n += 1
            self.dets["cam1"] = [person(0.2, 0.3, 0.6, 0.9)] if self.n <= 3 else []
        return super().state(cam)


def test_alert_snapshot_shows_the_detection_that_triggered_it(site, tmp_path):
    import cv2
    det = ScriptedDet([c.id for c in site.cameras])
    eng, store = make(site, det, tmp_path)
    eng.run_round(site.tours[0])
    a = [x for x in store.alerts() if x["camera"] == "cam1"]
    assert a, "alert expected"
    img = cv2.imread(str(tmp_path / "snaps" / a[0]["snapshot"]))
    red = ((img[:, :, 2] > 200) & (img[:, :, 1] < 80) & (img[:, :, 0] < 80)).sum()
    assert red > 0, "snapshot attached to the alert contains no box for the detected person"


def test_zone_check_fails_when_camera_offline_or_no_samples(site):
    from vpatrol.contracts import ZoneEmpty
    cam = site.camera("cam1")
    checks = [ZoneEmpty(zone_empty="lobby_floor")]
    off = [CameraState(camera="cam1", online=False, last_frame_at=None, detections=[])] * 3
    assert not evaluate(checks, off, cam, None)[0].passed, "offline camera reported 'lobby_floor clear'"
    assert not evaluate(checks, [], cam, None)[0].passed, "no samples reported 'clear'"


def test_offline_camera_snapshot_is_not_a_stale_frame(site, tmp_path):
    dims = tmp_path / "dims.json"
    dims.write_text(json.dumps({c.id: [800, 400] for c in site.cameras}))
    d = FrigateDetector(site, dims_file=str(dims))
    w = d._frames["cam1"]
    w.latest, w.last_frame_at = np.full((90, 160, 3), 128, np.uint8), time.time() - 3600  # frame is 1h old
    eng, _ = make(site, d, tmp_path)
    cp = site.tours[0].checkpoints[0]
    assert d.state("cam1").online is False
    res = eng.run_checkpoint(1, 0, cp)
    assert res.snapshot is None, "1-hour-old frame saved as snapshot, stamped with the current time"
    c = TestClient(create_app(site, d, Store(tmp_path / "x.db"), eng, tmp_path / "snaps"))
    assert c.get("/api/cameras/cam1/live.jpg").status_code == 503


# ---------------- detection ----------------
def test_frigate_adapter_reports_unavailable_when_mqtt_disconnected(site, tmp_path):
    dims = tmp_path / "dims.json"
    dims.write_text(json.dumps({c.id: [800, 400] for c in site.cameras}))
    d = FrigateDetector(site, dims_file=str(dims))
    for w in d._frames.values():
        w.last_frame_at = time.time()  # video fine, but MQTT/Frigate never connected
    assert not d._client.is_connected()
    assert d.state("cam1").online is False, "detection pipeline down yet camera/zone checks will pass 'clear'"


# ---------------- store ----------------
def test_audit_actor_action_boundary_is_tamper_evident(tmp_path):
    s = Store(tmp_path / "p.db")
    s.audit("a|b", "c", {})
    db = sqlite3.connect(tmp_path / "p.db")
    db.execute("UPDATE audit SET actor='a', action='b|c'")
    db.commit()
    assert not s.verify_audit()["ok"]


def test_unacknowledging_an_alert_in_db_is_detected(tmp_path):
    s = Store(tmp_path / "p.db")
    aid = s.raise_alert("cam1", "c", "d", "x.jpg", 1)
    s.ack_alert(aid, "alice", "seen")
    db = sqlite3.connect(tmp_path / "p.db")
    db.execute("UPDATE alerts SET status='open', acked_by='mallory', snapshot=NULL, detail='nothing'")
    db.commit()
    assert not s.verify_audit()["ok"], "alerts table edits are invisible to the audit chain"


# ---------------- api / report ----------------
@pytest.fixture
def client(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    return TestClient(create_app(site, fake, store, eng, snaps)), store, snaps


def test_ack_unknown_alert_is_404(client):
    c, *_ = client
    assert c.post("/api/alerts/9999/ack", json={"by": "op"}).status_code == 404


def test_ack_requires_identity(client):
    c, store, _ = client
    aid = store.raise_alert("cam1", "c", "d", None, 1)
    assert c.post(f"/api/alerts/{aid}/ack", json={"by": ""}).status_code == 422


def test_negative_limit_does_not_dump_everything(client):
    c, store, _ = client
    for i in range(5):
        store.raise_alert("cam1", f"c{i}", "d", None, 1)
    assert c.get("/api/audit?limit=-1").status_code == 422


@pytest.mark.parametrize("hours", ["inf", "nan"])
def test_report_bad_hours_is_not_500(client, hours):
    c, *_ = client
    assert c.get(f"/api/reports/daily.pdf?hours={hours}").status_code < 500


def test_report_survives_corrupt_snapshot_file(client):
    c, store, snaps = client
    snaps.mkdir(exist_ok=True)
    (snaps / "bad.jpg").write_bytes(b"")
    store.raise_alert("cam1", "c", "d", "bad.jpg", 1)
    assert c.get("/api/reports/daily.pdf").status_code == 200


def test_report_lists_every_exception_or_says_truncated(client):
    from reportlab import rl_config
    rl_config.pageCompression = 0
    c, store, _ = client
    for i in range(60):
        store.raise_alert("cam1", f"chk{i:02d}", f"detail-marker-{i:02d}", None, 1)
    body = c.get("/api/reports/daily.pdf").content
    missing = [i for i in range(60) if f"detail-marker-{i:02d}".encode() not in body]
    assert not missing or b"40 of 60" in body, f"{len(missing)} of 60 exceptions silently omitted from report"
