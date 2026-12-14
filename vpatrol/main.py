"""Run the whole prototype: detector + patrol engine + API/console."""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import Any

import uvicorn

from vpatrol.api.app import create_app
from vpatrol.auth.service import AuthService
from vpatrol.contracts import load_site
from vpatrol.describe.base import Describer
from vpatrol.describe.ollama import DEFAULT_MODEL, DEFAULT_URL, DescriberConfigError, OllamaDescriber
from vpatrol.detection.base import Detector
from vpatrol.detection.lite import LiteDetector
from vpatrol.detection.scripted import ScriptedDetector
from vpatrol.lab.api import LabConfigError, context_from_env, lab_enabled
from vpatrol.lab.scenarios import ScenarioRunner
from vpatrol.notify.base import Notifier
from vpatrol.notify.mail import EmailChannel, MailConfigError, MultiChannel, SmtpConfig
from vpatrol.notify.telegram import TelegramChannel
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import ScheduleManager
from vpatrol.ptz.onvif import OnvifPtz
from vpatrol.realcams import real_camera_ids
from vpatrol.reports.mailer import ReportMailer
from vpatrol.retention import RetentionWorker
from vpatrol.store.db import Store


def make_describer(lab_mode: bool) -> Describer | None:
    """Local vision model (Ollama) for alert descriptions. Off unless VP_DESCRIBER=ollama; never in lab mode."""
    if lab_mode or os.environ.get("VP_DESCRIBER", "").strip().lower() != "ollama":
        return None
    try:
        return OllamaDescriber(os.environ.get("VP_OLLAMA_URL") or DEFAULT_URL,
                               os.environ.get("VP_OLLAMA_MODEL") or DEFAULT_MODEL)
    except DescriberConfigError as e:
        raise SystemExit(str(e)) from None


def make_notifier(store: Store, lab_mode: bool) -> Notifier:
    """Lab mode never makes outbound calls, so Telegram settings are ignored there."""
    channels: list[Any] = []
    if not lab_mode:
        tg = TelegramChannel.from_env()
        try:
            em = EmailChannel.from_env(SmtpConfig.from_env())
        except MailConfigError as e:
            raise SystemExit(str(e)) from None
        channels = [c for c in (tg, em) if c is not None]
    channel = None if not channels else channels[0] if len(channels) == 1 else MultiChannel(channels)
    return Notifier(store, channel, os.environ.get("VP_PUBLIC_URL") or None)


def make_report_mailer(lab_mode: bool, store: Store, engine: PatrolEngine, site: Any,
                       snaps: Path) -> ReportMailer | None:
    """Emailed daily report. Off unless SMTP and VP_EMAIL_REPORT_TO are set; never in lab mode."""
    if lab_mode:
        return None
    try:
        return ReportMailer.from_env(SmtpConfig.from_env(), store, engine.clock, site.site, snaps, site.timezone)
    except MailConfigError as e:
        raise SystemExit(str(e)) from None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/site.yaml")
    ap.add_argument("--data", default="var")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--detector", choices=["lite", "frigate", "scripted"], default="frigate")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would include the Telegram token
    site = load_site(a.config)
    if os.environ.get("VP_RTSP_BASE"):  # e.g. rtsp://mediamtx:8554 inside Docker Compose
        site.rtsp_base = os.environ["VP_RTSP_BASE"]
    mqtt_host = os.environ.get("VP_MQTT_HOST", "localhost")
    data = Path(a.data)
    snaps = data / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    store = Store(data / "patrol.db")
    lab = None
    scenarios = ScenarioRunner(store)
    if lab_enabled():
        if a.detector != "scripted":
            raise SystemExit("lab mode needs --detector scripted")
        try:
            lab = context_from_env(scenarios)
        except LabConfigError as e:
            raise SystemExit(str(e)) from None
    if a.detector == "scripted":
        det: Detector = ScriptedDetector(site, scenarios, feed_url=os.environ.get("VP_FEED_URL") or None)
    elif a.detector == "frigate":
        from vpatrol.detection.frigate import FrigateDetector
        det = FrigateDetector(site, mqtt_host=mqtt_host,
                              dims_file=os.environ.get("VP_FRIGATE_DIMS", "frigate/dims.json"))
    else:
        det = LiteDetector(site, mqtt_host=mqtt_host)
    det.start()
    notifier = make_notifier(store, lab_mode=lab is not None)
    ptz = None if lab is not None else OnvifPtz.from_env(site, real_camera_ids(site),
                                                      real_now=lambda: set(real_camera_ids(site)))
    engine = PatrolEngine(site, det, store, snaps, notifier=notifier, describer=make_describer(lab is not None),
                          ptz=ptz)
    store.audit("system", "started", {"detector": a.detector, "site": site.site,
                                      "notifications": notifier.status()["recipients"],
                                      "real_cameras": [] if lab is not None else real_camera_ids(site),
                                      "ptz_cameras": sorted(ptz.camera_ids()) if ptz else []})
    if lab is not None:
        store.audit("lab", "lab_started", {"detector": "scripted"})
    auth = None if lab is not None else AuthService(store, secure_cookie=os.environ.get("VP_COOKIE_SECURE") == "1")
    mailer = make_report_mailer(lab is not None, store, engine, site, snaps)
    if mailer is not None:
        mailer.start()
    retention = None if lab is not None else RetentionWorker.from_env(store, snaps)
    if retention is not None:
        store.audit("system", "retention_policy",
                    {"days": retention.days, "setting_rejected": bool(retention.setting_error)})
        retention.start()
    sched = ScheduleManager(site, store, engine)
    if lab is None:
        sched.load_saved()      # timings changed in the console survive restarts
    engine.start()
    app = create_app(site, det, store, engine, snaps, lab, auth, sched, mailer, retention)
    uvicorn.run(app, host="0.0.0.0", port=a.port, log_level="warning",
                proxy_headers=False)   # the client address is the real connection, never a header anyone can set


if __name__ == "__main__":
    main()
