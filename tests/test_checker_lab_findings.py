"""Checker findings for lab mode (pass 4). Each test fails on the code as submitted."""
from __future__ import annotations

import fnmatch
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.detection.scripted import ScriptedDetector, check_feed_url
from vpatrol.lab.api import LabContext
from vpatrol.lab.camera_feed import make_server
from vpatrol.lab.scenarios import ScenarioRunner
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
STILLS = ROOT / "lab" / "stills"
TOKEN = "k" * 24


@pytest.fixture
def lab(site, tmp_path):
    store = Store(tmp_path / "l.db")
    runner = ScenarioRunner(store)
    det = ScriptedDetector(site, runner, stills_dir=STILLS)
    det.start()
    eng = PatrolEngine(site, det, store, tmp_path / "snaps", time_scale=0.0)
    client = TestClient(create_app(site, det, store, eng, tmp_path / "snaps", LabContext(TOKEN, runner)),
                        headers={"X-Lab-Token": TOKEN})
    store.audit("lab", "lab_started", {"detector": "scripted"})
    return client, eng, store, runner, det


def _wait(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---- F1: VP_FEED_URL guard accepts public addresses written without a dot --------------------------------
@pytest.mark.parametrize("url", [
    "http://[2001:4860:4860::8888]:80",   # public IPv6 literal: no "." in it
    "http://134744072:80",                # 8.8.8.8 as one decimal number
    "http://0x08080808:80",               # 8.8.8.8 in hex
])
def test_checker_lab_feed_url_rejects_dotless_public_addresses(url):
    with pytest.raises(ValueError):
        check_feed_url(url)


def test_checker_lab_dotless_numbers_really_are_ip_addresses():
    # proof that the URLs above are public IPs to the C resolver (numeric parse only, no DNS, no network)
    assert socket.inet_aton("134744072") == socket.inet_aton("8.8.8.8")
    assert socket.inet_aton("0x08080808") == socket.inet_aton("8.8.8.8")


# ---- F2: the feed poller honours HTTP(S)_PROXY from the environment --------------------------------------
def test_checker_lab_feed_poller_ignores_proxy_environment(site, tmp_path, monkeypatch):
    """Docker injects HTTP_PROXY/HTTPS_PROXY into containers when the host has a proxy configured
    (~/.docker/config.json "proxies"). httpx trusts them by default, so the feed requests leave the
    lab network through the proxy. Here a local fake proxy shows the request goes to it."""
    for v in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(v, raising=False)
    seen: list[bytes] = []
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(8)
    lsock.settimeout(0.2)
    stop = threading.Event()

    def proxy():
        while not stop.is_set():
            try:
                conn, _ = lsock.accept()
            except OSError:
                continue
            conn.settimeout(1)
            try:
                seen.append(conn.recv(4096))
            except OSError:
                pass
            conn.close()
    threading.Thread(target=proxy, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{lsock.getsockname()[1]}")
    real_gai = socket.getaddrinfo

    def no_dns(host, *a, **k):  # if the proxy is (correctly) ignored, never resolve the service name for real
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise socket.gaierror("checker: DNS blocked in test")
        return real_gai(host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    runner = ScenarioRunner(Store(tmp_path / "p.db"))
    det = ScriptedDetector(site, runner, stills_dir=STILLS, feed_url="http://camera-feed:8090", poll_s=0.05)
    det.start()
    try:
        _wait(lambda: bool(seen), 2.0)
    finally:
        det.stop()
        stop.set()
        lsock.close()
    assert not seen, f"feed request was sent to the proxy: {seen[0][:60]!r}"


# ---- F3: state changed by API calls during a reset survives it, with its audit entry wiped -------------
def _reset_with_concurrent(c, store, monkeypatch, calls):
    real_reset = store.reset
    done = threading.Event()

    def concurrent():
        for method, url, body in calls:
            getattr(c, method)(url, json=body)
        done.set()

    def reset_with_race():
        threading.Thread(target=concurrent, daemon=True).start()
        done.wait(2.0)        # a reset that serialises these calls makes them wait until it has finished
        real_reset()
    monkeypatch.setattr(store, "reset", reset_with_race)
    assert c.post("/api/lab/reset").status_code == 200
    assert done.wait(5.0)


def test_checker_lab_scenario_started_during_reset_is_not_orphaned(lab, monkeypatch):
    c, eng, store, runner, _ = lab
    _reset_with_concurrent(c, store, monkeypatch, [("post", "/api/lab/scenarios/person_at_gate", None)])
    started = [e["data"]["name"] for e in store.audit_events({"scenario_started"})]
    # invariant: a scenario that is running has its start in the audit log (else checks say "not started"
    # while every new start answers 409)
    assert runner.running() is None or "person_at_gate" in started, \
        f"running={runner.running()} but audit after reset has no start: {started}"


def test_checker_lab_clock_set_during_reset_is_not_orphaned(lab, monkeypatch):
    c, eng, store, runner, _ = lab
    _reset_with_concurrent(c, store, monkeypatch, [("post", "/api/clock", {"simulate": "02:00"})])
    assert not eng.clock.simulated or store.audit_events({"clock_simulated"}), \
        "clock is simulated after reset but the audit log has no clock_simulated entry"


# ---- F4: alert_after_scenario:<s> ticks for any alert, even one another scenario caused ----------------
def test_checker_lab_alert_after_camera_offline_needs_an_offline_alert(lab, site):
    c, eng, store, runner, _ = lab
    assert c.post("/api/lab/scenarios/camera_offline").status_code == 200
    assert c.post("/api/lab/scenarios/clear").status_code == 200      # stopped before any patrol saw it
    assert c.post("/api/lab/scenarios/person_at_gate").status_code == 200
    eng.run_round(eng._tour(site.tours[0].id))
    k = {x["name"]: x["ok"] for x in c.get("/api/lab/checks").json()["checks"]}
    assert not k["camera_offline_alert"]          # no camera ever went offline in a patrol
    assert not k["alert_after_scenario:camera_offline"], "ticked by the person alert of a different scenario"


# ---- F5: a malformed body gets 422 before the token is checked ---------------------------------------
def test_checker_lab_bad_body_without_token_is_401_not_422(lab):
    bare = TestClient(lab[0].app)
    r = bare.post("/api/lab/scenarios/person_at_gate", content=b"{not json",
                  headers={"Content-Type": "application/json"})
    assert r.status_code == 401, (r.status_code, r.text)


# ---- F6: camera feed keeps idle connections (and their threads) forever --------------------------------
def test_checker_lab_camera_feed_drops_idle_clients():
    srv = make_server(STILLS, 0, "127.0.0.1")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    socks = []
    try:
        before = threading.active_count()
        for _ in range(20):
            s = socket.create_connection(srv.server_address)
            s.sendall(b"GET /cam1.jpg HTTP/1.1\r\n")   # never finishes the request
            socks.append(s)
        assert _wait(lambda: threading.active_count() >= before + 20, 2.0)
        assert srv.RequestHandlerClass.timeout is not None, "no read timeout: one thread per idle client forever"
    finally:
        for s in socks:
            s.close()
        srv.shutdown()
        srv.server_close()


# ---- F7: secrets tracked in git and copied into the image ---------------------------------------------
def _git_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return out.split()


def test_checker_lab_no_secret_files_tracked_in_git():
    tracked = [f for f in _git_files() if Path(f).name in (".jwt_secret", ".env") or f.endswith(".db")]
    assert tracked == [], f"secret files tracked in git (repo may become public): {tracked}"


def _dockerignored(path: str, patterns: list[str]) -> bool:
    parts = path.split("/")
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    return any(fnmatch.fnmatch(p, pat) or fnmatch.fnmatch(p, pat.replace("**/", "*/"))
               for pat in patterns for p in prefixes)


def test_checker_lab_image_does_not_include_frigate_secret_or_database():
    patterns = [ln.strip().rstrip("/") for ln in (ROOT / ".dockerignore").read_text().splitlines()
                if ln.strip() and not ln.startswith("#")]
    assert "COPY deploy ./deploy" in (ROOT / "Dockerfile").read_text()
    leaked = [p for p in ("deploy/frigate/.jwt_secret", "deploy/frigate/frigate.db", "deploy/frigate/backup.db")
              if not _dockerignored(p, patterns)]
    assert leaked == [], f"copied into the (lab) image by COPY deploy: {leaked}"
