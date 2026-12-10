"""Patrol engine: runs scheduled tours checkpoint by checkpoint."""
from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from vpatrol.contracts import (
    CameraState,
    CheckpointCfg,
    CheckpointResult,
    SiteCfg,
    TourCfg,
)
from vpatrol.detection.base import Detector
from vpatrol.patrol.checks import evaluate, to_view
from vpatrol.store.db import Store

log = logging.getLogger("patrol")
PTZ_SETTLE_S = 1.0     # detection ignored while the (virtual) PTZ moves: avoids motion false alarms
SAMPLE_EVERY_S = 0.5


class PatrolEngine:
    def __init__(self, site: SiteCfg, detector: Detector, store: Store, snap_dir: str | Path,
                 time_scale: float = 1.0):
        self.site, self.det, self.store = site, detector, store
        self.snap_dir = Path(snap_dir)
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self.scale = time_scale
        self._manual: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self.current: dict[str, object] | None = None
        self._thread = threading.Thread(target=self._loop, daemon=True, name="patrol")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def trigger(self, tour_id: str) -> None:
        self._tour(tour_id)  # validate
        self._manual.put(tour_id)

    def _tour(self, tour_id: str) -> TourCfg:
        for t in self.site.tours:
            if t.id == tour_id:
                return t
        raise KeyError(tour_id)

    def _loop(self) -> None:
        due = {t.id: time.time() + 10 for t in self.site.tours}  # first round shortly after start
        while not self._stop.is_set():
            try:
                tour_id = self._manual.get(timeout=1)
            except queue.Empty:
                tour_id = None
            if tour_id is not None:
                self._safe_round(self._tour(tour_id))
                continue
            now = time.time()
            for t in self.site.tours:
                if now >= due[t.id]:
                    due[t.id] = now + t.every_seconds
                    self._safe_round(t)

    def _safe_round(self, tour: TourCfg) -> None:
        """A failing round must never stop the patrol schedule."""
        try:
            self.run_round(tour)
        except Exception:
            log.exception("round of %s failed; schedule continues", tour.id)

    def run_round(self, tour: TourCfg) -> int:
        rid = self.store.start_round(tour.id)
        log.info("round %s (%s) started", rid, tour.id)
        failures = 0
        status = "error"
        try:
            for seq, cp in enumerate(tour.checkpoints):
                self.current = {"round": rid, "tour": tour.id, "seq": seq, "camera": cp.camera,
                                "preset": cp.preset}
                res = self.run_checkpoint(rid, seq, cp)
                self.store.add_checkpoint(res)
                self._update_alerts(rid, res)
                failures += not res.passed
            status = "exceptions" if failures else "all_clear"
        finally:
            self.current = None
            self.store.finish_round(rid, status)
        log.info("round %s finished: %d exception(s)", rid, failures)
        return rid

    def run_checkpoint(self, rid: int, seq: int, cp: CheckpointCfg) -> CheckpointResult:
        cam = self.site.camera(cp.camera)
        started = time.time()
        if cp.preset:
            time.sleep(PTZ_SETTLE_S * self.scale)  # "moving" — samples discarded
        samples: list[CameraState] = []
        end = time.time() + cp.dwell_seconds * self.scale
        while True:
            samples.append(self.det.state(cp.camera))
            if time.time() >= end:
                break
            time.sleep(SAMPLE_EVERY_S * self.scale)
        results = evaluate(cp.checks, samples, cam, cp.preset)
        # draw the sample with the most objects, so the snapshot shows what triggered the alert
        evidence = max(samples, key=lambda s: sum(d.label != "motion" for d in s.detections))
        snap = self._snapshot(rid, seq, cp, evidence)
        return CheckpointResult(round_id=rid, seq=seq, camera=cp.camera, preset=cp.preset,
                                started_at=started, finished_at=time.time(),
                                passed=all(r.passed for r in results), results=results, snapshot=snap)

    def _snapshot(self, rid: int, seq: int, cp: CheckpointCfg, st: CameraState) -> str | None:
        frame = self.det.frame(cp.camera)
        if frame is None:
            return None
        view = self.site.camera(cp.camera).ptz_presets.get(cp.preset) if cp.preset else None
        img = render_view(frame, view, st)
        name = f"r{rid:05d}_{seq:02d}_{cp.camera}{'_' + cp.preset if cp.preset else ''}.jpg"
        cv2.imwrite(str(self.snap_dir / name), img)
        return name

    def _update_alerts(self, rid: int, res: CheckpointResult) -> None:
        """One open alert per camera/view + check. A passing check auto-resolves it, so a later
        new intrusion raises a fresh alert; a still-failing check never duplicates it."""
        key_cam = f"{res.camera}:{res.preset}" if res.preset else res.camera
        for r in res.results:
            if r.passed:
                self.store.resolve_alerts(key_cam, r.check, rid)
                continue
            if self.store.open_alert_exists(key_cam, r.check):
                continue
            self.store.raise_alert(key_cam, r.check, r.detail, res.snapshot, rid)
            log.warning("ALERT %s %s: %s", key_cam, r.check, r.detail)


def render_view(frame: np.ndarray, view: tuple[float, float, float, float] | None,
                st: CameraState | None) -> np.ndarray:
    h, w = frame.shape[:2]
    if view is not None:
        x1, y1, x2, y2 = int(view[0] * w), int(view[1] * h), int(view[2] * w), int(view[3] * h)
        img = frame[y1:y2, x1:x2].copy()
    else:
        img = frame.copy()
    ih, iw = img.shape[:2]
    for d in (st.detections if st else []):
        b = to_view(d.box, view)
        if b is None:
            continue
        colour = (0, 200, 255) if d.label == "motion" else (0, 0, 255)
        cv2.rectangle(img, (int(b[0] * iw), int(b[1] * ih)), (int(b[2] * iw), int(b[3] * ih)), colour, 2)
        cv2.putText(img, d.label, (int(b[0] * iw), max(12, int(b[1] * ih) - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, colour, 1)
    ts = st.last_frame_at if st and st.last_frame_at else time.time()  # stamp = when the frame was seen
    cv2.putText(img, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), (8, ih - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                (255, 255, 255), 1)
    return img
