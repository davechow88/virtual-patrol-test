"""Emails the daily patrol report (PDF) once a day at a set site time.

Opt-in: needs the SMTP settings and VP_EMAIL_REPORT_TO. Runs on the site clock but never on a simulated one,
so a demo clock cannot trigger real emails. What was sent today is kept in the database, so a restart does
not send it twice. Failures retry every 15 minutes (at most 8 times a day) and are audited.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from vpatrol.notify.mail import MailConfigError, SmtpConfig, deliver, parse_addresses
from vpatrol.patrol.clock import SiteClock
from vpatrol.reports.daily import build_daily_report
from vpatrol.store.db import Store

log = logging.getLogger("report")
KEY = "report_last_sent"
RETRY_S, MAX_ATTEMPTS = 900.0, 8
SEND_NOW_MIN_GAP_S = 300.0


class ReportMailer:
    def __init__(self, cfg: SmtpConfig, recipients: list[str], at: str, store: Store, clock: SiteClock,
                 site_name: str, snap_dir: str | Path, timezone: str):
        self.cfg, self.to, self.at = cfg, recipients, at
        self.store, self.clock, self.site_name, self.snap_dir, self.tz = store, clock, site_name, snap_dir, timezone
        self.recipients = len(recipients)
        self._attempts: dict[str, int] = {}
        self._last_try = 0.0
        self._last_now = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.last: dict[str, Any] | None = None

    @classmethod
    def from_env(cls, cfg: SmtpConfig | None, store: Store, clock: SiteClock, site_name: str,
                 snap_dir: str | Path, timezone: str) -> ReportMailer | None:
        if cfg is None:
            return None
        to = parse_addresses(os.environ.get("VP_EMAIL_REPORT_TO", ""), "report")
        if not to:
            return None
        at = (os.environ.get("VP_REPORT_TIME") or "07:00").strip()
        if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", at):
            raise MailConfigError("VP_REPORT_TIME must be HH:MM (24h, site time)")
        return cls(cfg, to, at, store, clock, site_name, snap_dir, timezone)

    def status(self) -> dict[str, Any]:
        return {"configured": True, "recipients": self.recipients, "at": self.at,
                "last_sent_day": self.store.get_setting(KEY), "last": self.last}

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="report-mail").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(30):
            try:
                self.tick(self.clock.now(), self.clock.simulated)
            except Exception:
                log.exception("report mailer tick failed")

    def tick(self, now: datetime, simulated: bool) -> bool:
        """Send today's report if it is due. Returns True if one was sent."""
        if simulated:
            return False
        today = now.strftime("%Y-%m-%d")
        if self.store.get_setting(KEY) == today or now.strftime("%H:%M") < self.at:
            return False
        if self._attempts.get(today, 0) >= MAX_ATTEMPTS or time.time() - self._last_try < RETRY_S:
            return False
        self._attempts = {today: self._attempts.get(today, 0) + 1}
        self._last_try = time.time()
        ok = self._send("scheduled", "report")
        if ok:
            self.store.set_setting(KEY, today)
        return ok

    def send_now(self, by: str) -> tuple[bool, str | None]:
        """Admin button: send the last 24 hours now. At most once every five minutes."""
        with self._lock:
            if time.time() - self._last_now < SEND_NOW_MIN_GAP_S:
                return False, "wait a few minutes before sending again"
            self._last_now = time.time()
        ok = self._send("manual", by)
        return ok, None if ok else (self.last or {}).get("error") or "not delivered"

    def last_reached(self) -> int:
        return int((self.last or {}).get("reached") or 0)

    def _send(self, what: str, actor: str) -> bool:
        day = self.clock.now().strftime("%d %b %Y")
        try:
            pdf = build_daily_report(self.store, self.site_name, self.snap_dir, 24, self.tz)
            body = (f"Daily patrol report for {self.site_name}, last 24 hours up to {self.clock.now():%d %b %H:%M} "
                    f"site time.\nThe full report is attached as a PDF.\n")
            reached, err = deliver(self.cfg, self.to, f"[Virtual Patrol] Daily report {day}", body,
                                   attachment=("patrol-report.pdf", pdf, "application", "pdf"))
        except Exception as e:
            reached, err = 0, type(e).__name__
        ok = reached > 0      # partly delivered counts: a retry would send it again to people who already have it
        self.last = {"at": time.time(), "what": what, "ok": ok, "error": err, "reached": reached}
        self.store.audit(actor, "report_emailed" if ok else "report_email_failed",
                         {"what": what, "reached": reached, "of": self.recipients, "error": err})
        return ok
