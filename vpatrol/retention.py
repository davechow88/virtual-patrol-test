"""Automatic deletion of old patrol pictures (snapshots), so real footage is not kept longer than decided.

What it deletes: only files in the snapshot folder whose names are exactly what the patrol engine writes
(r00012_03_cam4_left.jpg), older than VP_RETENTION_DAYS (default 30, allowed 1 to 3650; "off" switches it off),
and not shown by a still-open alert. It never follows links, never leaves that folder, and never touches the
database rows, the reference pictures or the audit log (the audit log keeps text only, no pictures). The
console shows a missing old picture as unavailable. Frigate's own detection pictures are set to 7 days in
deploy/frigate/config.yml.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from vpatrol.store.db import Store

log = logging.getLogger("retention")
DEFAULT_DAYS = 30
MIN_DAYS, MAX_DAYS = 1, 3650
RUN_EVERY_S = 6 * 3600
_NAME = re.compile(r"r[0-9]{5,}_[0-9]{2,}_[A-Za-z0-9_.-]{1,80}\.jpg")


def parse_days(raw: str | None) -> int | None:
    """None = switched off. Raises ValueError for anything that is not 'off' or a sensible number of days."""
    v = (raw or "").strip().lower()
    if v == "":
        return DEFAULT_DAYS
    if v in ("off", "none", "never"):
        return None
    try:
        n = int(v)
    except ValueError:
        raise ValueError("VP_RETENTION_DAYS must be a number of days or 'off'") from None
    if not MIN_DAYS <= n <= MAX_DAYS:
        raise ValueError(f"VP_RETENTION_DAYS must be between {MIN_DAYS} and {MAX_DAYS}")
    return n


class RetentionWorker:
    def __init__(self, store: Store, snap_dir: Path, days: int | None, every_s: float = RUN_EVERY_S):
        self.store, self.dir, self.days, self.every_s = store, Path(snap_dir), days, every_s
        self.last_run: float | None = None
        self.last_deleted = 0
        self.last_error: str | None = None
        self.setting_error: str | None = None
        self.future_dated = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="retention")

    @classmethod
    def from_env(cls, store: Store, snap_dir: Path, env: dict[str, str] | None = None) -> RetentionWorker:
        e = os.environ if env is None else env
        try:
            return cls(store, snap_dir, parse_days(e.get("VP_RETENTION_DAYS")))
        except ValueError as err:
            # a mistyped setting must never start deleting: keep everything and say so loudly
            log.error("%s: nothing will be deleted until it is fixed", err)
            w = cls(store, snap_dir, None)
            w.setting_error = str(err)
            return w

    def start(self) -> None:
        if self.days is not None:
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except BaseException as e:   # the clean-up must never stop the patrol; record the kind only
                self.last_error = type(e).__name__
                log.exception("retention clean-up failed")
            if self._stop.wait(self.every_s):
                return

    def run_once(self, now: float | None = None) -> int:
        if self.days is None:
            return 0
        now = time.time() if now is None else now
        cutoff = now - self.days * 86400
        keep = {a["snapshot"] for a in self.store.alerts("open", limit=1_000_000) if a.get("snapshot")}
        deleted = errors = future = 0
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            self.last_error = "OSError"
            return 0
        for ent in entries:
            try:
                if not _NAME.fullmatch(ent.name) or ent.name in keep or ent.is_symlink():
                    continue
                if not ent.is_file(follow_symlinks=False):
                    continue
                stt = ent.stat(follow_symlinks=False)
                age_time = stt.st_mtime
                if age_time > now + 3600:         # written while the clock was wrong: the change time is the honest one
                    age_time = stt.st_ctime
                    if age_time > now + 3600:
                        future += 1
                        continue
                if age_time >= cutoff:
                    continue
                os.unlink(ent.path)
                deleted += 1
            except OSError:
                errors += 1
        self.last_run, self.last_deleted = now, deleted
        self.future_dated = future
        self.last_error = "OSError" if errors else ("FutureDated" if future else None)
        if deleted or errors:
            self.store.audit("system", "retention_cleanup", {"deleted": deleted, "errors": errors, "days": self.days})
            log.info("retention: deleted %d picture(s) older than %d days", deleted, self.days)
        return deleted

    def status(self) -> dict[str, Any]:
        return {"enabled": self.days is not None, "days": self.days, "last_run": self.last_run,
                "last_deleted": self.last_deleted, "last_error": self.last_error,
                "setting_error": self.setting_error, "future_dated": self.future_dated}
