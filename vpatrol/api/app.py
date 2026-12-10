"""HTTP API + operator console."""
from __future__ import annotations

from pathlib import Path

import cv2
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from vpatrol.contracts import SiteCfg
from vpatrol.detection.base import Detector
from vpatrol.patrol.engine import PatrolEngine, render_view
from vpatrol.reports.daily import build_daily_report
from vpatrol.store.db import Store

STATIC = Path(__file__).parent / "static"


class AckBody(BaseModel):
    by: str = Field(default="operator", min_length=1, max_length=64, pattern=r"\S")
    note: str = ""


def create_app(site: SiteCfg, det: Detector, store: Store, engine: PatrolEngine, snap_dir: Path) -> FastAPI:
    app = FastAPI(title="Virtual Patrol (prototype)")
    app.mount("/snapshots", StaticFiles(directory=str(snap_dir)), name="snapshots")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    def status() -> dict[str, object]:
        cams = []
        for c in site.cameras:
            st = det.state(c.id)
            cams.append({"id": c.id, "name": c.name, "online": st.online, "last_frame_at": st.last_frame_at,
                         "objects": sum(1 for d in st.detections if d.label != "motion"),
                         "motion": sum(1 for d in st.detections if d.label == "motion"),
                         "presets": list(c.ptz_presets)})
        return {"site": site.site, "cameras": cams, "current": engine.current,
                "tours": [{"id": t.id, "name": t.name, "every_seconds": t.every_seconds} for t in site.tours],
                "open_alerts": len(store.alerts("open"))}

    @app.get("/api/cameras/{cam}/live.jpg")
    def live(cam: str) -> Response:
        try:
            site.camera(cam)
        except KeyError:
            raise HTTPException(404, "unknown camera") from None
        frame = det.frame(cam)
        if frame is None:
            raise HTTPException(503, "no video")
        ok, jpg = cv2.imencode(".jpg", render_view(frame, None, det.state(cam)))
        return Response(jpg.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/rounds")
    def rounds(limit: int = Query(20, ge=1, le=500)) -> list[dict[str, object]]:
        return store.rounds(limit)

    @app.post("/api/tours/{tour_id}/run")
    def run_tour(tour_id: str) -> dict[str, str]:
        try:
            engine.trigger(tour_id)
        except KeyError:
            raise HTTPException(404, "unknown tour") from None
        store.audit("operator", "manual_round_requested", {"tour": tour_id})
        return {"status": "queued"}

    @app.get("/api/alerts")
    def alerts(status: str | None = None) -> list[dict[str, object]]:
        return store.alerts(status)

    @app.post("/api/alerts/{aid}/ack")
    def ack(aid: int, body: AckBody) -> dict[str, str]:
        r = store.ack_alert(aid, body.by.strip(), body.note)
        if r == "not_found":
            raise HTTPException(404, "no such alert")
        if r == "not_open":
            raise HTTPException(409, "alert already acknowledged")
        return {"status": "acknowledged"}

    @app.get("/api/audit")
    def audit(limit: int = Query(100, ge=1, le=1000)) -> dict[str, object]:
        return {"integrity": store.verify_audit(), "entries": store.audit_log(limit)}

    @app.get("/api/reports/daily.pdf")
    def report(hours: float = Query(24, gt=0, le=24 * 31, allow_inf_nan=False)) -> Response:
        pdf = build_daily_report(store, site.site, snap_dir, hours)
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": "inline; filename=patrol-report.pdf"})

    return app
