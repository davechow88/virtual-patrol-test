"""Site clock in the site's timezone, with an optional simulated time of day for demos and tests."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from vpatrol.contracts import SiteCfg


class SiteClock:
    def __init__(self, site: SiteCfg):
        self.site = site
        self.tz = ZoneInfo(site.timezone)
        self._lock = threading.Lock()
        self._sim: tuple[datetime, float, float] | None = None  # (simulated start, real time when set, speed)

    def now(self) -> datetime:
        with self._lock:
            sim = self._sim
        if sim is None:
            return datetime.now(self.tz)
        start, real0, speed = sim
        return start + timedelta(seconds=(time.time() - real0) * speed)

    def simulate(self, hhmm: str | None, speed: float = 1.0) -> None:
        """hhmm='02:00' makes the site clock read 02:00 today (and run on from there, `speed` times faster
        than real time; lab mode only). None = real time."""
        with self._lock:
            if hhmm is None:
                self._sim = None
                return
            h, m = int(hhmm[:2]), int(hhmm[3:5])
            real = datetime.now(self.tz)
            self._sim = (real.replace(hour=h, minute=m, second=0, microsecond=0), time.time(), speed)

    @property
    def speed(self) -> float:
        with self._lock:
            return self._sim[2] if self._sim else 1.0

    @property
    def simulated(self) -> bool:
        with self._lock:
            return self._sim is not None

    def active_windows(self, at: datetime | None = None) -> set[str]:
        t = at or self.now()
        return {n for n, w in self.site.windows.items() if w.contains(t)}
