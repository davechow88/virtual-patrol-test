"""Lightweight CPU detector: motion (MOG2) + OpenCV HOG person detector.

Stand-in for Frigate so the prototype runs without a model download.
Publishes normalised detections; optionally mirrors them to MQTT.
"""
from __future__ import annotations

import json
import logging
import threading
import time

import cv2
import numpy as np

from vpatrol.contracts import CameraState, Detection, SiteCfg

log = logging.getLogger("detector")
OFFLINE_AFTER_S = 5.0


class _CamWorker(threading.Thread):
    def __init__(self, cam_id: str, url: str, fps: float, mqtt: object | None, detect: bool = True):
        super().__init__(daemon=True, name=f"det-{cam_id}")
        self.cam_id, self.url, self.period, self.mqtt = cam_id, url, 1.0 / fps, mqtt
        self.detect = detect
        self.lock = threading.Lock()
        self.latest: np.ndarray | None = None
        self.last_frame_at: float | None = None
        self.detections: list[Detection] = []
        self._stop = threading.Event()
        self._hog = cv2.HOGDescriptor()
        self._hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())  # type: ignore[attr-defined]
        self._bg = cv2.createBackgroundSubtractorMOG2(history=300, varThreshold=32, detectShadows=False)

    def stop(self) -> None:
        self._stop.set()

    def fresh_frame(self) -> np.ndarray | None:
        """Latest frame, or None if video has stalled (never hand out an old picture as current)."""
        with self.lock:
            if self.latest is None or self.last_frame_at is None or time.time() - self.last_frame_at > OFFLINE_AFTER_S:
                return None
            return self.latest.copy()

    def run(self) -> None:
        while not self._stop.is_set():
            cap = cv2.VideoCapture(self.url)
            if not cap.isOpened():
                time.sleep(2)
                continue
            next_proc = 0.0
            while not self._stop.is_set():
                ok, frame = cap.read()
                if not ok:
                    break
                now = time.time()
                with self.lock:
                    self.latest, self.last_frame_at = frame, now
                if self.detect and now >= next_proc:
                    next_proc = now + self.period
                    dets = self._detect(frame)
                    with self.lock:
                        self.detections = dets
                    self._publish(dets)
            cap.release()
            time.sleep(1)

    def _detect(self, frame: np.ndarray) -> list[Detection]:
        h, w = frame.shape[:2]
        out: list[Detection] = []
        mask = self._bg.apply(frame)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        mask = cv2.dilate(mask, np.ones((9, 9), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        moving = [cv2.boundingRect(c) for c in contours if cv2.contourArea(c) > 0.004 * w * h]
        for x, y, bw, bh in moving:
            out.append(Detection(label="motion", box=(x / w, y / h, (x + bw) / w, (y + bh) / h), score=1.0))
        if moving:  # only spend CPU on person detection when something moves
            big = cv2.resize(frame, None, fx=1.5, fy=1.5)
            rects, weights = self._hog.detectMultiScale(big, winStride=(8, 8), padding=(16, 16), scale=1.05)
            for (x, y, bw, bh), s in zip(rects, np.asarray(weights).reshape(-1), strict=False):
                if s > 0.3:
                    W, H = w * 1.5, h * 1.5
                    out.append(Detection(label="person", box=(x / W, y / H, (x + bw) / W, (y + bh) / H),
                                         score=float(s)))
        return out

    def _publish(self, dets: list[Detection]) -> None:
        if self.mqtt is None or not dets:
            return
        try:
            self.mqtt.publish(f"vp/events/{self.cam_id}",  # type: ignore[attr-defined]
                              json.dumps({"camera": self.cam_id, "at": time.time(),
                                          "detections": [d.model_dump() for d in dets]}))
        except Exception:  # MQTT is optional telemetry; never break detection
            log.debug("mqtt publish failed", exc_info=True)


class LiteDetector:
    def __init__(self, site: SiteCfg, fps: float = 2.0, mqtt_host: str | None = "localhost"):
        self._mqtt = _connect_mqtt(mqtt_host) if mqtt_host else None
        self._workers = {c.id: _CamWorker(c.id, f"{site.rtsp_base}/{c.id}", fps, self._mqtt)
                         for c in site.cameras}

    def start(self) -> None:
        for w in self._workers.values():
            w.start()

    def stop(self) -> None:
        for w in self._workers.values():
            w.stop()

    def state(self, camera: str) -> CameraState:
        w = self._workers[camera]
        with w.lock:
            last, dets = w.last_frame_at, list(w.detections)
        online = last is not None and time.time() - last < OFFLINE_AFTER_S
        return CameraState(camera=camera, online=online, last_frame_at=last,
                           detections=dets if online else [])

    def frame(self, camera: str) -> np.ndarray | None:
        return self._workers[camera].fresh_frame()


def _connect_mqtt(host: str) -> object | None:
    try:
        import paho.mqtt.client as mqtt
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="vp-detector")
        c.connect(host, 1883, 30)
        c.loop_start()
        return c
    except Exception:
        log.warning("MQTT broker not reachable at %s; continuing without it", host)
        return None
