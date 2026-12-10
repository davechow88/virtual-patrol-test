"""Scenario check against a RUNNING system (dev stack or Docker Compose).

    python scripts/verify_scenarios.py [http://localhost:8080]

Uses the simulated site clock to play night, late-night and daytime patrols, then checks that
each rule ran, was skipped, or raised exceptions as the schedule says it should. Restores real
time at the end. Prints PASS/FAIL per step; exit code 1 if anything failed.
"""
from __future__ import annotations

import sys
import time
from typing import Any

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
c = httpx.Client(base_url=BASE, timeout=30)
failures: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("PASS  " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def set_clock(hhmm: str | None) -> None:
    c.post("/api/clock", json={"simulate": hhmm, "by": "verify-script"}).raise_for_status()


def run_round(tour: str) -> dict[str, Any]:
    before = max((r["id"] for r in c.get("/api/rounds", params={"limit": 1}).json()), default=0)
    c.post(f"/api/tours/{tour}/run").raise_for_status()
    deadline = time.time() + 120
    while time.time() < deadline:
        for r in c.get("/api/rounds", params={"limit": 5}).json():
            if r["id"] > before and r["tour"] == tour and r["status"] != "running":
                return dict(r)
        time.sleep(1)
    raise TimeoutError(f"{tour} round did not finish in 120 s")


def results(r: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """'camera[:preset]/check' -> result"""
    return {f"{cp['camera']}{':' + cp['preset'] if cp['preset'] else ''}/{x['check']}": x
            for cp in r["checkpoints"] for x in cp["results"]}


def main() -> int:
    s = c.get("/api/status").json()
    check(all(cam["online"] for cam in s["cameras"]), "all 4 cameras online")

    # reference picture for the escape route, as an operator would capture it
    cap = c.post("/api/references/corridor_clear/capture", json={"by": "verify-script"})
    check(cap.status_code == 200, "reference picture captured from live view")

    try:
        set_clock("02:00")
        sch = c.get("/api/schedule").json()
        on = {w["name"] for w in sch["windows"] if w["active"]}
        check(on >= {"after_hours", "late_night"} and "business_hours" not in on, f"02:00 windows open: {sorted(on)}")
        tours = {t["id"]: t["running_now"] for t in sch["tours"]}
        check(tours == {"night_round": True, "day_round": False}, f"02:00 scheduled tours: {tours}")
        r = run_round("night_round")
        res = results(r)
        check(r["site_time"].endswith("02:00 (simulated)") or "(simulated)" in r["site_time"],
              f"night round stamped with site time ({r['site_time']})")
        check(len(r["checkpoints"]) == 5 and all(cp["snapshot"] for cp in r["checkpoints"]),
              "night round visited 5 checkpoints with snapshots")
        late = res["cam2/max_count:driveway:car"]
        check(not late["skipped"], f"late-night car rule ACTIVE at 02:00 ({late['detail']})")
        check(not res["cam3/scene_matches:corridor_clear"]["skipped"]
              and "reference" in res["cam3/scene_matches:corridor_clear"]["detail"],
              f"escape-route rule judged against reference ({res['cam3/scene_matches:corridor_clear']['detail']})")

        set_clock("21:00")
        r = run_round("night_round")
        late = results(r)["cam2/max_count:driveway:car"]
        check(late["skipped"], f"late-night car rule SKIPPED at 21:00 ({late['detail']})")

        set_clock("14:00")
        sch = c.get("/api/schedule").json()
        tours = {t["id"]: t["running_now"] for t in sch["tours"]}
        check(tours == {"night_round": False, "day_round": True}, f"14:00 scheduled tours: {tours}")
        r = run_round("day_round")
        res = results(r)
        check(not any(k.endswith("zone_empty:lobby_floor") for k in res),
              "day round does not treat people in the lobby as exceptions")
        check("cam2/max_count:driveway:car" in res and not res["cam2/max_count:driveway:car"]["skipped"],
              f"day carpark capacity rule judged ({res['cam2/max_count:driveway:car']['detail']})")
    finally:
        set_clock(None)

    check(not c.get("/api/schedule").json()["simulated"], "clock restored to real time")
    audit = c.get("/api/audit", params={"limit": 50}).json()
    check(audit["integrity"]["ok"], f"audit log verifies ({audit['integrity']})")
    acts = [e["action"] for e in audit["entries"]]
    check("clock_simulated" in acts and "clock_real" in acts and "reference_captured" in acts,
          "clock changes and reference capture are in the audit log")

    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
