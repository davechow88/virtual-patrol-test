"""Alert notifications: new exceptions are pushed to people's phones.

Sending to real people is a one-way door, so nothing is sent unless recipients were configured
explicitly (environment variables on the host, never the repo). Every attempt is audit-logged
(recipient count and outcome only, never tokens or chat ids).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from vpatrol.store.db import Store

log = logging.getLogger("notify")

MAX_PER_WINDOW = 10      # at most this many individual messages ...
WINDOW_S = 600.0         # ... per 10 minutes; beyond that one "too many" notice, then silence
RATE_LIMITED = "too many test messages, wait a few minutes"


@dataclass
class AlertNotice:
    alert_id: int
    site: str
    camera: str
    check: str
    detail: str
    site_time: str
    simulated: bool = False
    description: str | None = None
    snapshot: Path | None = None
    followup: bool = False     # a later message carrying only the AI description of an alert already sent


class Channel(Protocol):
    name: str
    recipients: int

    def send(self, text: str, photo: Path | None = None) -> tuple[int, str | None]:
        """Returns (recipients reached, error text or None). Must never raise."""
        ...


def format_notice(n: AlertNotice, console_url: str | None = None) -> str:
    lines = []
    if n.simulated:
        lines.append("TEST: simulated clock, not a real event")
    if n.followup:
        lines += [f"AI description of the alert at {n.site}", f"{n.camera} · {n.check}", f"Site time: {n.site_time}",
                  n.description or ""]
        if console_url:
            lines.append(f"Console: {console_url}")
        return "\n".join(lines)
    lines += [f"Exception at {n.site}", f"{n.camera} · {n.check}", n.detail, f"Site time: {n.site_time}"]
    if n.description:
        lines.append(n.description)
    if console_url:
        lines.append(f"Console: {console_url}")
    return "\n".join(lines)


class Notifier:
    """Queues notices and sends them from a background thread, so a slow or broken channel never
    delays a patrol."""

    def __init__(self, store: Store, channel: Channel | None, console_url: str | None = None,
                 max_per_window: int = MAX_PER_WINDOW, window_s: float = WINDOW_S):
        self.store, self.channel, self.console_url = store, channel, console_url
        self.max_per_window, self.window_s = max_per_window, window_s
        self._q: queue.Queue[AlertNotice] = queue.Queue()
        self._sent: deque[float] = deque()
        self._tests: deque[float] = deque()
        self._muted = False
        self.last: dict[str, object] | None = None
        self.sent_ok = 0
        self.failed = 0
        if channel is not None:
            threading.Thread(target=self._run, daemon=True, name="notify").start()

    @property
    def configured(self) -> bool:
        return self.channel is not None

    def status(self) -> dict[str, object]:
        return {"configured": self.configured, "channel": self.channel.name if self.channel else None,
                "recipients": self.channel.recipients if self.channel else 0,
                "sent": self.sent_ok, "failed": self.failed, "last": self.last}

    def submit(self, notice: AlertNotice) -> None:
        if self.channel is not None:
            self._q.put(notice)

    def submit_description(self, notice: AlertNotice, text: str) -> None:
        """The AI description arrived after the alert was sent: send it on as a short follow-up message."""
        if self.channel is not None:
            self._q.put(replace(notice, description=text, followup=True, snapshot=None))

    def wait_idle(self, timeout: float = 5.0) -> None:
        """For tests: wait until queued notices were handled."""
        end = time.time() + timeout
        while time.time() < end and self._q.unfinished_tasks:
            time.sleep(0.01)

    def send_test(self, by: str) -> tuple[int, str | None]:
        if self.channel is None:
            return 0, "not configured"
        now = time.time()
        while self._tests and now - self._tests[0] > self.window_s:
            self._tests.popleft()
        if len(self._tests) >= self.max_per_window:
            return 0, RATE_LIMITED
        self._tests.append(now)
        reached, err = self.channel.send("Virtual Patrol: test message. If you can read this, alerts will arrive here.")
        self._record("test", reached, err, actor=by)
        return reached, err

    def _record(self, what: str, reached: int, err: str | None, actor: str = "notifier",
                alert_id: int | None = None) -> None:
        ok = reached > 0 and err is None
        self.sent_ok += ok
        self.failed += not ok
        self.last = {"at": time.time(), "what": what, "ok": ok, "error": err}
        assert self.channel is not None
        self.store.audit(actor, "notification_sent" if ok else "notification_failed",
                         {"channel": self.channel.name, "what": what, "alert": alert_id,
                          "reached": reached, "of": self.channel.recipients, "error": err})

    def _run(self) -> None:
        while True:
            n = self._q.get()
            try:
                self._handle(n)
            except Exception:
                log.exception("notification handling failed")
            finally:
                self._q.task_done()

    def _handle(self, n: AlertNotice) -> None:
        assert self.channel is not None
        now = time.time()
        while self._sent and now - self._sent[0] > self.window_s:
            self._sent.popleft()
        if len(self._sent) >= self.max_per_window:
            if n.followup:
                return   # a description is a nicety: never the one that triggers the "too many" notice
            if not self._muted:
                self._muted = True
                reached, err = self.channel.send(
                    "Virtual Patrol: many exceptions in a short time. Further ones will not be sent individually "
                    "for a while. Check the console.")
                self._record("rate_limit_notice", reached, err)
            return
        if not n.followup:
            self._muted = False
        self._sent.append(now)
        photo = n.snapshot if n.snapshot and n.snapshot.exists() else None
        reached, err = self.channel.send(format_notice(n, self.console_url), photo)
        self._record("alert_description" if n.followup else "alert", reached, err, alert_id=n.alert_id)
