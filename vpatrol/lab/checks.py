"""Facts for the course page, derived only from the audit log (never from anything the client sent).

Names are stable: the learning page ticks steps from them. No personal data: no actor names, notes,
times of day or camera names in the output; events carry only a sequence number and a name.
"""
from __future__ import annotations

from typing import Any

from vpatrol.lab.scenarios import ScenarioDef
from vpatrol.store.db import Store

MAX_EVENTS = 200


def _event_names(e: dict[str, Any]) -> list[str]:
    a, d = e["action"], e["data"]
    if a == "lab_started":
        return ["lab_started"]
    if a == "lab_reset":
        return ["lab_reset"]
    if a in ("scenario_started", "scenario_ended"):
        return [f"{a}:{d.get('name')}"]
    if a == "alert_raised":
        return ["alert_raised"] + (["camera_offline_alert"] if d.get("check") == "camera_online" else [])
    if a in ("alert_acknowledged", "alert_resolved"):
        return [a]
    if a == "round_finished" and d.get("status") in ("all_clear", "exceptions"):
        return ["round_completed"]
    if a == "clock_simulated" and float(d.get("speed", 1)) > 1:
        return ["clock_fast_forward"]
    if a == "checkpoint":
        for r in d.get("results", []):
            if not r.get("passed") and str(r.get("check", "")).startswith("zone_empty") \
                    and " detected in " in str(r.get("detail", "")):
                return ["detection_seen"]
    return []


def _caused_by(sc: ScenarioDef, camera: str, check: str) -> bool:
    """Could this alert be a consequence of the scenario? (so an alert from another scenario doesn't count)"""
    cam = camera.split(":")[0]
    if sc.offline:
        return check == "camera_online" and cam in sc.offline
    return cam in sc.detections and check != "camera_online"


def compute(store: Store, scenarios: dict[str, ScenarioDef]) -> dict[str, Any]:
    scenario_names = list(scenarios)
    timeline: list[tuple[int, str]] = []   # (audit id, event name)
    alerts: list[tuple[int, str, str]] = []  # (audit id, camera, check)
    for e in store.audit_events():
        for n in _event_names(e):
            timeline.append((e["id"], n))
        if e["action"] == "alert_raised":
            alerts.append((e["id"], str(e["data"].get("camera", "")), str(e["data"].get("check", ""))))
    names = {n for _, n in timeline}

    def last_id(name: str) -> int | None:
        ids = [i for i, n in timeline if n == name]
        return ids[-1] if ids else None

    facts: list[tuple[str, bool]] = [
        ("lab_started", "lab_started" in names),
        ("detection_seen", "detection_seen" in names),
        ("alert_raised", "alert_raised" in names),
        ("alert_acknowledged", "alert_acknowledged" in names),
        ("camera_offline_alert", "camera_offline_alert" in names),
        ("round_completed", "round_completed" in names),
        ("fast_forward_used", "clock_fast_forward" in names),
    ]
    for s in scenario_names:
        facts.append((f"scenario_started:{s}", f"scenario_started:{s}" in names))
    # order: an alert this scenario can cause was raised AFTER its latest start (not before it)
    for s in scenario_names:
        if s == "clear":
            continue
        started = last_id(f"scenario_started:{s}")
        facts.append((f"alert_after_scenario:{s}", started is not None and any(
            i > started and _caused_by(scenarios[s], cam, chk) for i, cam, chk in alerts)))

    events = [{"seq": k + 1, "event": n} for k, (_, n) in enumerate(timeline)][-MAX_EVENTS:]
    return {"checks": [{"name": n, "ok": ok} for n, ok in facts], "events": events}
