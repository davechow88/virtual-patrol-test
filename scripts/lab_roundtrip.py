"""End-to-end check of lab mode against a real stack (Docker Compose).

    python scripts/lab_roundtrip.py [--no-start] [--no-build] [--keep] [--idle-seconds 60]

Starts docker-compose.lab.yml (unless --no-start), then plays Session 1 and 2 of the course, a fast-forwarded
patrol and a reset, printing PASS/FAIL per step. Exit code 1 if anything fails. Also measures idle CPU/memory
of the lab and the reset time.

The lab token comes from VP_LAB_TOKEN, or a random one is made for this run. It is never printed.
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker-compose.lab.yml")]
failures: list[str] = []
ap = argparse.ArgumentParser()
ap.add_argument("--base", default="http://localhost:8080")
ap.add_argument("--no-start", action="store_true", help="use a lab stack that is already running")
ap.add_argument("--no-build", action="store_true", help="do not rebuild images when starting")
ap.add_argument("--keep", action="store_true", help="leave the stack running at the end")
ap.add_argument("--idle-seconds", type=int, default=60, help="how long to sample idle CPU/memory (0 = skip)")
args = ap.parse_args()
TOKEN = os.environ.get("VP_LAB_TOKEN") or secrets.token_urlsafe(24)
ENV = {**os.environ, "VP_LAB_TOKEN": TOKEN}
http = httpx.Client(base_url=args.base, timeout=30)
lab = {"X-Lab-Token": TOKEN}


def check(ok: bool, what: str) -> bool:
    print(("PASS  " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failures.append(what)
    return ok


def wait(cond, timeout: float = 90.0, every: float = 1.0) -> bool:  # noqa: ANN001
    end = time.time() + timeout
    while time.time() < end:
        try:
            if cond():
                return True
        except httpx.HTTPError:
            pass
        time.sleep(every)
    return False


def compose(*a: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*COMPOSE, *a], env=ENV, capture_output=True, text=True, cwd=ROOT)


def get(url: str, **kw: Any) -> Any:
    return http.get(url, **kw).json()


def cameras_online() -> list[bool]:
    return [c["online"] for c in get("/api/status")["cameras"]]


def run_round(tour: str = "night_round") -> dict[str, Any]:
    before = max((r["id"] for r in get("/api/rounds?limit=1")), default=0)
    http.post(f"/api/tours/{tour}/run").raise_for_status()
    got: dict[str, Any] = {}

    def done() -> bool:
        for r in get("/api/rounds?limit=5"):
            if r["id"] > before and r["tour"] == tour and r["status"] != "running":
                got.update(r)
                return True
        return False
    if not wait(done, 120):
        raise TimeoutError(f"{tour} round did not finish")
    return got


def checks() -> dict[str, bool]:
    return {c["name"]: c["ok"] for c in http.get("/api/lab/checks", headers=lab).json()["checks"]}


def open_alerts(camera: str | None = None) -> list[dict[str, Any]]:
    return [a for a in get("/api/alerts") if a["status"] == "open" and (camera is None or a["camera"] == camera)]


def sample_idle(seconds: int) -> None:
    ids = subprocess.run([*COMPOSE, "ps", "-q"], env=ENV, capture_output=True, text=True, cwd=ROOT).stdout.split()
    cpu: dict[str, list[float]] = {}
    mem: dict[str, float] = {}
    end = time.time() + seconds
    while time.time() < end:
        fmt = "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}"
        out = subprocess.run(["docker", "stats", "--no-stream", "--format", fmt, *ids],
                             capture_output=True, text=True).stdout
        for line in out.strip().splitlines():
            name, c, m = line.split("|")
            cpu.setdefault(name, []).append(float(c.rstrip("%")))
            used = m.split("/")[0].strip()
            val = float(re.sub(r"[^\d.]", "", used))
            mem[name] = max(mem.get(name, 0), val * (1024 if "GiB" in used else 1 / 1024 if "kiB" in used else 1))
        time.sleep(3)
    total_cpu = sum(sum(v) / len(v) for v in cpu.values())
    total_mem = sum(mem.values())
    for n in cpu:
        print(f"      {n}: avg CPU {sum(cpu[n]) / len(cpu[n]):.1f}%  peak memory {mem[n]:.0f} MiB")
    print(f"MEASURED idle lab ({seconds}s, scheduled patrol running, nobody using it): "
          f"avg CPU {total_cpu:.1f}% of one core, peak memory {total_mem:.0f} MiB total")
    check(total_cpu < 100 and total_mem < 1536, "idle lab within budget (1 vCPU, 1.5 GB)")


def main() -> int:
    if not args.no_start:
        r = compose("up", "-d", *(["--no-build"] if args.no_build else ["--build"]))
        check(r.returncode == 0, "lab stack started (docker compose up)")
        if r.returncode:
            print(r.stderr[-500:])
            return 1
    up = wait(lambda: len(cameras_online()) == 4 and all(cameras_online()), 90)
    if not check(up, "console up, 4 cameras online"):
        return 1
    check(http.get("/api/lab/checks").status_code == 401, "lab endpoints refuse without the token")
    check(http.get("/api/lab/checks", headers={"X-Lab-Token": "wrong"}).status_code == 401, "...and with a wrong one")
    k = checks()
    check(k["lab_started"] and not k["alert_raised"], "lab_started is true, nothing else yet")

    run_round()
    check(not open_alerts(), "a fresh lab patrols clean (no exceptions before anything is injected)")

    print("-- Session 1: inject a person, the engine raises the alert, acknowledge it")
    check(http.post("/api/lab/scenarios/person_at_gate", headers=lab).status_code == 200, "person_at_gate started")
    busy = http.post("/api/lab/scenarios/camera_offline", headers=lab)
    check(busy.status_code == 409, "second scenario refused (409)")
    run_round()
    got = wait(lambda: bool(open_alerts("cam2")), 30)
    check(got, "alert raised on cam2 by the engine")
    k = checks()
    check(k["detection_seen"] and k["alert_raised"] and k["alert_after_scenario:person_at_gate"],
          "checks: detection_seen, alert_raised, alert raised after the scenario started")
    check(not k["alert_acknowledged"], "checks: not acknowledged yet")
    alert = open_alerts("cam2")[0] if got else {"id": 0, "snapshot": None}
    if alert.get("snapshot"):
        check(http.get(f"/snapshots/{alert['snapshot']}").status_code == 200, "alert snapshot is viewable")
    check(http.post(f"/api/alerts/{alert['id']}/ack", json={"by": "learner", "note": "checked"}).status_code == 200,
          "alert acknowledged")
    check(checks()["alert_acknowledged"], "checks: alert_acknowledged now true")
    http.post("/api/lab/scenarios/clear", headers=lab)
    run_round()
    check(not open_alerts("cam2"), "after 'clear' and a patrol, the cam2 exception is closed")

    print("-- Session 2: stop the camera container, see it break, start it again")
    check(http.get("/api/cameras/cam1/live.jpg").status_code == 200, "cam1 live picture works")
    r = compose("stop", "camera-feed")
    check(r.returncode == 0, "camera-feed container stopped")
    check(wait(lambda: not any(cameras_online()), 40), "all cameras show offline in the console")
    check(http.get("/api/cameras/cam1/live.jpg").status_code == 503, "live picture gone (503)")
    run_round()
    check(wait(lambda: len(open_alerts()) >= 4, 30) and any(a["check_name"] == "camera_online" for a in open_alerts()),
          "camera_online exceptions raised")
    check(checks()["camera_offline_alert"], "checks: camera_offline_alert true")
    r = compose("start", "camera-feed")
    check(r.returncode == 0, "camera-feed container started")
    check(wait(lambda: all(cameras_online()), 40), "cameras back online")
    check(http.get("/api/cameras/cam1/live.jpg").status_code == 200, "live picture back")
    run_round()
    check(not open_alerts(), "next patrol closes the exceptions (recovery confirmed)")
    http.post("/api/lab/scenarios/camera_offline", headers=lab)
    run_round()
    check(any(a["camera"] == "cam1" and a["check_name"] == "camera_online" for a in open_alerts()),
          "camera_offline scenario raises a cam1 exception")
    http.post("/api/lab/scenarios/clear", headers=lab)
    run_round()

    print("-- Fast-forward patrol")
    r = http.post("/api/clock", headers=lab, json={"simulate": "21:00", "speed": 600, "by": "launcher"})
    check(r.status_code == 200, "clock set to 21:00 at 600x")
    t1 = re.search(r"(\d\d):(\d\d):(\d\d)$", get("/api/schedule")["site_time"])
    time.sleep(3)
    s = get("/api/schedule")
    t2 = re.search(r"(\d\d):(\d\d):(\d\d)$", s["site_time"])
    mins = lambda m: int(m.group(1)) * 60 + int(m.group(2))  # noqa: E731
    check(bool(t1 and t2) and (mins(t2) - mins(t1)) % 1440 >= 20 and s["simulated"],
          "site clock advanced 20+ simulated minutes in about 3 real seconds")
    rd = run_round()
    check(rd["status"] in ("all_clear", "exceptions") and "×600" in (rd["site_time"] or ""),
          f"fast-forwarded patrol completed ({rd['site_time']})")
    check(checks()["fast_forward_used"], "checks: fast_forward_used")

    print("-- Reset")
    old_snap = next((c["snapshot"] for c in rd["checkpoints"] if c["snapshot"]), None)
    t0 = time.monotonic()
    r = http.post("/api/lab/reset", headers=lab)
    took = time.monotonic() - t0
    check(r.status_code == 200, "reset accepted")
    print(f"MEASURED reset time: {took:.2f} s (server says {r.json().get('took_s')} s)")
    check(took < 5, "reset under 5 seconds")
    check(get("/api/rounds?limit=50") == [] and get("/api/alerts") == [], "no rounds or alerts left")
    check(old_snap is None or http.get(f"/snapshots/{old_snap}").status_code == 404, "old snapshots gone")
    a = get("/api/audit?limit=1000")
    check(a["integrity"]["ok"] and [e["action"] for e in a["entries"]] == ["lab_started", "lab_reset"],
          "audit chain is fresh and verifies (lab_reset, lab_started only)")
    k = checks()
    check(k.pop("lab_started") and not any(k.values()), "checks: only lab_started is true")
    check(not get("/api/schedule")["simulated"], "clock back to real time")
    check(get("/api/lab/scenarios", headers=lab)["running"] is None, "no scenario running")
    run_round()
    check(len(get("/api/rounds?limit=50")) == 1, "patrol works again after reset")

    if args.idle_seconds:
        print("-- Idle footprint")
        http.post("/api/lab/reset", headers=lab)
        time.sleep(15)
        sample_idle(args.idle_seconds)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        if not args.no_start and not args.keep:
            compose("down", "-v")
    print("\nALL PASSED" if not failures and rc == 0 else f"\n{len(failures)} FAILED" if failures else "\nFAILED")
    sys.exit(rc)
