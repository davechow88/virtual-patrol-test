"""Scripted detector for lab mode: no ffmpeg, MediaMTX, MQTT or Frigate.

Frames are still pictures. Detections come only from the running scenario (see vpatrol/lab/scenarios.py).
Two ways to get the pictures:
  * in process, from a folder of stills (default; used by tests and plain development)
  * from a separate "camera-feed" service over HTTP (VP_FEED_URL). Stopping that service makes the
    cameras go offline, which is what Session 2 of the course shows with containers.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import cv2
import httpx
import numpy as np

from vpatrol.contracts import CameraState, SiteCfg
from vpatrol.lab.scenarios import ScenarioRunner

log = logging.getLogger("scripted")
OFFLINE_AFTER_S = 6.0   # no successful picture for this long = camera offline
POLL_S = 2.0


def check_feed_url(url: str) -> str:
    """Lab mode makes no outbound calls: the feed must be a compose service name or loopback."""
    u = urlparse(url)
    host = (u.hostname or "").lower()
    # a compose service name (starts with a letter, so no numeric/hex/octal IP spellings, no dots, no colons)
    # or plain loopback; no userinfo
    ok_host = host == "127.0.0.1" or re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", host) is not None
    if u.scheme != "http" or not ok_host or u.username or u.password:
        raise ValueError("VP_FEED_URL must be http://<service-name>:<port> (a compose service) or loopback")
    return url.rstrip("/")


class ScriptedDetector:
    def __init__(self, site: SiteCfg, scenarios: ScenarioRunner, stills_dir: str | Path = "lab/stills",
                 feed_url: str | None = None, offline_after_s: float = OFFLINE_AFTER_S, poll_s: float = POLL_S):
        self.site, self.scenarios = site, scenarios
        self.stills_dir = Path(stills_dir)
        self.feed_url = check_feed_url(feed_url) if feed_url else None
        self.offline_after_s, self.poll_s = offline_after_s, poll_s
        self._lock = threading.Lock()
        self._frames: dict[str, np.ndarray] = {}
        self._stills: dict[str, np.ndarray] = {}   # the pictures on disk, available even if the feed is down
        self._seen: dict[str, float] = {}     # camera -> last time a picture was received
        self._etags: dict[str, str] = {}
        self._stop = threading.Event()

    def start(self) -> None:
        for c in self.site.cameras:
            img = cv2.imread(str(self.stills_dir / f"{c.id}.jpg"))
            if img is None:
                raise FileNotFoundError(f"no still picture for {c.id} in {self.stills_dir}")
            self._stills[c.id] = img
        if self.feed_url is None:
            self._frames = dict(self._stills)
            return
        threading.Thread(target=self._poll, daemon=True, name="feed-poll").start()

    def stop(self) -> None:
        self._stop.set()

    def still(self, camera: str) -> np.ndarray:
        """The camera's normal picture, straight from disk (for seeding reference pictures)."""
        return self._stills[camera].copy()

    def _poll(self) -> None:
        assert self.feed_url is not None
        with httpx.Client(timeout=2.0, trust_env=False) as http:  # never via HTTP(S)_PROXY
            while not self._stop.is_set():
                for c in self.site.cameras:
                    try:
                        headers = {"If-None-Match": self._etags[c.id]} if c.id in self._etags else {}
                        r = http.get(f"{self.feed_url}/{c.id}.jpg", headers=headers)
                        if r.status_code == 304:
                            with self._lock:
                                self._seen[c.id] = time.time()
                        elif r.status_code == 200:
                            img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
                            if img is not None:
                                with self._lock:
                                    self._frames[c.id] = img
                                    self._seen[c.id] = time.time()
                                    self._etags[c.id] = r.headers.get("etag", "")
                    except httpx.HTTPError:
                        pass  # no picture this time; goes offline once offline_after_s has passed
                self._stop.wait(self.poll_s)

    def _online(self, cam: str, offline_scenario: bool) -> tuple[bool, float | None]:
        if offline_scenario:
            return False, None
        if self.feed_url is None:
            return cam in self._frames, time.time()
        with self._lock:
            seen = self._seen.get(cam)
        if seen is None or time.time() - seen > self.offline_after_s:
            return False, seen
        return True, seen

    def state(self, camera: str) -> CameraState:
        sc = self.scenarios.active()
        online, seen = self._online(camera, bool(sc and camera in sc.offline))
        dets = list(sc.detections.get(camera, [])) if (sc and online) else []
        return CameraState(camera=camera, online=online, last_frame_at=seen if online else None, detections=dets)

    def frame(self, camera: str) -> np.ndarray | None:
        sc = self.scenarios.active()
        online, _ = self._online(camera, bool(sc and camera in sc.offline))
        if not online:
            return None
        with self._lock:
            f = self._frames.get(camera)
        return None if f is None else f.copy()
