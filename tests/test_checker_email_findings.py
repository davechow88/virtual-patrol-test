"""Checker findings for feature #6 (email). Each test FAILS today and documents one proven defect."""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from test_checker_email_common import FakeSmtp, cfg

from vpatrol.notify import mail
from vpatrol.notify.mail import EmailChannel, deliver
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.reports.mailer import KEY, ReportMailer
from vpatrol.store.db import Store

TZ = ZoneInfo("Asia/Singapore")


@pytest.fixture
def smtp():
    s = FakeSmtp()
    yield s
    s.close()


def _mailer(site, fake, tmp_path, port, to):
    store = Store(tmp_path / "m.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    return ReportMailer(cfg(port), to, "07:00", store, eng.clock, site.site, tmp_path / "sn", site.timezone), store


def test_partial_report_delivery_is_resent_to_recipients_who_already_got_it(site, fake, tmp_path, smtp):
    """MEDIUM. vpatrol/reports/mailer.py:93 (`ok = reached > 0 and err is None`) + :76-81.
    With one bad address on VP_EMAIL_REPORT_TO, every scheduled retry (every 15 min, up to 8/day, and 8 more
    after every restart since _attempts is in memory) re-sends the full PDF to every good recipient: the
    good recipient gets up to 8+ copies a day. send_now also reports 502 'not delivered' although it was.
    Fix: on partial delivery mark the day as sent (or remember per-recipient success and retry only failures)."""
    rm, store = _mailer(site, fake, tmp_path, smtp.port, ["boss@example.com", "typo@bad.test"])
    for minute in (0, 20, 40):
        rm._last_try -= 1000                       # 15-minute retry gap elapsed
        rm.tick(datetime(2026, 12, 15, 8, minute, tzinfo=TZ), False)
    copies = [m for m in smtp.mail if m[1] == "boss@example.com"]
    assert len(copies) == 1, f"boss got {len(copies)} copies of the same daily report"
    assert store.get_setting(KEY) == "2026-12-15"


def test_unreadable_snapshot_drops_the_whole_alert_email(smtp, tmp_path):
    """LOW. vpatrol/notify/mail.py:113-114 (build_message reads the photo inside the per-recipient try).
    If the snapshot exists but cannot be read (deleted between exists() and read_bytes(), permission error,
    or a directory), build_message raises for every recipient, so NO email alert goes out at all, whereas
    the Telegram channel falls back to sending the text. Fix: read the photo once in deliver() under
    try/except OSError and send without the attachment on failure."""
    photo = tmp_path / "snap.jpg"
    photo.mkdir()                                  # exists(), small st_size, but read_bytes() raises
    reached, err = EmailChannel(cfg(smtp.port), ["a@example.com", "b@example.com"]).send("Exception at X", photo)
    assert reached == 2 and err is None, (reached, err)


def test_deliver_has_no_overall_deadline(monkeypatch):
    """LOW. vpatrol/notify/mail.py:121-140 (TIMEOUT_S is per socket operation only).
    A slow/dripping SMTP server that answers each command just inside the timeout makes one deliver() take
    about (2 + 4 x recipients) x TIMEOUT_S: with 20 recipients and TIMEOUT_S=20 that is ~27 minutes per
    alert. The Notifier has one worker thread, so every later alert (Telegram included, via MultiChannel)
    waits behind it; the report mailer thread / send-now request is blocked as long.
    Scaled here: TIMEOUT_S=0.3, server replies after 0.2 s, 5 recipients -> ~4.6 s.
    Fix: an overall deadline per deliver() (e.g. 60 s) checked between recipients, or send in a worker."""
    monkeypatch.setattr(mail, "TIMEOUT_S", 0.3)
    s = FakeSmtp(delay=0.2)
    try:
        t0 = time.time()
        reached, err = deliver(cfg(s.port), [f"u{i}@example.com" for i in range(5)], "s", "b")
        elapsed = time.time() - t0
    finally:
        s.close()
    assert reached < 5                             # fixed: the overall deadline cut the slow delivery short
    assert elapsed < 6 * mail.TIMEOUT_S, f"one deliver() took {elapsed:.1f}s with TIMEOUT_S={mail.TIMEOUT_S}"
