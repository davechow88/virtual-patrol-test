"""Checker findings for patrol schedules and rules. Each test fails on the current code."""
import queue
import threading

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vpatrol.api.app import create_app
from vpatrol.contracts import CameraState, Detection, SiteCfg
from vpatrol.patrol import engine as engine_mod
from vpatrol.patrol.checks import evaluate
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store


def _cfg(site, **over):
    cfg = site.model_dump()
    cfg["windows"] = {"night": {"start": "19:00", "end": "07:00"}}
    cfg["tours"][0]["active"] = ["night"]
    cfg["tours"][0]["every_seconds"] = 3600
    cfg.update(over)
    return SiteCfg.model_validate(cfg)


class _FakeTime:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


class _StepClock:
    """Window 'night' opens at fake time 1100."""
    simulated = False

    def __init__(self, ft):
        self.ft = ft

    def now(self):
        from datetime import datetime
        return datetime(2026, 12, 11, 19, 0)

    def active_windows(self, at=None):
        return {"night"} if self.ft.now >= 1100 else set()


def test_scheduled_round_starts_late_when_window_opens(site, tmp_path, fake, monkeypatch):
    """A tour whose window is closed still advances next_due by every_seconds, so with a long interval the
    first round after the window opens is up to every_seconds late (here ~1h) instead of at window open."""
    s = _cfg(site)
    ft = _FakeTime()
    monkeypatch.setattr(engine_mod, "time", ft)
    eng = PatrolEngine(s, fake, Store(tmp_path / "a.db"), tmp_path / "snaps", clock=_StepClock(ft))
    ran = []
    monkeypatch.setattr(eng, "run_round", lambda t: ran.append(ft.now) or 1)

    class Q:
        def get(self, timeout=None):
            ft.now += 1
            if ft.now > 1400:
                eng._stop.set()
            raise queue.Empty
    eng._manual = Q()
    th = threading.Thread(target=eng._loop)
    th.start()
    th.join(10)
    assert ran and ran[0] < 1200, f"first round after window opened at 1100 ran at {ran} (never within 5 min)"


def test_inverted_reference_roi_is_rejected_at_load(site):
    """roi with x1>x2 passes validation, then cv2 crashes on an empty crop at capture time (HTTP 500)."""
    cfg = site.model_dump()
    cfg["references"] = {"r": {"camera": "cam3", "roi": [0.6, 0.0, 0.4, 1.0]}}
    with pytest.raises(ValidationError):
        SiteCfg.model_validate(cfg)


def test_capture_with_bad_roi_does_not_500(site, tmp_path, fake):
    cfg = site.model_dump()
    cfg["references"] = {"r": {"camera": "cam3", "roi": [0.6, 0.0, 0.4, 1.0]}}
    try:
        s = SiteCfg.model_validate(cfg)
    except ValidationError:
        return  # rejected at load: fine
    store = Store(tmp_path / "b.db")
    eng = PatrolEngine(s, fake, store, tmp_path / "snaps")
    c = TestClient(create_app(s, fake, store, eng, tmp_path / "snaps"), raise_server_exceptions=False)
    assert c.post("/api/references/r/capture", json={}).status_code < 500


def test_zone_empty_empty_labels_is_vacuous(site):
    """labels: [] (and ['motion']) can never fail: a person in the zone is reported as clear."""
    cam = site.camera("cam3")
    from vpatrol.contracts import ZoneEmpty
    samples = [CameraState(camera="cam3", online=True, last_frame_at=1.0,
                           detections=[Detection(label="person", box=(0.4, 0.2, 0.6, 0.9), score=0.9)])] * 2
    # fixed by rejecting such rules when the config loads (they can never fail)
    for bad in ([], ["motion"]):
        with pytest.raises(ValidationError):
            ZoneEmpty(zone_empty="corridor", labels=bad)
    res = evaluate([ZoneEmpty(zone_empty="corridor", labels=["person"])], samples, cam, None)
    assert not res[0].passed


def test_audit_detects_tampered_round_site_time(site, tmp_path):
    """site_time is stored in rounds and in the audit entry, but the replay never compares it."""
    st = Store(tmp_path / "c.db")
    rid = st.start_round("night_round", "Fri 03:00")
    st.finish_round(rid, "all_clear")
    st._db.execute("UPDATE rounds SET site_time='Fri 12:00' WHERE id=?", (rid,))
    st._db.commit()
    assert not st.verify_audit()["ok"]


def test_snapshot_timestamp_uses_site_timezone(site, monkeypatch):
    """render_view stamps with time.localtime (server tz), not the site's configured timezone."""
    import os
    import time as t

    import numpy as np
    texts = []
    monkeypatch.setattr(engine_mod.cv2, "putText", lambda img, text, *a, **k: texts.append(text))
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    t.tzset()
    try:
        stt = CameraState(camera="cam1", online=True, last_frame_at=1_700_000_000.0, detections=[])
        engine_mod.render_view(np.zeros((90, 160, 3), np.uint8), None, stt)
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        t.tzset()
    # 2023-11-14 22:13:20 UTC is 15 Nov 06:13:20 in Asia/Singapore (site timezone), not the server's UTC
    assert any("2023-11-15 06:13:20" in x for x in texts), texts
