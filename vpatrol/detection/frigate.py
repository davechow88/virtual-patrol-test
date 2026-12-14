"""Frigate adapter: object detections from Frigate's MQTT events, frames read from the restream."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

import numpy as np
import paho.mqtt.client as mqtt

from vpatrol.contracts import CameraState, Detection, SiteCfg
from vpatrol.detection.lite import OFFLINE_AFTER_S, _CamWorker

log = logging.getLogger("frigate")
STALE_S = 30.0  # drop a tracked object Frigate has not updated for this long


_LABEL = re.compile(r"[a-z0-9_ -]{1,32}")


def _clean_label(v: object) -> str:
    """Frigate's object labels are plain words; anything else (markup, quotes) is not allowed to travel on."""
    s = str(v or "").strip().lower()
    return s if _LABEL.fullmatch(s) else "object"


class FrigateDetector:
    def __init__(self, site: SiteCfg, mqtt_host: str = "localhost", dims_file: str = "frigate/dims.json"):
        self._dims: dict[str, list[int]] = json.loads(Path(dims_file).read_text())
        self._frames = {c.id: _CamWorker(c.id, f"{site.rtsp_base}/{c.id}", 1.0, None, detect=False)
                        for c in site.cameras}
        self._lock = threading.Lock()
        self._objs: dict[str, dict[str, tuple[Detection, float]]] = {c.id: {} for c in site.cameras}
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="vp-frigate-adapter")
        self._client.on_message = self._on_message
        self._client.on_connect = self._on_connect
        self._host = mqtt_host
        self._frigate_up = False  # from Frigate's retained frigate/available topic

    def start(self) -> None:
        for w in self._frames.values():
            w.start()
        self._client.connect_async(self._host, 1883, 30)   # no crash if the broker is not up yet: retried
        self._client.loop_start()

    def stop(self) -> None:
        self._client.loop_stop()
        for w in self._frames.values():
            w.stop()

    def handle_event(self, ev: dict) -> None:  # public for tests
        a = ev.get("after") or {}
        cam, oid = a.get("camera"), a.get("id")
        if cam not in self._objs or not oid:
            return
        with self._lock:
            if ev.get("type") == "end" or a.get("false_positive"):
                self._objs[cam].pop(oid, None)
                return
            w, h = self._dims[cam]
            x1, y1, x2, y2 = a["box"]
            det = Detection(label=_clean_label(a.get("label")), box=(x1 / w, y1 / h, x2 / w, y2 / h),
                            score=float(a.get("score") or a.get("top_score") or 0))
            self._objs[cam][oid] = (det, time.time())

    def _on_connect(self, client: mqtt.Client, *_: object) -> None:
        client.subscribe([("frigate/events", 0), ("frigate/+/+", 0), ("frigate/available", 0)])

    def pipeline_ok(self) -> bool:
        """Detections are only trustworthy while MQTT is connected and Frigate says it is online."""
        return self._client.is_connected() and self._frigate_up

    def handle_count(self, camera: str, label: str, count: int) -> None:  # public for tests
        """Frigate's live per-label count. Zero means every tracked object of that label has left."""
        if camera not in self._objs or count != 0:
            return
        with self._lock:
            objs = self._objs[camera]
            for oid in [k for k, (d, _) in objs.items() if d.label == label]:
                objs.pop(oid)

    def _on_message(self, _c: object, _u: object, msg: mqtt.MQTTMessage) -> None:
        try:
            if msg.topic == "frigate/available":
                self._frigate_up = msg.payload == b"online"
                return
            parts = msg.topic.split("/")
            if len(parts) == 3 and parts[2] not in ("events",) and msg.payload.isdigit():
                self.handle_count(parts[1], parts[2], int(msg.payload))
                return
            if msg.topic != "frigate/events":
                return
            self.handle_event(json.loads(msg.payload))
        except Exception:
            log.exception("bad frigate event")

    def state(self, camera: str) -> CameraState:
        w = self._frames[camera]
        with w.lock:
            last = w.last_frame_at
        online = last is not None and time.time() - last < OFFLINE_AFTER_S and self.pipeline_ok()
        now = time.time()
        with self._lock:
            objs = self._objs[camera]
            for oid in [k for k, (_, t) in objs.items() if now - t > STALE_S]:
                objs.pop(oid)
            dets = [d for d, _ in objs.values()]
        return CameraState(camera=camera, online=online, last_frame_at=last, detections=dets if online else [])

    def frame(self, camera: str) -> np.ndarray | None:
        return self._frames[camera].fresh_frame()
