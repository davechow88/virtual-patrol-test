"""Patrol engine: runs scheduled tours checkpoint by checkpoint."""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from vpatrol.contracts import (
    CameraState,
    CheckpointCfg,
    CheckpointResult,
    CheckResult,
    SceneMatches,
    SiteCfg,
    TourCfg,
)
from vpatrol.describe.base import Describer, NullDescriber
from vpatrol.describe.worker import DescribeWorker
from vpatrol.detection.base import Detector
from vpatrol.notify.base import AlertNotice, Notifier
from vpatrol.patrol.checks import evaluate, to_view
from vpatrol.patrol.clock import SiteClock
from vpatrol.patrol.scene import References
from vpatrol.ptz.base import NullPtz, PtzController, PtzError
from vpatrol.store.db import Store

log = logging.getLogger("patrol")
PTZ_SETTLE_S = 1.0     # detection ignored while the (virtual) PTZ moves: avoids motion false alarms
SAMPLE_EVERY_S = 0.5


def physical_settle_s() -> float:
    """How long to wait after a REAL camera is told to move (it must finish moving and refocus)."""
    try:
        return min(60.0, max(1.0, float(os.environ.get("VP_PTZ_SETTLE_S", "6"))))
    except ValueError:
        return 6.0


class RoundAborted(Exception):
    """A round was cut short (lab reset)."""


