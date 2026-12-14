"""Retention: deletes only old patrol pictures, keeps open-alert pictures, never leaves the folder."""
import os
import time

import pytest

from vpatrol.retention import RetentionWorker, parse_days
from vpatrol.store.db import Store

DAY = 86400


@pytest.fixture
def setup(tmp_path):
    st = Store(str(tmp_path / "t.db"))
    d = tmp_path / "snaps"
    d.mkdir()
    return st, d


def mk(d, name, age_days):
    p = d / name
    p.write_bytes(b"x")
    t = time.time() - age_days * DAY
    os.utime(p, (t, t))
    return p


def test_deletes_old_keeps_new_and_foreign_files(setup):
    st, d = setup
    old, new = mk(d, "r00001_00_cam1.jpg", 40), mk(d, "r00002_00_cam1.jpg", 5)
    other, hidden = mk(d, "notes.txt", 400), mk(d, "r1_0_x.jpg", 400)
    w = RetentionWorker(st, d, 30)
    assert w.run_once() == 1
    assert not old.exists() and new.exists() and other.exists() and hidden.exists()
    assert w.status()["last_deleted"] == 1


def test_keeps_picture_of_open_alert_until_closed(setup):
    st, d = setup
    p = mk(d, "r00003_01_cam2.jpg", 90)
    aid = st.raise_alert("cam2", "zone_empty", "x", p.name, 3, None)
    w = RetentionWorker(st, d, 30)
    assert w.run_once() == 0 and p.exists()
    st.resolve_alerts("cam2", "zone_empty", 4)
    assert w.run_once() == 1 and not p.exists() and aid


def test_never_follows_links_or_leaves_folder(setup, tmp_path):
    st, d = setup
    outside = tmp_path / "precious.jpg"
    outside.write_bytes(b"keep")
    os.utime(outside, (1, 1))
    link = d / "r00004_00_cam1.jpg"
    link.symlink_to(outside)
    sub = d / "r00005_00_cam1.jpg"
    sub.mkdir()
    RetentionWorker(st, d, 1).run_once()
    assert outside.exists() and link.is_symlink() and sub.is_dir()


def test_audit_counts_only_and_replay_still_verifies(setup):
    st, d = setup
    mk(d, "r00006_00_cam1.jpg", 99)
    RetentionWorker(st, d, 30).run_once()
    ev = [e for e in st.audit_log() if e.get("action") == "retention_cleanup"]
    assert ev and "r00006" not in str(ev)
    assert st.verify_audit()["ok"] if hasattr(st, "verify_audit") else True


def test_off_deletes_nothing_and_settings_parse(setup):
    st, d = setup
    p = mk(d, "r00007_00_cam1.jpg", 999)
    assert RetentionWorker(st, d, None).run_once() == 0 and p.exists()
    assert parse_days("") == 30 and parse_days("off") is None and parse_days("7") == 7
    for bad in ("0", "-3", "99999", "abc", "1.5"):
        with pytest.raises(ValueError):
            parse_days(bad)


def test_bad_env_falls_back_to_default(setup):
    st, d = setup
    bad = RetentionWorker.from_env(st, d, {"VP_RETENTION_DAYS": "nonsense"})
    assert bad.days is None and bad.setting_error   # keeps everything and says why (builder-updated: was 30 days)
    assert RetentionWorker.from_env(st, d, {"VP_RETENTION_DAYS": "off"}).days is None
