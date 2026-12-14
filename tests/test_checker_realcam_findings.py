"""Checker findings for feature #3 (real cameras). Each test FAILS today. No real camera or host is contacted."""
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from test_checker_realcam_common import ROOT, pid1_sigterm_exit_seconds, run_bridge

from vpatrol.api.app import create_app
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ON = {"VP_REAL_FOOTAGE_OK": "yes"}


def test_dahua_url_recommended_by_readme_is_refused(tmp_path):
    """MEDIUM. deploy/cameras.sh:31 rejects `&`, but README.md:148 tells Dahua users their path is
    `/cam/realmonitor?channel=1&subtype=1`. `&` is a query separator; percent-encoding it (%26) changes the meaning,
    so the user has no working option, and the error text ("must be percent-encoded") misleads.
    Since "$url" is always double-quoted, `&` (and `;`, `|`, `<`, `>`) are harmless: allow them."""
    assert "realmonitor?channel=1&subtype=1" in (ROOT / "README.md").read_text()
    url = "rtsp://admin:S3cret@10.9.9.9:554/cam/realmonitor?channel=1&subtype=1"
    out, calls = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": url})
    assert "(REAL camera" in out and "-i " + url in calls


def test_unencoded_at_in_password_partly_leaks(tmp_path):
    """MEDIUM. deploy/cameras.sh:36 sed `s#://[^/@ ]*@#://***@#g` stops at the FIRST `@`. ffmpeg splits user info at
    the LAST `@` (verified in linuxserver/ffmpeg 9.0.2 with --network none: it dialled 127.0.0.1 for
    rtsp://admin:p@ss123@127.0.0.1:9/s and logged `rtsp://***@ss123@127.0.0.1:9/s`). So such a URL works and the
    tail of the password is in `docker compose logs cameras`, contrary to README.md:150 "passwords are masked".
    Fix: mask up to the last `@` before the host: `s#://[^/ ]*@#://***@#g` (or refuse a raw `@` in user info)."""
    out, _ = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": "rtsp://admin:p@ss123@10.9.9.9:554/s"})
    assert "(REAL camera" in out                         # accepted by the guard
    assert "ss123" not in out


def test_slash_in_password_leaks_whole_password(tmp_path):
    """LOW-MEDIUM. deploy/cameras.sh:36: a password with an unencoded `/` is accepted by the guard (line 31), ffmpeg
    fails ("Port missing in uri", verified in the image) and prints the full URL; the sed class `[^/@ ]` cannot match,
    so the whole password is logged every 5 s. Fix: in the guard, refuse a URL where an `@` appears after the first
    `/` that follows `://` (i.e. unencoded `/` or `@` in credentials), telling the user to percent-encode."""
    out, _ = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": "rtsp://admin:pa/ss123@10.9.9.9:554/s"})
    assert "Not connected" in out and "(REAL camera" not in out      # fixed: refused by the guard
    assert "ss123" not in out


def test_refused_url_still_gets_real_badge(site, fake, tmp_path, monkeypatch):
    """LOW. docker-compose.yml:44-47 sets VP_CAMn_REAL from "URL non-empty" while the bridge (cameras.sh:30-31) may
    refuse the URL. Result: console shows REAL (index.html:191) and the start-up audit lists the camera as real
    (main.py:107) although nothing is connected (tile NO VIDEO, nothing real recorded). Misleads operators/audit.
    Fix: derive the flag from the same validation (e.g. vpatrol re-checks scheme/characters is impossible without
    the URL; instead have the bridge publish a status file or label the audit entry "configured", not "real")."""
    url = "http://10.9.9.9/stream"                      # refused by the bridge (wrong scheme)
    (tmp_path / "b").mkdir()
    out, calls = run_bridge(tmp_path / "b", {**ON, "VP_CAM1_URL": url})
    assert "Not connected" in out and url not in calls
    monkeypatch.setenv("VP_REAL_FOOTAGE_OK", "yes")
    monkeypatch.setenv("VP_CAM1_REAL", "1")               # what compose's ${VP_CAM1_URL:+1} yields for that URL
    store = Store(tmp_path / "r.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    cams = TestClient(create_app(site, fake, store, eng, tmp_path / "sn")).get("/api/status").json()["cameras"]
    assert {c["id"]: c["real"] for c in cams}["cam1"] is False


@pytest.mark.skipif(not shutil.which("unshare") or subprocess.run(["unshare", "-fp", "true"]).returncode != 0,
                    reason="needs unshare -p (root)")
def test_bridge_as_pid1_ignores_sigterm(tmp_path):
    """LOW (also affects the simulated clips, likely pre-existing). deploy/cameras.sh:41 ends with `wait` and traps
    nothing; as container PID 1, dash ignores SIGTERM, so `docker compose stop/down` waits 10 s and SIGKILLs
    (reproduced in linuxserver/ffmpeg with --network none: stop took 10.06 s, exit 137). Children (ffmpeg reading a
    real camera) are killed, not stopped cleanly. Fix: `trap 'kill 0' TERM INT` before the loop, or `init: true`
    on the cameras service."""
    assert pid1_sigterm_exit_seconds(tmp_path) is not None
