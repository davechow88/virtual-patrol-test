"""Checker: attacks on retention that are handled. Each test PASSES today."""
import os
import threading
import time
from pathlib import Path

import pytest
import yaml
from conftest import person
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.auth.service import AuthService
from vpatrol.notify.mail import SmtpConfig, deliver
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.reports.daily import build_daily_report
from vpatrol.retention import RetentionWorker, parse_days
from vpatrol.store.db import Store

DAY = 86400
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def setup(tmp_path):
    st = Store(str(tmp_path / "t.db"))
    d = tmp_path / "snaps"
    d.mkdir()
    return st, d


def mk(d, name, age_days, data=b"x"):
    p = d / name
    p.write_bytes(data)
    t = time.time() - age_days * DAY
    os.utime(p, (t, t))
    return p


def test_odd_names_not_matched(setup):
    st, d = setup
    names = ["r00001_00_cam1.jpg\n", "R00001_00_cam1.jpg", "r00001_00_cam1.JPG", "r00001_00_cam1.jpg.bak",
             ".r00001_00_cam1.jpg", "r0001_00_cam1.jpg", "r00001_0_cam1.jpg", "r00001_00_.jpg",
             "r00001_00_cam 1.jpg", "r00001_00_" + "a" * 81 + ".jpg", "patrol.db", "x.jpg"]
    files = [mk(d, n, 999) for n in names]
    assert RetentionWorker(st, d, 1).run_once() == 0
    assert all(f.exists() for f in files)


def test_hardlink_only_removes_the_link(setup, tmp_path):
    st, d = setup
    outside = tmp_path / "evidence.jpg"
    outside.write_bytes(b"keep")
    os.link(outside, d / "r00001_00_cam1.jpg")
    os.utime(outside, (1, 1))
    RetentionWorker(st, d, 1).run_once()
    assert outside.read_bytes() == b"keep"


def test_symlinked_dir_and_dir_symlink_not_entered(setup, tmp_path):
    st, d = setup
    other = tmp_path / "other"
    other.mkdir()
    victim = mk(other, "r00009_00_cam1.jpg", 999)
    (d / "r00010_00_cam1.jpg").symlink_to(other, target_is_directory=True)
    (d / "sub").symlink_to(other, target_is_directory=True)
    RetentionWorker(st, d, 1).run_once()
    assert victim.exists()


def test_snapshot_folder_itself_a_symlink_works_inside_target_only(setup, tmp_path):
    st, _ = setup
    real = tmp_path / "real"
    real.mkdir()
    old = mk(real, "r00001_00_cam1.jpg", 99)
    keep = mk(tmp_path, "r00002_00_cam1.jpg", 99)       # sibling of the folder, must not be touched
    link = tmp_path / "linkdir"
    link.symlink_to(real, target_is_directory=True)
    assert RetentionWorker(st, link, 30).run_once() == 1
    assert not old.exists() and keep.exists()


def test_mtime_zero_and_fresh_and_open_alert_beyond_200(setup):
    st, d = setup
    for i in range(250):
        st.raise_alert(f"c{i}", "zone_empty", "x", f"r{i:05d}_00_cam1.jpg", i, None)
        mk(d, f"r{i:05d}_00_cam1.jpg", 999)
    zero = mk(d, "r99999_00_cam1.jpg", 0)
    os.utime(zero, (0, 0))
    fresh = mk(d, "r88888_00_cam1.jpg", 0)
    assert RetentionWorker(st, d, 30).run_once() == 1
    assert not zero.exists() and fresh.exists()
    assert all((d / f"r{i:05d}_00_cam1.jpg").exists() for i in range(250))


def test_db_error_deletes_nothing_and_loop_survives(setup):
    st, d = setup
    p = mk(d, "r00001_00_cam1.jpg", 99)
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("db locked")
    st.alerts = boom
    w = RetentionWorker(st, d, 30, every_s=0.01)
    w.start()
    deadline = time.time() + 2
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.01)
    w.stop()
    w._thread.join(1)
    assert len(calls) >= 3 and p.exists() and w.last_error == "RuntimeError" and not w._thread.is_alive()


def test_off_never_starts_thread(setup):
    st, d = setup
    w = RetentionWorker(st, d, None)
    w.start()
    assert not w._thread.is_alive()
    assert not any(t.name == "retention" and t is w._thread for t in threading.enumerate())


def test_env_parsing_odd_but_bounded():
    assert parse_days(" 7 ") == 7 and parse_days("OFF") is None
    # Python int() accepts these; all stay inside 1..3650 so no unbounded value gets through
    assert parse_days("１０") == 10 and parse_days("+5") == 5 and parse_days("1_0") == 10
    for bad in ("1e3", "0x10", "inf", "nan", "-0", "3651", "٠"):
        with pytest.raises(ValueError):
            parse_days(bad)


def test_audit_replay_verifies_with_real_round(site, fake, tmp_path):
    store = Store(tmp_path / "a.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    fake.dets["cam3"] = [person(0.3, 0.2, 0.5, 0.9)]
    eng.run_round(site.tours[0])
    for f in snaps.iterdir():
        os.utime(f, (1, 1))
    store.audit("system", "retention_policy", {"days": 30})
    n = RetentionWorker(store, snaps, 30).run_once()
    open_snaps = {a["snapshot"] for a in store.alerts("open") if a["snapshot"]}
    assert n >= 1 and all((snaps / s).exists() for s in open_snaps)
    assert store.verify_audit()["ok"]
    # report with deleted pictures still builds; the API still serves rounds/alerts
    for a in store.alerts():
        if a["snapshot"]:
            (snaps / a["snapshot"]).unlink(missing_ok=True)
    pdf = build_daily_report(store, "Test", snaps)
    assert pdf.startswith(b"%PDF")


def test_email_with_deleted_picture_is_text_only(tmp_path, monkeypatch):
    sent = []

    class S:
        def send_message(self, m, **k): sent.append(m)
        def quit(self): ...
    monkeypatch.setattr("vpatrol.notify.mail._connect", lambda cfg: S())
    cfg = SmtpConfig("smtp.example.com", 587, "vp@example.com", None, None, "starttls")
    reached, err = deliver(cfg, ["a@example.com"], "s", "b", photo=tmp_path / "gone.jpg")
    assert reached == 1 and err is None and not any(p.get_filename() for p in sent[0].iter_attachments())


def test_retention_status_needs_login(site, fake, tmp_path):
    store = Store(tmp_path / "a.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    app = create_app(site, fake, store, eng, snaps, auth=AuthService(store),
                     retention=RetentionWorker(store, snaps, 30))
    r = TestClient(app).get("/api/retention")
    assert r.status_code in (401, 403)
    r = TestClient(app).get("/snapshots/r00001_00_cam1.jpg")
    assert r.status_code in (401, 403, 404)


@pytest.mark.parametrize("rel", ["deploy/frigate/config.yml", "frigate/config.yml"])
def test_frigate_configs_have_retain_in_frigate_schema_place(rel):
    cfg = yaml.safe_load((ROOT / rel).read_text())
    assert cfg["cameras"]
    for cam in cfg["cameras"].values():
        assert cam["snapshots"]["enabled"] is True and cam["snapshots"]["retain"] == {"default": 7}
        assert cam["record"]["enabled"] is False


def test_lab_mode_never_builds_worker():
    src = (ROOT / "vpatrol" / "main.py").read_text()
    assert "retention = None if lab is not None else RetentionWorker.from_env(store, snaps)" in src
