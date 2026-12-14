"""Checker: retention problems. Each test FAILS today and shows one problem."""
import os
import re
import time
from pathlib import Path

import pytest

from vpatrol.retention import RetentionWorker
from vpatrol.store.db import Store

DAY = 86400
ROOT = Path(__file__).resolve().parents[1]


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


def test_unicode_digit_name_is_not_an_engine_name_but_is_deleted(setup):
    """The engine writes ASCII digits (f"r{rid:05d}_{seq:02d}_..."). \\d in a str regex also matches
    Arabic-Indic / fullwidth digits, so a file the engine never wrote is deleted."""
    st, d = setup
    foreign = mk(d, "r٠٠٠٠١_٠٠_cam1.jpg", 400)   # r٠٠٠٠١_٠٠_cam1.jpg
    fullwidth = mk(d, "r００００１_００_cam1.jpg", 400)  # r００００１_００_cam1.jpg
    RetentionWorker(st, d, 30).run_once()
    assert foreign.exists() and fullwidth.exists()


@pytest.mark.parametrize("raw", ["0", "90 days", "no", "false", "365d"])
def test_invalid_setting_falls_back_to_deleting_after_30_days(setup, raw):
    """An operator who writes VP_RETENTION_DAYS=0 / "no" (meaning off) or "90 days" (meaning keep 90)
    gets silent 30-day deletion: the destructive default is used instead of refusing or keeping everything.
    Only a log warning; /api/retention and the retention_policy audit entry both just say 30."""
    st, d = setup
    p = mk(d, "r00001_00_cam1.jpg", 40)
    w = RetentionWorker.from_env(st, d, {"VP_RETENTION_DAYS": raw})
    w.run_once()
    assert p.exists(), f"VP_RETENTION_DAYS={raw!r} deleted a 40-day-old picture (status: {w.status()})"


def test_future_mtime_picture_is_never_deleted(setup):
    """Age comes only from the file mtime. A picture written while the clock was wrong (no RTC, NTP fixed it
    later) or restored with a future mtime is kept forever, so the retention promise is silently broken."""
    st, d = setup
    p = mk(d, "r00001_00_cam1.jpg", -3650)       # mtime 10 years in the future
    w = RetentionWorker(st, d, 30)
    w.run_once(now=time.time() + 400 * DAY)      # 400 days later, still "in the future"
    assert not p.exists() or w.status()["last_error"], "kept forever and nothing reports it"


def test_console_shows_missing_picture_as_unavailable():
    """README: "An old alert whose picture was deleted simply shows no picture"; retention.py docstring:
    "The console shows a missing old picture as unavailable". The snapshot <img> tags have no onerror /
    fallback, so a deleted picture shows the browser's broken-image icon plus alt text."""
    html = (ROOT / "vpatrol" / "api" / "static" / "index.html").read_text()
    tags = re.findall(r"<img[^>]*/snapshots/[^>]*>", html)
    assert tags
    assert all("onerror" in t for t in tags), tags