class PatrolEngine:
    def __init__(self, site: SiteCfg, detector: Detector, store: Store, snap_dir: str | Path,
                 time_scale: float = 1.0, clock: SiteClock | None = None, refs: References | None = None,
                 describer: Describer | None = None, notifier: Notifier | None = None,
                 ptz: PtzController | None = None):
        self.site, self.det, self.store = site, detector, store
        self.snap_dir = Path(snap_dir)
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock or SiteClock(site)
        self.refs = refs or References(site, self.snap_dir.parent / "references")
        self.describer: Describer = describer or NullDescriber()
        self.describe_worker: DescribeWorker | None = (
            DescribeWorker(self.describer, store) if describer is not None and not isinstance(describer, NullDescriber)
            else None)
        self.notifier = notifier
        self.ptz: PtzController = ptz or NullPtz()
        # a physically moved camera shows the whole picture at each preset: no virtual crop for it
        self.refs.is_physical = self.ptz.controls
        self.next_due: dict[str, float] = {}
        self.scale = time_scale
        self._manual: queue.Queue[str] = queue.Queue()
        self._manual_pending: set[str] = set()
        self._manual_lock = threading.Lock()
        self._stop = threading.Event()
        self._round_lock = threading.Lock()   # held while a round runs (and while lab reset wipes data)
        self._abort = threading.Event()       # set to cut a running round short (lab reset)
        self.current: dict[str, object] | None = None
        self._thread = threading.Thread(target=self._loop, daemon=True, name="patrol")

    def requeue_undescribed(self) -> int:
        """After a restart, describe open alerts whose description never arrived (the queue is in memory only)."""
        if self.describe_worker is None:
            return 0
        n = 0
        for a in reversed(self.store.alerts("open", limit=20)):
            if a.get("snapshot") and not a.get("description") and (self.snap_dir / a["snapshot"]).is_file():
                n += self.describe_worker.submit(a["id"], self.snap_dir / a["snapshot"],
                                                 f"{a['camera']}: {a['detail']}")
        return n

    def start(self) -> None:
        if self.describe_worker is not None:
            if self.notifier is not None:
                self.describe_worker.on_described = self.notifier.submit_description
            self.describe_worker.start()
            self.requeue_undescribed()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self.describe_worker is not None:
            self.describe_worker.stop()

    def trigger(self, tour_id: str) -> None:
        self._tour(tour_id)  # validate
        with self._manual_lock:
            if tour_id in self._manual_pending:
                return   # that round is already waiting: clicking again must not stack more
            self._manual_pending.add(tour_id)
        self._manual.put(tour_id)

    def _tour(self, tour_id: str) -> TourCfg:
        for t in self.site.tours:
            if t.id == tour_id:
                return t
        raise KeyError(tour_id)

    def _loop(self) -> None:
        due = self.next_due
        due.update({t.id: time.time() + 10 for t in self.site.tours})  # first round shortly after start
        while not self._stop.is_set():
            try:
                tour_id = self._manual.get(timeout=1)
            except queue.Empty:
                tour_id = None
            if tour_id is not None:
                with self._manual_lock:
                    self._manual_pending.discard(tour_id)
                self._safe_round(self._tour(tour_id))
            now = time.time()
            for t in self.site.tours:
                # outside its windows a tour stays due, so it runs as soon as a window opens
                if now >= due[t.id] and self.tour_active(t):
                    due[t.id] = now + t.every_seconds
                    self._safe_round(t)

    def site_time_label(self) -> str:
        if not self.clock.simulated:
            return self.clock.now().strftime("%a %H:%M")
        fast = f" ×{self.clock.speed:g}" if self.clock.speed != 1.0 else ""
        return self.clock.now().strftime("%a %H:%M") + f" (simulated{fast})"

    def tour_active(self, tour: TourCfg) -> bool:
        """Scheduled rounds only run inside the tour's windows. Manual rounds always run."""
        return tour.active is None or bool(set(tour.active) & self.clock.active_windows())

    def _safe_round(self, tour: TourCfg) -> None:
        """A failing round must never stop the patrol schedule."""
        try:
            self.run_round(tour)
        except Exception:
            log.exception("round of %s failed; schedule continues", tour.id)

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Stop the patrol for a moment: any running round is cut short, queued manual rounds are dropped,
        and no round can start until the block ends. Used by lab reset so no data from an old round
        is written after the wipe."""
        self._abort.set()
        try:
            with self._round_lock:
                while True:
                    try:
                        self._manual.get_nowait()
                    except queue.Empty:
                        break
                with self._manual_lock:
                    self._manual_pending.clear()
                self.current = None
                self._abort.clear()
                yield
                self.next_due.update({t.id: time.time() + 10 for t in self.site.tours})
        finally:
            self._abort.clear()

    def run_round(self, tour: TourCfg) -> int:
        with self._round_lock:
            return self._run_round_locked(tour)

    def _run_round_locked(self, tour: TourCfg) -> int:
        site_time = self.site_time_label()
        rid = self.store.start_round(tour.id, site_time)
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
        except RoundAborted:
            status = "interrupted"
        finally:
            self.current = None
            self.store.finish_round(rid, status)
        log.info("round %s finished: %d exception(s)", rid, failures)
        return rid

    def _sleep(self, seconds: float) -> None:
        if self._abort.wait(seconds):
            raise RoundAborted

    def run_checkpoint(self, rid: int, seq: int, cp: CheckpointCfg) -> CheckpointResult:
        cam = self.site.camera(cp.camera)
        started = time.time()
        active = self.clock.active_windows()  # rules are judged by the site time when the checkpoint starts
        scene_refs = [c.scene_matches for c in cp.checks if isinstance(c, SceneMatches)]
        physical = bool(cp.preset) and self.ptz.controls(cp.camera)
        move_err: str | None = None
        if physical:
            assert cp.preset is not None
            try:
                self.ptz.goto(cp.camera, cp.preset)
            except Exception as err:
                move_err = str(err) if isinstance(err, PtzError) else f"move failed ({type(err).__name__})"
                log.warning("PTZ %s/%s: %s", cp.camera, cp.preset, move_err)
            else:
                self._sleep(physical_settle_s() * self.scale)   # the real camera is moving: samples discarded
        elif cp.preset:
            self._sleep(PTZ_SETTLE_S * self.scale)  # "moving" — samples discarded
        elif self.ptz.controls(cp.camera):   # a moving camera must be told where to look
            move_err = "this checkpoint has no preset, so which view the camera is in is not known"
        if move_err is not None:   # we do not know what the camera is looking at: judge nothing else
            st = self.det.state(cp.camera)
            snap = self._snapshot(rid, seq, cp, st, physical=self.ptz.controls(cp.camera))
            res = [CheckResult(check="ptz_move", passed=False,
                               detail=f"camera view not confirmed ({cp.preset or 'no preset'}): {move_err}")]
            return CheckpointResult(round_id=rid, seq=seq, camera=cp.camera, preset=cp.preset,
                                    started_at=started, finished_at=time.time(), passed=False,
                                    results=res, snapshot=snap)
        samples: list[CameraState] = []
        frames: list[np.ndarray] = []
        end = time.time() + cp.dwell_seconds * self.scale
        while True:
            samples.append(self.det.state(cp.camera))
            if scene_refs:
                f = self.det.frame(cp.camera)
                if f is not None:
                    frames.append(f)
            if time.time() >= end:
                break
            self._sleep(SAMPLE_EVERY_S * self.scale)
        scores: dict[str, float | None] = {}
        for ref in scene_refs:
            # lowest difference across the dwell: someone walking past is ignored, a lasting change is not
            vals = [v for v in (self.refs.score(ref, f) for f in frames) if v is not None]
            scores[ref] = min(vals) if vals else None
        eval_cam = cam.model_copy(update={"ptz_presets": {}}) if physical else cam
        results = evaluate(cp.checks, samples, eval_cam, cp.preset, active, scores)
        if physical:
            results.insert(0, CheckResult(check="ptz_move", passed=True, detail=f"moved to view {cp.preset}"))
        # draw the sample with the most objects, so the snapshot shows what triggered the alert
        evidence = max(samples, key=lambda s: sum(d.label != "motion" for d in s.detections))
        snap = self._snapshot(rid, seq, cp, evidence, physical)
        return CheckpointResult(round_id=rid, seq=seq, camera=cp.camera, preset=cp.preset,
                                started_at=started, finished_at=time.time(),
                                passed=all(r.passed for r in results), results=results, snapshot=snap)

    def _snapshot(self, rid: int, seq: int, cp: CheckpointCfg, st: CameraState,
                  physical: bool = False) -> str | None:
        frame = self.det.frame(cp.camera)
        if frame is None:
            return None
        view = (self.site.camera(cp.camera).ptz_presets.get(cp.preset)
                if cp.preset and not physical else None)
        img = render_view(frame, view, st, self.site.timezone)
        name = f"r{rid:05d}_{seq:02d}_{cp.camera}{'_' + cp.preset if cp.preset else ''}.jpg"
        cv2.imwrite(str(self.snap_dir / name), img)
        return name

    def _update_alerts(self, rid: int, res: CheckpointResult) -> None:
        """One open alert per camera/view + check. A passing check auto-resolves it, so a later
        new intrusion raises a fresh alert; a still-failing check never duplicates it."""
        key_cam = f"{res.camera}:{res.preset}" if res.preset else res.camera
        for r in res.results:
            if r.skipped:
                continue  # not judged this time: neither raises nor clears anything
            if r.passed:
                self.store.resolve_alerts(key_cam, r.check, rid)
                continue
            if self.store.open_alert_exists(key_cam, r.check):
                continue
            desc = None
            aid = self.store.raise_alert(key_cam, r.check, r.detail, res.snapshot, rid, desc)
            notice = AlertNotice(
                aid, self.site.site, key_cam, r.check, r.detail, self.site_time_label(),
                self.clock.simulated, desc, self.snap_dir / res.snapshot if res.snapshot else None)
            if res.snapshot and self.describe_worker is not None:   # described in the background, added when ready
                self.describe_worker.submit(aid, self.snap_dir / res.snapshot, f"{key_cam}: {r.detail}",
                                            notice if self.notifier is not None else None)
            log.warning("ALERT %s %s: %s", key_cam, r.check, r.detail)
            if self.notifier is not None:  # only genuinely new exceptions get here, never repeats
                try:
                    self.notifier.submit(notice)
                except Exception:
                    log.exception("could not queue notification")


def render_view(frame: np.ndarray, view: tuple[float, float, float, float] | None,
                st: CameraState | None, tz: str = "Asia/Singapore") -> np.ndarray:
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
    stamp = datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S")
    cv2.putText(img, stamp, (8, ih - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                (255, 255, 255), 1)
    return img
