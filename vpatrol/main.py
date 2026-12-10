"""Run the whole prototype: detector + patrol engine + API/console."""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

import uvicorn

from vpatrol.api.app import create_app
from vpatrol.contracts import load_site
from vpatrol.detection.base import Detector
from vpatrol.detection.lite import LiteDetector
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/site.yaml")
    ap.add_argument("--data", default="var")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--detector", choices=["lite", "frigate"], default="frigate")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    site = load_site(a.config)
    if os.environ.get("VP_RTSP_BASE"):  # e.g. rtsp://mediamtx:8554 inside Docker Compose
        site.rtsp_base = os.environ["VP_RTSP_BASE"]
    mqtt_host = os.environ.get("VP_MQTT_HOST", "localhost")
    data = Path(a.data)
    snaps = data / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    store = Store(data / "patrol.db")
    if a.detector == "frigate":
        from vpatrol.detection.frigate import FrigateDetector
        det: Detector = FrigateDetector(site, mqtt_host=mqtt_host,
                                        dims_file=os.environ.get("VP_FRIGATE_DIMS", "frigate/dims.json"))
    else:
        det = LiteDetector(site, mqtt_host=mqtt_host)
    det.start()
    engine = PatrolEngine(site, det, store, snaps)
    engine.start()
    store.audit("system", "started", {"detector": a.detector, "site": site.site})
    uvicorn.run(create_app(site, det, store, engine, snaps), host="0.0.0.0", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
