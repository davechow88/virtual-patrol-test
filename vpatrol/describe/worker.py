"""Runs the describer in the background so a slow model never delays a patrol round or an alert.

The alert is raised and notified at once; the description is added to it when it is ready (and shows in the
console). Added descriptions are audited. Failures only update the status counters and the server log.
"""
from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vpatrol.describe.base import Describer
from vpatrol.store.db import Store

log = logging.getLogger("describe")
MAX_QUEUE = 20


class DescribeWorker:
    def __init__(self, describer: Describer, store: Store, label: str = "local model"):
        self.describer, self.store, self.label = describer, store, label
        self._q: queue.Queue[tuple[int, Path, str, Any]] = queue.Queue(MAX_QUEUE)
        self.on_described: Callable[[Any, str], None] | None = None   # called with (what was sent, the text)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="describe")
        self.described = self.failed = self.dropped = 0
        self.last_error: str | None = None

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def submit(self, alert_id: int, snapshot: Path, context: str, notice: Any = None) -> bool:
        try:
            self._q.put_nowait((alert_id, snapshot, context, notice))
            return True
        except queue.Full:
            self.dropped += 1      # a backlog of old pictures is worth less than keeping the patrol moving
            return False

    def status(self) -> dict[str, object]:
        return {"enabled": True, "model": self.label, "queued": self._q.qsize(), "described": self.described,
                "failed": self.failed, "dropped": self.dropped, "last_error": self.last_error}

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                aid, snap, ctx, notice = self._q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                text = self.describer.describe(snap, ctx)
                if text and self.store.set_alert_description(aid, text):
                    self.described += 1
                    if notice is not None and self.on_described is not None:
                        try:
                            self.on_described(notice, text)
                        except Exception as e:   # a phone message that fails must not undo the description
                            log.warning("follow-up for alert %s failed (%s)", aid, type(e).__name__)
            except BaseException as e:   # nothing a model or its server does may kill this thread
                self.failed += 1
                # type only: error text could carry addresses or response bodies
                self.last_error = type(e).__name__
                log.warning("description of alert %s failed (%s); the alert stands without one", aid,
                            type(e).__name__)
