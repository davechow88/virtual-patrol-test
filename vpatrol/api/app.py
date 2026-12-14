"""HTTP API + operator console."""
from __future__ import annotations

import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import cv2
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from vpatrol.auth.routes import install as install_auth
from vpatrol.auth.service import AuthService
from vpatrol.contracts import SiteCfg, check_name
from vpatrol.detection.base import Detector
from vpatrol.detection.scripted import ScriptedDetector
from vpatrol.lab.api import LabContext
from vpatrol.lab.api import build_router as build_lab_router
from vpatrol.notify.base import RATE_LIMITED
from vpatrol.patrol.engine import PatrolEngine, render_view
from vpatrol.patrol.schedule import ScheduleManager
from vpatrol.realcams import real_camera_ids
from vpatrol.reports.daily import build_daily_report
from vpatrol.reports.mailer import ReportMailer
from vpatrol.retention import RetentionWorker
from vpatrol.store.db import Store

STATIC = Path(__file__).parent / "static"


class ClockBody(BaseModel):
    simulate: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")  # None = real time
    speed: float = Field(default=1.0, ge=1.0, le=600.0)  # >1 = fast-forward: lab mode only, needs the lab token
    by: str = Field(default="operator", min_length=1, max_length=64, pattern=r"\S")


class CaptureBody(BaseModel):
    by: str = Field(default="operator", min_length=1, max_length=64, pattern=r"\S")


class AckBody(BaseModel):
    by: str = Field(default="operator", min_length=1, max_length=64, pattern=r"\S")
    note: str = Field(default="", max_length=500)


