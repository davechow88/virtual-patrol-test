"""Checker: attacks on feature #6 (email) that were tried and CLEARED. All pass today."""
import logging
import smtplib
import ssl
from datetime import datetime
from email import message_from_bytes, policy
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from test_checker_email_common import FakeSmtp, cfg

from vpatrol.api.app import create_app
from vpatrol.notify.base import AlertNotice, Notifier
from vpatrol.notify.mail import EmailChannel, MultiChannel, build_message, deliver, parse_addresses
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.reports.mailer import KEY, ReportMailer
from vpatrol.store.db import Store

TZ = ZoneInfo("Asia/Singapore")


@pytest.fixture
def smtp():
    s = FakeSmtp()
    yield s
    s.close()


# ---- 1. injection ----------------------------------------------------------------------------------
def test_address_parser_rejects_every_injection_shape():
    evil = ['"a b"@x.com', "<a@x.com>", "Name <a@x.com>", "ü@x.com", "a@x.com\x00", "a@x.com\r\nBcc:b@y.com",
            "a@x.com>,<b@y.com", "a@[127.0.0.1]", "a@localhost"]
    for e in evil:
        for a in parse_addresses(e):
            assert all(ch not in a for ch in "\r\n\x00<>\" ")
    assert parse_addresses("a@xn--bcher-kva.com") == ["a@xn--bcher-kva.com"]


@pytest.mark.parametrize("subject", ["x\r\nBcc: e@x.com", "x Bcc: e@x.com", "x\x85Bcc: e@x.com",
                                     "x =?utf-8?q?=0D=0ABcc:_e@x.com?=", "Ünï 中文 " * 30])
def test_subject_cannot_add_headers(subject, smtp):
    m = build_message(cfg(smtp.port), "a@example.com", subject, "b")
    p = message_from_bytes(m.as_bytes())
    assert p["Bcc"] is None and len(m["Subject"]) <= 120
    assert deliver(cfg(smtp.port), ["a@example.com"], subject, "b") == (1, None)
    assert [x[1] for x in smtp.mail] == ["a@example.com"]


def test_dot_lines_long_lines_and_utf8_body_survive(smtp):
    body = ".\n..\n.hidden\nnormal\n" + "y" * 5000 + "\nCafé · 中文\n"
    assert deliver(cfg(smtp.port), ["a@example.com"], "s", body) == (1, None)
    raw = smtp.mail[0][2]
    assert b"\r\n..\r\n" in raw or raw.startswith(b"..")      # smtplib dot-stuffs; the fake server does not
    unstuffed = b"\r\n".join(ln[1:] if ln.startswith(b".") else ln for ln in raw.split(b"\r\n"))
    got = message_from_bytes(unstuffed, policy=policy.default).get_content()
    assert got.replace("\r\n", "\n") == body


def test_alert_subject_is_first_line_of_notice_only(smtp, tmp_path):
    store = Store(tmp_path / "n.db")
    n = Notifier(store, EmailChannel(cfg(smtp.port), ["a@example.com"]))
    n.submit(AlertNotice(1, "Site", "cam\r\nBcc: e@x.com", "chk", "d\r\nBcc: e@x.com", "Mon", False,
                         "AI says\r\nBcc: e@x.com"))
    n.wait_idle()
    p = message_from_bytes(smtp.mail[0][2])
    assert p["Subject"] == "[Virtual Patrol] Exception at Site" and p["Bcc"] is None
    assert [x[1] for x in smtp.mail] == ["a@example.com"]


def test_missing_photo_sends_without_attachment(smtp, tmp_path):
    assert EmailChannel(cfg(smtp.port), ["a@example.com"]).send("x", tmp_path / "gone.jpg") == (1, None)


# ---- 2. TLS -----------------------------------------------------------------------------------------
def test_starttls_not_offered_fails_and_never_sends_credentials():
    s = FakeSmtp(starttls=False)
    try:
        c = cfg(s.port, security="starttls", user="u", password="hunter2")
        reached, err = deliver(c, ["a@example.com"], "s", "b")
        assert reached == 0 and err == "SMTPNotSupportedError"
        assert not any(ln.upper().startswith(("AUTH", "MAIL", "RCPT", "DATA")) for ln in s.lines), s.lines
    finally:
        s.close()


def test_starttls_handshake_failure_never_sends_credentials():
    s = FakeSmtp(starttls=True)
    try:
        reached, err = deliver(cfg(s.port, security="starttls", user="u", password="hunter2"),
                               ["a@example.com"], "s", "b")
        assert reached == 0 and err
        assert not any(ln.upper().startswith(("AUTH", "MAIL")) for ln in s.lines)
    finally:
        s.close()


def test_ssl_against_plain_server_fails(smtp):
    reached, err = deliver(cfg(smtp.port, security="ssl", user="u", password="pw"), ["a@example.com"], "s", "b")
    assert reached == 0 and err and not smtp.mail


