"""Checker 3 (whole codebase, operations: Windows/Docker Desktop, first install, long run).

Every test here FAILS on the current code and proves one finding. Nothing connects to a real camera or host:
MQTT is tried on 127.0.0.1 only, `docker compose config` only parses files (no daemon needed).
"""
import shutil
import socket
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())

needs_compose = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0,
    reason="docker compose CLI not available")


def compose_hash(tmp_path: Path, env_text: str | None, service: str) -> str:
    d = tmp_path / ("p" + str(abs(hash(env_text))))
    d.mkdir()
    shutil.copy(ROOT / "docker-compose.yml", d / "docker-compose.yml")
    if env_text is not None:
        (d / ".env").write_text(env_text)
    out = subprocess.run(["docker", "compose", "config", "--hash", service], cwd=d, capture_output=True,
                         text=True, timeout=60, env={"PATH": "/usr/bin:/bin:/usr/local/bin"})
    assert out.returncode == 0, out.stderr
    return out.stdout.split()[1]


# ---- F1: REAL camera list is read once at start-up, and Compose never restarts the app for camera changes ----

def test_f1_real_badge_follows_the_bridge_without_an_app_restart(site, fake, tmp_path, monkeypatch):
    """README 'Real cameras' step 3: set VP_CAM1_URL + VP_REAL_FOOTAGE_OK in .env, `docker compose up -d --build`,
    then 'check that the tile shows the camera with a REAL badge'. Only the `cameras` container is recreated (see
    the next test); the running app keeps the list it read when it started, so the badge never appears (and when the
    camera is switched back to simulated, REAL and real PTZ stay on for it)."""
    state = tmp_path / "real_cameras"
    state.write_text("")                                   # app started while everything was simulated
    monkeypatch.setenv("VP_BRIDGE_STATE", str(state))
    store = Store(tmp_path / "p.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    client = TestClient(create_app(site, fake, store, eng, tmp_path / "sn"))
    state.write_text("cam1\n")                             # the recreated bridge really connected cam1
    cams = {c["id"]: c["real"] for c in client.get("/api/status").json()["cameras"]}
    assert cams["cam1"] is True, "console still shows cam1 as simulated until vpatrol is restarted by hand"


@pytest.mark.skip(reason="fixed another way (builder note): the app re-reads the bridge's camera list on every request "
                   "and live PTZ checks it, so recreating the app is not needed")
@needs_compose
def test_f1_compose_recreates_the_app_when_a_camera_is_switched_to_real(tmp_path):
    """Compose recreates a container only when its own config hash changes. The camera variables are (on purpose)
    not given to vpatrol, so its hash is identical and `docker compose up -d --build` leaves the old app running."""
    before = compose_hash(tmp_path, None, "vpatrol")
    after = compose_hash(tmp_path, "VP_REAL_FOOTAGE_OK=yes\nVP_CAM1_URL=rtsp://u:p@10.0.0.2/s\n", "vpatrol")
    assert before != after, "vpatrol is not recreated, so it never re-reads /state/real_cameras"


# ---- F2: VP_COOKIE_SECURE is documented as a .env setting but Compose never passes it to the app ----

def test_f2_cookie_secure_from_env_file_reaches_the_app():
    readme = (ROOT / "README.md").read_text()
    assert "set `VP_COOKIE_SECURE=1` in `.env`" in readme          # what the owner is told to do
    env = COMPOSE["services"]["vpatrol"]["environment"]
    assert "VP_COOKIE_SECURE" in env, "the .env value is never passed into the vpatrol container: no effect"


@needs_compose
def test_f2_cookie_secure_in_rendered_compose(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    shutil.copy(ROOT / "docker-compose.yml", d / "docker-compose.yml")
    (d / ".env").write_text("VP_COOKIE_SECURE=1\n")
    out = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=d, capture_output=True, text=True,
                         timeout=60, env={"PATH": "/usr/bin:/bin:/usr/local/bin"})
    import json
    env = json.loads(out.stdout)["services"]["vpatrol"]["environment"]
    assert env.get("VP_COOKIE_SECURE") == "1"


# ---- F3: the console crashes at start-up when the MQTT broker is not reachable yet ----

def test_f3_frigate_detector_start_survives_mqtt_down(site, tmp_path):
    """FrigateDetector.start() calls paho's blocking connect(); with the broker down (Docker Desktop restarting
    containers after a Windows reboot ignores depends_on, or `mqtt` is restarting) it raises, main() dies and the
    console crash-loops. The lite detector already handles this ('continuing without it')."""
    s = socket.socket()
    if s.connect_ex(("127.0.0.1", 1883)) == 0:
        s.close()
        pytest.skip("something listens on 127.0.0.1:1883 here")
    s.close()
    from vpatrol.detection.frigate import FrigateDetector
    dims = tmp_path / "dims.json"
    dims.write_text('{"cam1": [768, 432], "cam2": [768, 432], "cam3": [768, 432], "cam4": [720, 404]}')
    site.rtsp_base = "rtsp://127.0.0.1:1"                  # closed port: frame workers just retry
    det = FrigateDetector(site, mqtt_host="127.0.0.1", dims_file=str(dims))
    try:
        det.start()                                         # raises ConnectionRefusedError today
    finally:
        det.stop()
    assert det.state(site.cameras[0].id).online is False    # wanted: cameras offline, console up, MQTT retried


# ---- F4: container logs grow without limit ----

def test_f4_long_running_services_rotate_their_logs():
    """No service has `logging:` options and Docker Desktop's default json-file driver has no max-size, so the
    logs of a stack meant to run for months (Frigate, the ffmpeg bridge restarting every 2 s while MediaMTX is
    down, OpenCV/FFmpeg reconnect errors in vpatrol) grow until the WSL2 disk is full."""
    missing = [n for n, s in COMPOSE["services"].items()
               if "max-size" not in str((s.get("logging") or {}).get("options", {}))]
    assert not missing, f"no log rotation for: {missing}"


# ---- F5: Frigate image is unpinned while its config file lives in the git checkout and Frigate rewrites it ----

def test_f5_frigate_image_pinned_to_the_config_version():
    """deploy/frigate/config.yml carries `version: 0.18-0` written by Frigate's config migration (the checkout also
    holds Frigate's backup_config.yaml from that rewrite). With `:stable`, the next Frigate release migrates and
    rewrites this TRACKED file through the bind mount, so David's next `git pull` that touches it aborts with
    'local changes would be overwritten'."""
    cfg = yaml.safe_load((ROOT / "deploy" / "frigate" / "config.yml").read_text())
    image = COMPOSE["services"]["frigate"]["image"]
    major_minor = str(cfg["version"]).split("-")[0]
    assert f":{major_minor}" in image, f"{image} is not pinned to Frigate {major_minor}"