def create_app(site: SiteCfg, det: Detector, store: Store, engine: PatrolEngine, snap_dir: Path,
               lab: LabContext | None = None, auth: AuthService | None = None,
               schedule_mgr: ScheduleManager | None = None, mailer: ReportMailer | None = None,
               retention: RetentionWorker | None = None) -> FastAPI:
    app = FastAPI(title="Virtual Patrol (prototype)")
    if auth is not None and lab is not None:
        raise ValueError("lab mode uses its own token and has no logins; do not enable both")
    if auth is not None:
        install_auth(app, auth)

    sched = schedule_mgr if schedule_mgr is not None else ScheduleManager(site, store, engine)

    def who(request: Request, supplied: str) -> str:
        """With logins on, the audit trail names the signed-in user, never a name the browser supplied."""
        sess = getattr(request.state, "session", None)
        return str(sess["username"]) if sess else supplied.strip()

    if lab is not None:
        if not isinstance(det, ScriptedDetector):
            raise ValueError("lab mode needs the scripted detector")
        app.include_router(build_lab_router(lab, store, engine, snap_dir, det))
    app.mount("/snapshots", StaticFiles(directory=str(snap_dir)), name="snapshots")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    def status() -> dict[str, object]:
        real_ids = set(real_camera_ids(site)) if lab is None else set()   # read each time: the bridge may have changed
        cams = []
        for c in site.cameras:
            st = det.state(c.id)
            cams.append({"id": c.id, "name": c.name, "online": st.online, "last_frame_at": st.last_frame_at,
                         "objects": sum(1 for d in st.detections if d.label != "motion"),
                         "motion": sum(1 for d in st.detections if d.label == "motion"),
                         "presets": list(c.ptz_presets), "real": c.id in real_ids,
                         "ptz": engine.ptz.controls(c.id)})
        return {"site": site.site, "cameras": cams, "current": engine.current,
                "tours": [{"id": t.id, "name": t.name, "every_seconds": t.every_seconds} for t in site.tours],
                "open_alerts": len(store.alerts("open"))}

    @app.get("/api/schedule")
    def schedule() -> dict[str, object]:
        clock = engine.clock
        now = clock.now()
        active = clock.active_windows(now)
        tours = []
        for t in site.tours:
            due = engine.next_due.get(t.id)
            tours.append({
                "id": t.id, "name": t.name, "every_seconds": t.every_seconds, "active_windows": t.active,
                "running_now": engine.tour_active(t),
                "next_round_in_s": max(0, round(due - time.time())) if due else None,
                "checkpoints": [{"camera": cp.camera, "preset": cp.preset,
                                 "rules": [{"check": check_name(c),
                                            "when": None if isinstance(c, str) else c.when} for c in cp.checks]}
                                for cp in t.checkpoints]})
        return {"site_time": now.strftime("%a %d %b %H:%M:%S"), "timezone": site.timezone,
                "simulated": clock.simulated,
                "editable": lab is None, "customised": sched.is_customised(),
                "windows": [{"name": n, "start": w.start, "end": w.end, "days": w.days, "active": n in active}
                            for n, w in site.windows.items()],
                "tours": tours}

    @app.put("/api/schedule")
    def edit_schedule(body: dict[str, object], request: Request) -> dict[str, object]:
        """Timings only: window start/end/days, tour interval and its windows. Admin only; audited."""
        if lab is not None:
            raise HTTPException(403, "schedule editing is not available in lab mode")
        try:
            return sched.update(who(request, "console"), body)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    @app.post("/api/schedule/restore")
    def restore_schedule(request: Request) -> dict[str, object]:
        if lab is not None:
            raise HTTPException(403, "schedule editing is not available in lab mode")
        return sched.restore_defaults(who(request, "console"))

    @app.post("/api/clock")
    def set_clock(body: ClockBody, request: Request,
                  x_lab_token: str | None = Header(default=None)) -> dict[str, object]:
        if body.speed != 1.0:
            if lab is None:
                raise HTTPException(400, "fast-forward is only available in lab mode")
            if not lab.token_ok(x_lab_token):
                raise HTTPException(401, "lab token required")
            if body.simulate is None:
                raise HTTPException(422, "speed needs a start time (simulate)")
        data: dict[str, object] = {"time": body.simulate}
        if body.speed != 1.0:
            data["speed"] = body.speed
        with lab.mutex if lab is not None else nullcontext():   # not in the middle of a lab reset
            engine.clock.simulate(body.simulate, body.speed)
            store.audit(who(request, body.by), "clock_simulated" if body.simulate else "clock_real", data)
        return {"simulated": engine.clock.simulated, "site_time": engine.clock.now().strftime("%a %H:%M")}

    @app.get("/api/notifications")
    def notifications() -> dict[str, object]:
        if engine.notifier is None:
            return {"configured": False, "channel": None, "recipients": 0, "sent": 0, "failed": 0, "last": None}
        return engine.notifier.status()

    @app.get("/api/describer")
    def describer_status() -> dict[str, object]:
        w = engine.describe_worker
        return w.status() if w is not None else {"enabled": False}

    @app.get("/api/retention")
    def retention_status() -> dict[str, object]:
        return retention.status() if retention is not None else {"enabled": False}

    @app.post("/api/notifications/test")
    def notifications_test(body: CaptureBody, request: Request) -> dict[str, object]:
        if engine.notifier is None or not engine.notifier.configured:
            raise HTTPException(409, "No notification channel is configured (see README: Telegram alerts)")
        reached, err = engine.notifier.send_test(who(request, body.by))
        if err == RATE_LIMITED:
            raise HTTPException(429, err)
        if reached == 0:
            raise HTTPException(502, f"Test message not delivered: {err}")
        return {"reached": reached, "error": err}

    @app.get("/api/references")
    def references() -> list[dict[str, object]]:
        return engine.refs.status()

    @app.get("/api/references/{name}.png")
    def reference_image(name: str) -> FileResponse:
        if name not in site.references or not engine.refs.path(name).is_file():
            raise HTTPException(404, "no such reference picture")
        return FileResponse(engine.refs.path(name), headers={"Cache-Control": "no-store"})

    @app.post("/api/references/{name}/capture")
    def capture_reference(name: str, body: CaptureBody, request: Request) -> dict[str, object]:
        ref = site.references.get(name)
        if ref is None:
            raise HTTPException(404, "unknown reference")
        frame = det.frame(ref.camera)
        if frame is None or not det.state(ref.camera).online:
            raise HTTPException(503, "no live video from that camera")
        engine.refs.capture(name, frame)
        store.audit(who(request, body.by), "reference_captured", {"reference": name, "camera": ref.camera,
                                                             "preset": ref.preset})
        return {"status": "captured", "captured_at": engine.refs.captured_at(name)}

    @app.get("/api/cameras/{cam}/live.jpg")
    def live(cam: str) -> Response:
        try:
            site.camera(cam)
        except KeyError:
            raise HTTPException(404, "unknown camera") from None
        frame = det.frame(cam)
        if frame is None:
            raise HTTPException(503, "no video")
        ok, jpg = cv2.imencode(".jpg", render_view(frame, None, det.state(cam), site.timezone))
        return Response(jpg.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/rounds")
    def rounds(limit: int = Query(20, ge=1, le=500)) -> list[dict[str, object]]:
        return store.rounds(limit)

    @app.post("/api/tours/{tour_id}/run")
    def run_tour(tour_id: str, request: Request) -> dict[str, str]:
        try:
            engine.trigger(tour_id)
        except KeyError:
            raise HTTPException(404, "unknown tour") from None
        store.audit(who(request, "operator"), "manual_round_requested", {"tour": tour_id})
        return {"status": "queued"}

    @app.get("/api/alerts")
    def alerts(status: str | None = None) -> list[dict[str, object]]:
        rows = store.alerts(status)
        if status is None:   # an old open alert must never fall off the list behind newer closed ones
            have = {a["id"] for a in rows}
            rows = sorted(rows + [a for a in store.alerts("open", limit=10_000) if a["id"] not in have],
                          key=lambda a: -a["id"])
        return rows

    @app.post("/api/alerts/{aid}/ack")
    def ack(aid: int, body: AckBody, request: Request) -> dict[str, str]:
        r = store.ack_alert(aid, who(request, body.by), body.note)
        if r == "not_found":
            raise HTTPException(404, "no such alert")
        if r == "not_open":
            raise HTTPException(409, "alert is already acknowledged or closed")
        return {"status": "acknowledged"}

    integrity_cache: dict[str, Any] = {"at": 0.0, "value": None}
    integrity_lock = threading.Lock()

    @app.get("/api/audit")
    def audit(limit: int = Query(100, ge=1, le=1000)) -> dict[str, object]:
        # the console asks every 3 s: a full re-check of a long log that often would keep the store busy, so the
        # result is reused for 20 s (the daily report always checks afresh)
        with integrity_lock:
            if integrity_cache["value"] is None or time.time() - integrity_cache["at"] > 20:
                integrity_cache.update(at=time.time(), value=store.verify_audit())
            integrity = integrity_cache["value"]
        return {"integrity": integrity, "entries": store.audit_log(limit)}

    @app.get("/api/reports/daily.pdf")
    def report(hours: float = Query(24, gt=0, le=24 * 31, allow_inf_nan=False)) -> Response:
        pdf = build_daily_report(store, site.site, snap_dir, hours, site.timezone)
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": "inline; filename=patrol-report.pdf"})

    @app.get("/api/reports/email")
    def report_email_status() -> dict[str, object]:
        return mailer.status() if mailer is not None else {"configured": False}

    @app.post("/api/reports/email/send")
    def report_email_send(request: Request) -> dict[str, object]:
        """Admin: email the last 24 hours to the report recipients now (to test the setup)."""
        if mailer is None:
            raise HTTPException(409, "Emailed reports are not set up (see README: Email)")
        ok, err = mailer.send_now(who(request, "console"))
        if err and "wait" in err:
            raise HTTPException(429, err)
        if not ok:
            raise HTTPException(502, f"Report not delivered ({err}). Check the SMTP settings.")
        reached = mailer.last_reached()
        return {"status": "sent" if reached == mailer.recipients else "partial", "reached": reached,
                "recipients": mailer.recipients}

    return app