def test_starttls_uses_verifying_context(monkeypatch, smtp):
    seen = {}

    def fake_starttls(self, *a, context=None, **kw):
        seen["ctx"] = context
        raise smtplib.SMTPException("stop")
    monkeypatch.setattr(smtplib.SMTP, "starttls", fake_starttls)
    deliver(cfg(smtp.port, security="starttls"), ["a@example.com"], "s", "b")
    assert seen["ctx"].verify_mode == ssl.CERT_REQUIRED and seen["ctx"].check_hostname is True


# ---- 3. secrets / reply text -------------------------------------------------------------------------
def test_reply_text_and_addresses_never_in_errors_audit_or_api(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    s = FakeSmtp(data_reply="554 5.7.1 rejected for secret-reply-text u1 hunter2")
    try:
        c = cfg(s.port, user="u1", password="hunter2")
        store = Store(tmp_path / "n.db")
        n = Notifier(store, MultiChannel([EmailChannel(c, ["victim@bad.test", "a@example.com"])]))
        n.submit(AlertNotice(1, "Site", "cam1", "x", "d", "Mon"))
        n.wait_idle()
        blob = str(store.audit_events()) + str(n.status()) + caplog.text
        for leak in ("hunter2", "secret-reply", "victim", "a@example.com", "no such user"):
            assert leak not in blob, leak
        assert n.status()["last"]["error"] in ("email: SMTPRecipientsRefused", "email: SMTPDataError 554")
    finally:
        s.close()


# ---- 4. failure isolation -----------------------------------------------------------------------------
def test_server_closing_mid_session_never_raises():
    s = FakeSmtp(data_reply="421 closing")
    try:
        reached, err = deliver(cfg(s.port), ["a@example.com", "b@example.com"], "s", "b")
        assert reached == 0 and err
    finally:
        s.close()


def test_dns_failure_never_raises():
    reached, err = deliver(cfg(25, host="nonexistent.invalid", security="starttls"), ["a@example.com"], "s", "b")
    assert reached == 0 and err and "invalid" not in err


# ---- 5/6. routes and scheduler -------------------------------------------------------------------------
@pytest.fixture
def env(site, fake, tmp_path, smtp):
    store = Store(tmp_path / "m.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    rm = ReportMailer(cfg(smtp.port), ["boss@example.com"], "07:00", store, eng.clock, site.site,
                      tmp_path / "sn", site.timezone)
    return rm, store, eng, smtp, site


def test_report_routes_need_login_and_csrf(env, tmp_path):
    from vpatrol.auth.service import AuthService
    rm, store, eng, smtp, site = env
    auth = AuthService(store)
    app = create_app(site, eng.det, store, eng, tmp_path / "sn", auth=auth, mailer=rm)
    anon = TestClient(app)
    assert anon.get("/api/reports/email").status_code == 401
    assert anon.post("/api/reports/email/send").status_code == 401
    a = TestClient(app)
    a.post("/api/auth/setup", json={"username": "david", "password": "correct horse battery",
                                    "code": auth._setup_code})
    assert a.post("/api/reports/email/send").status_code == 403      # no CSRF header
    assert not smtp.mail
    assert "boss" not in str(a.get("/api/reports/email").json())


def test_late_start_sends_once_and_midnight_rollover(env):
    rm, store, eng, smtp, _ = env
    assert rm.tick(datetime(2026, 12, 15, 23, 59, tzinfo=TZ), False) is True
    rm._last_try -= 1000
    assert rm.tick(datetime(2026, 12, 16, 0, 1, tzinfo=TZ), False) is False      # before 07:00 next day
    assert rm.tick(datetime(2026, 12, 16, 7, 0, tzinfo=TZ), False) is True
    assert len(smtp.mail) == 2 and store.get_setting(KEY) == "2026-12-16"


def test_report_time_midnight_and_other_timezone(site, fake, tmp_path, smtp):
    store = Store(tmp_path / "m.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    rm = ReportMailer(cfg(smtp.port), ["b@example.com"], "00:00", store, eng.clock, site.site, tmp_path / "sn",
                      "America/New_York")
    ny = ZoneInfo("America/New_York")
    assert rm.tick(datetime(2026, 3, 8, 0, 0, tzinfo=ny), False) is True
    assert rm.tick(datetime(2026, 3, 8, 3, 30, tzinfo=ny), False) is False


def test_lab_compose_has_no_smtp_env_and_example_has_no_secrets():
    from conftest import ROOT
    lab = (ROOT / "docker-compose.lab.yml").read_text()
    assert "SMTP" not in lab and "EMAIL" not in lab
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line.startswith("VP_SMTP") or line.startswith("VP_EMAIL") or line.startswith("VP_REPORT"):
            assert line.endswith("="), line
