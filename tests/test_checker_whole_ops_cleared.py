"""Checker 3 (whole codebase, operations): risks that were tried and are handled. Every test here PASSES.

Offline only: a local `git clone` of this repo, /bin/sh with a stub ffmpeg, `docker compose config` (no daemon).
"""
import json
import logging
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
CONTAINER_FILES = ["deploy/cameras.sh", "sim/start_cameras.sh", "deploy/frigate/config.yml", "docker-compose.yml",
                   "docker-compose.lab.yml", "Dockerfile", "config/site.yaml", "deploy/test/docker-compose.fakecam.yml"]
PATH_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin"}

needs_compose = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0,
    reason="docker compose CLI not available")


def run_bridge(script_text: str, tmp_path: Path, env: dict[str, str]) -> str:
    foot = tmp_path / "footage"
    foot.mkdir(exist_ok=True)
    (foot / "cam1_a.mp4").write_bytes(b"x")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "ffmpeg"
    stub.write_text("#!/bin/sh\nsleep 30\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    script = tmp_path / "cameras.sh"
    script.write_bytes(script_text.replace("cd /footage", f"cd {foot}").encode())
    e = {"PATH": f"{bindir}:{os.environ['PATH']}", "VP_BRIDGE_STATE": str(tmp_path / "state"), **env}
    out = subprocess.run(["timeout", "2", "/bin/sh", str(script)], env=e, capture_output=True, text=True, timeout=15)
    return out.stdout + out.stderr


def test_crlf_bridge_script_would_break_so_lf_matters(tmp_path):
    """Why the line endings matter: a CRLF copy of cameras.sh does not run under sh (dash)."""
    crlf = (ROOT / "deploy" / "cameras.sh").read_text().replace("\n", "\r\n")
    out = run_bridge(crlf, tmp_path, {})
    assert "(simulated clip)" not in out


def test_windows_autocrlf_checkout_keeps_container_files_lf_and_bridge_runs(tmp_path):
    """Git for Windows default core.autocrlf=true: .gitattributes forces eol=lf for *.sh, *.yml, *.yaml and the
    Dockerfile, so files mounted or copied into Linux containers stay LF and the bridge starts."""
    dst = tmp_path / "clone"
    r = subprocess.run(["git", "-c", "core.autocrlf=true", "clone", "-q", str(ROOT), str(dst)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert b"\r\n" in (dst / "vpatrol" / "main.py").read_bytes()    # the clone really is a CRLF checkout
    for f in CONTAINER_FILES:
        assert b"\r" not in (dst / f).read_bytes(), f
    assert b"\r\n" in (dst / ".env.example").read_bytes()      # CRLF here, handled by Compose (next test)
    out = run_bridge((dst / "deploy" / "cameras.sh").read_text(), tmp_path, {})
    assert "cam1 -> rtsp://mediamtx:8554/cam1 (simulated clip)" in out


@needs_compose
def test_crlf_env_file_values_are_stripped_by_compose(tmp_path):
    """.env copied from a CRLF .env.example: Compose drops the trailing CR from every value, so 'yes\\r',
    passwords, chat ids and URLs reach the containers clean."""
    d = tmp_path / "c"
    d.mkdir()
    shutil.copy(ROOT / "docker-compose.yml", d / "docker-compose.yml")
    (d / ".env").write_bytes(b"VP_REAL_FOOTAGE_OK=yes\r\nVP_CAM1_URL=rtsp://u:p@10.0.0.2/s\r\n"
                             b"VP_SMTP_PASSWORD=abc\r\nVP_TELEGRAM_CHATS=1,2\r\nVP_RETENTION_DAYS=30\r\n"
                             b"VP_REPORT_TIME=07:00\r\nVP_REAL_PTZ_OK=yes\r\n")
    out = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=d, capture_output=True, text=True,
                         timeout=60, env=PATH_ENV)
    assert out.returncode == 0, out.stderr
    svc = json.loads(out.stdout)["services"]
    assert svc["cameras"]["environment"]["VP_REAL_FOOTAGE_OK"] == "yes"
    assert svc["cameras"]["environment"]["VP_CAM1_URL"] == "rtsp://u:p@10.0.0.2/s"
    env = svc["vpatrol"]["environment"]
    assert (env["VP_SMTP_PASSWORD"], env["VP_TELEGRAM_CHATS"], env["VP_RETENTION_DAYS"], env["VP_REPORT_TIME"],
            env["VP_REAL_PTZ_OK"]) == ("abc", "1,2", "30", "07:00", "yes")


@needs_compose
def test_compose_config_valid_without_env_file(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    shutil.copy(ROOT / "docker-compose.yml", d / "docker-compose.yml")
    out = subprocess.run(["docker", "compose", "config", "-q"], cwd=d, capture_output=True, text=True, timeout=60,
                         env=PATH_ENV)
    assert out.returncode == 0, out.stderr


def test_bridge_script_run_through_sh_so_lost_exec_bit_is_harmless():
    assert COMPOSE["services"]["cameras"]["entrypoint"] == ["/bin/sh", "/deploy/cameras.sh"]


def test_app_data_is_a_named_volume_not_a_windows_bind_mount():
    """SQLite, snapshots and reference pictures live in a named volume (ext4 inside WSL2), so NTFS case
    folding, reserved names (CON, NUL...), long paths and SQLite locking on bind mounts do not apply. The image
    runs as root (no USER), so the volume's ownership cannot block writes."""
    vols = COMPOSE["services"]["vpatrol"]["volumes"]
    assert "vpatrol-data:/app/var" in vols and "vpatrol-data" in COMPOSE["volumes"]
    assert "USER" not in (ROOT / "Dockerfile").read_text()


def test_rounds_cut_off_by_a_restart_are_closed_on_next_start(tmp_path):
    s = Store(tmp_path / "p.db")
    rid = s.start_round("t1", "Mon 01:00")
    del s
    s2 = Store(tmp_path / "p.db")                          # container restarted mid-round
    assert [r["status"] for r in s2.rounds() if r["id"] == rid] == ["interrupted"]
    assert s2.verify_audit()["ok"]


def test_readme_first_start_log_line_matches(tmp_path, caplog):
    from vpatrol.auth.service import AuthService
    with caplog.at_level(logging.WARNING, logger="auth"):
        AuthService(Store(tmp_path / "a.db"))
    line = next(r.getMessage() for r in caplog.records if "FIRST-TIME SETUP" in r.getMessage())
    assert line.startswith("FIRST-TIME SETUP") and "setup code: " in line
    assert "`FIRST-TIME SETUP ... setup code: ...`" in (ROOT / "README.md").read_text()


def test_mqtt_lost_mid_run_marks_cameras_offline(site, tmp_path):
    """With MQTT disconnected (or Frigate not 'online'), detections are not trusted: cameras show offline, so
    rounds raise camera_online exceptions instead of reporting an all-clear on stale data."""
    from vpatrol.detection.frigate import FrigateDetector
    dims = tmp_path / "dims.json"
    dims.write_text('{"cam1": [768, 432], "cam2": [768, 432], "cam3": [768, 432], "cam4": [720, 404]}')
    det = FrigateDetector(site, mqtt_host="127.0.0.1", dims_file=str(dims))   # never started: not connected
    w = det._frames["cam1"]
    import time

    import numpy as np
    with w.lock:
        w.latest, w.last_frame_at = np.zeros((4, 4, 3), np.uint8), time.time()  # video itself is fresh
    det._frigate_up = True
    st = det.state("cam1")
    assert st.online is False and st.detections == []
