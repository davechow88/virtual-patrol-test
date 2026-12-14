"""Real-camera bridge: off unless explicitly enabled, guarded, never leaks addresses or passwords."""
import os
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.realcams import real_camera_ids
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "cameras.sh"
URL = "rtsp://admin:S3cretPw@10.9.9.9:554/stream1"


def STATE_ENV(tmp_path):  # noqa: N802
    return {"VP_BRIDGE_STATE": str(tmp_path / "real_cameras")}


def run_bridge(tmp_path, env, seconds=2):
    """Run deploy/cameras.sh against a stub ffmpeg that just records how it was called."""
    foot = tmp_path / "footage"
    foot.mkdir()
    for n in ("cam1_a", "cam2_b"):
        (foot / f"{n}.mp4").write_bytes(b"x")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.txt"
    stub = bindir / "ffmpeg"
    # the stub prints an error that contains the camera address, like real ffmpeg does
    stub.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n'
                    'for a in "$@"; do case "$a" in rtsp://*@*) echo "Error opening input file $a.";; esac; done\n'
                    'sleep 30\n')
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    script = tmp_path / "cameras.sh"
    script.write_text(SCRIPT.read_text().replace("cd /footage", f"cd {foot}"))
    e = {"PATH": f"{bindir}:{os.environ['PATH']}", **env}
    try:
        out = subprocess.run(["timeout", str(seconds), "/bin/sh", str(script)], env=e, capture_output=True,
                             text=True, timeout=seconds + 10)
        text = out.stdout + out.stderr
    except subprocess.TimeoutExpired as ex:           # pragma: no cover
        text = str(ex.stdout) + str(ex.stderr)
    return text, calls.read_text() if calls.exists() else ""


def test_default_is_all_simulated(tmp_path):
    out, calls = run_bridge(tmp_path, {})
    assert "cam1 -> rtsp://mediamtx:8554/cam1 (simulated clip)" in out and "REAL" not in out
    assert "-stream_loop" in calls and "rtsp://" not in calls.replace("rtsp://mediamtx", "")


def test_url_without_explicit_ok_is_not_connected(tmp_path):
    out, calls = run_bridge(tmp_path, {"VP_CAM1_URL": URL})
    assert "NOT connected" in out and "10.9.9.9" not in out + calls and "(REAL" not in out
    assert "cam1 -> " not in out                                  # not even the simulated clip stands in for it


@pytest.mark.parametrize("bad", ["http://10.9.9.9/s", "rtsp://u:p x@h/s", "rtsp://u:p$x@h/s", "rtsp://h/s`id`",
                                 "file:///etc/passwd", "rtsp://h/s\\x", "rtsp://u:pa/ss@h/s"])
def test_bad_urls_refused(tmp_path, bad):
    out, calls = run_bridge(tmp_path, {"VP_REAL_FOOTAGE_OK": "yes", "VP_CAM1_URL": bad})
    assert "Not connected" in out and not calls.count("-i") or "cam1 -> " not in out
    assert bad not in out and "(REAL" not in out


def test_real_camera_is_bridged_scaled_and_password_masked(tmp_path):
    out, calls = run_bridge(tmp_path, {"VP_REAL_FOOTAGE_OK": "yes", "VP_CAM1_URL": URL, "VP_CAM_WIDTH": "640",
                                       "VP_CAM_HEIGHT": "360"}, seconds=3)
    assert "cam1 -> rtsp://mediamtx:8554/cam1 (REAL camera, re-encoded to 640x360)" in out
    assert "cam2 -> rtsp://mediamtx:8554/cam2 (simulated clip)" in out        # the others stay simulated
    assert "-i " + URL in calls and "scale=640:360" in calls and "-an" in calls
    assert "S3cretPw" not in out and "rtsp://***@10.9.9.9" in out             # masked in everything that is logged


def test_urls_with_query_characters_are_accepted_and_quoted(tmp_path):
    url = "rtsp://u:p@10.9.9.9:554/cam/realmonitor?channel=1&subtype=1;x=a|b"     # Dahua style
    out, calls = run_bridge(tmp_path, {"VP_REAL_FOOTAGE_OK": "yes", "VP_CAM1_URL": url, **STATE_ENV(tmp_path)}, 3)
    assert "(REAL camera" in out and "-i " + url in calls


def test_password_with_unencoded_at_is_fully_masked(tmp_path):
    url = "rtsp://admin:p@ss123@10.9.9.9:554/s"
    out, _ = run_bridge(tmp_path, {"VP_REAL_FOOTAGE_OK": "yes", "VP_CAM1_URL": url, **STATE_ENV(tmp_path)}, 3)
    assert "ss123" not in out and "rtsp://***@10.9.9.9" in out


def test_bridge_lists_only_cameras_it_really_connected(tmp_path):
    env = {**STATE_ENV(tmp_path), "VP_REAL_FOOTAGE_OK": "yes", "VP_CAM1_URL": URL, "VP_CAM2_URL": "http://bad/x"}
    run_bridge(tmp_path, env, 3)
    assert Path(env["VP_BRIDGE_STATE"]).read_text().split() == ["cam1"]          # cam2 was refused: not listed
    env2 = {**STATE_ENV(tmp_path / "b"), "VP_CAM1_URL": URL}                       # no approval flag
    (tmp_path / "b").mkdir()
    run_bridge(tmp_path / "b", env2, 2)
    assert Path(env2["VP_BRIDGE_STATE"]).read_text().split() == []


def test_bad_size_stops_the_bridge(tmp_path):
    out, _ = run_bridge(tmp_path, {"VP_CAM_WIDTH": "7x8"})
    assert "must be numbers" in out


def test_real_camera_ids_come_from_the_bridge_file(site, tmp_path, monkeypatch):
    f = tmp_path / "real_cameras"
    assert real_camera_ids(site, f) == []                      # no file: nothing real
    f.write_text("cam1\ncam3\nnot-a-camera\n")
    assert real_camera_ids(site, f) == ["cam1", "cam3"]        # only known cameras
    monkeypatch.setenv("VP_BRIDGE_STATE", str(f))
    assert real_camera_ids(site) == ["cam1", "cam3"]
    f.write_text("")
    assert real_camera_ids(site) == []
    monkeypatch.setenv("VP_BRIDGE_STATE", str(tmp_path / "missing"))
    assert real_camera_ids(site) == []


def test_status_marks_real_cameras_and_lab_never(site, fake, tmp_path, monkeypatch):
    f = tmp_path / "real_cameras"
    f.write_text("cam2\n")
    monkeypatch.setenv("VP_BRIDGE_STATE", str(f))
    store = Store(tmp_path / "r.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    cams = TestClient(create_app(site, fake, store, eng, tmp_path / "sn")).get("/api/status").json()["cameras"]
    assert {c["id"]: c["real"] for c in cams} == {"cam1": False, "cam2": True, "cam3": False, "cam4": False}
    assert "10." not in str(cams)
    f.write_text("")                                               # bridge restarted without it: no longer real
    cams = TestClient(create_app(site, fake, store, eng, tmp_path / "sn")).get("/api/status").json()["cameras"]
    assert not any(c["real"] for c in cams)


def test_compose_gives_the_app_no_camera_addresses():
    text = (ROOT / "docker-compose.yml").read_text()
    app_part = text.split("vpatrol:", 1)[1].split("ollama:", 1)[0]
    assert "VP_CAM1_URL" not in app_part and "VP_REAL_FOOTAGE_OK" not in app_part     # not even a flag
    assert "bridge-state:/state:ro" in app_part                                       # read-only list of names
    bridge = text.split("cameras:", 1)[1].split("frigate:", 1)[0]
    assert "VP_CAM1_URL: ${VP_CAM1_URL:-}" in bridge and "bridge-state:/state" in bridge
    assert "VP_CAM1_URL" in (ROOT / ".env.example").read_text()
    assert "VP_CAM1_URL" not in (ROOT / "docker-compose.lab.yml").read_text()
