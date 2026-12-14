"""Email alerts and the emailed daily report, against a tiny fake SMTP server (no real mail)."""
import socketserver
import threading
from datetime import datetime
from email import message_from_bytes
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.notify.base import AlertNotice, Notifier
from vpatrol.notify.mail import (
    EmailChannel,
    MailConfigError,
    MultiChannel,
    SmtpConfig,
    build_message,
    deliver,
    parse_addresses,
)
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.reports.mailer import KEY, ReportMailer
from vpatrol.store.db import Store

TZ = ZoneInfo("Asia/Singapore")


class FakeSmtp:
    """Accepts mail on 127.0.0.1; records (mail_from, rcpt, raw message). Rejects addresses at 'bad.test'."""

    def __init__(self, reject_login=False):
        self.mail: list[tuple[str, str, bytes]] = []
        self.logins: list[str] = []
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                w = lambda s: (self.wfile.write(s.encode() + b"\r\n"), self.wfile.flush())  # noqa: E731
                w("220 fake ESMTP")
                frm = ""
                rcpt = ""
                while True:
                    line = self.rfile.readline().decode(errors="replace").rstrip("\r\n")
                    if not line:
                        return
                    cmd = line.upper()
                    if cmd.startswith("EHLO"):
                        w("250-fake")
                        w("250 AUTH PLAIN LOGIN")
                    elif cmd.startswith("AUTH"):
                        outer.logins.append(line)
                        w("535 5.7.8 bad credentials secret-detail" if reject_login else "235 ok")
                    elif cmd.startswith("MAIL FROM"):
                        frm = line.split(":", 1)[1].strip(" <>")
                        w("250 ok")
                    elif cmd.startswith("RCPT TO"):
                        rcpt = line.split(":", 1)[1].strip(" <>")
                        w("550 no such user" if rcpt.endswith("@bad.test") else "250 ok")
                    elif cmd == "DATA":
                        w("354 go")
                        buf = b""
                        while True:
                            ln = self.rfile.readline()
                            if ln == b".\r\n":
                                break
                            buf += ln
                        outer.mail.append((frm, rcpt, buf))
                        w("250 queued")
                    elif cmd == "QUIT":
                        w("221 bye")
                        return
                    else:
                        w("250 ok")

        class S(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True
        self.srv = S(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def smtp():
    s = FakeSmtp()
    yield s
    s.close()


def cfg(smtp, **kw):
    d = dict(host="127.0.0.1", port=smtp.port, sender="patrol@example.com", user=None, password=None,
             security="none")
    d.update(kw)
    return SmtpConfig(**d)


def parsed(raw: bytes):
    return message_from_bytes(raw)


def test_parse_addresses_validates_dedupes_and_caps(caplog):
    got = parse_addresses("A@Example.com, a@example.com; bad@@x.com\nnot-an-email, b.c+d@sub.example.co.uk")
    assert got == ["a@example.com", "b.c+d@sub.example.co.uk"]
    assert "bad@@" not in caplog.text                                  # whole invalid addresses are never logged
    with pytest.raises(MailConfigError):
        parse_addresses(",".join(f"u{i}@example.com" for i in range(21)))
    for evil in ["a@b.com>\r\nBcc: x@y.com", "x@y.com,\nBcc:z@z.com"]:
        assert all("\n" not in a and "\r" not in a for a in parse_addresses(evil))


def test_alert_email_content_attachment_and_separate_messages(smtp, tmp_path):
    photo = tmp_path / "s.jpg"
    photo.write_bytes(b"\xff\xd8jpegdata")
    ch = EmailChannel(cfg(smtp), ["a@example.com", "b@example.com"])
    reached, err = ch.send("Exception at Demo\ncam3 · zone_empty\n1 person\nSite time: Mon 02:00", photo)
    assert (reached, err) == (2, None)
    assert [m[1] for m in smtp.mail] == ["a@example.com", "b@example.com"]
    m = parsed(smtp.mail[0][2])
    assert m["Subject"] == "[Virtual Patrol] Exception at Demo" and m["To"] == "a@example.com"
    assert "b@example.com" not in smtp.mail[0][2].decode()                       # nobody sees other recipients
    kinds = [p.get_content_type() for p in m.walk()]
    assert "image/jpeg" in kinds and "text/plain" in kinds


def test_header_injection_via_subject_is_neutralised(smtp):
    ch = EmailChannel(cfg(smtp), ["a@example.com"])
    ch.send("Exception\r\nBcc: evil@example.com\r\n\r\nspoofed body", None)
    m = parsed(smtp.mail[0][2])
    assert m["Bcc"] is None and m["Subject"] == "[Virtual Patrol] Exception"      # the rest is only body text
    assert [m[1] for m in smtp.mail] == ["a@example.com"]


def test_one_bad_recipient_does_not_block_others(smtp):
    ch = EmailChannel(cfg(smtp), ["x@bad.test", "ok@example.com"])
    reached, err = ch.send("Exception at X", None)
    assert reached == 1 and err and "SMTP" in err and "no such user" not in err


def test_server_down_returns_error_never_raises():
    c = SmtpConfig("127.0.0.1", 1, "p@example.com", None, None, "none")
    reached, err = deliver(c, ["a@example.com"], "s", "b")
    assert reached == 0 and err


def test_password_never_in_errors_or_audit(tmp_path):
    s = FakeSmtp(reject_login=True)
    try:
        c = SmtpConfig("127.0.0.1", s.port, "p@example.com", "user1", "hunter2-secret", "none")
        reached, err = deliver(c, ["a@example.com"], "s", "b")
        assert reached == 0 and err and "hunter2" not in err and "secret-detail" not in err
        store = Store(tmp_path / "n.db")
        n = Notifier(store, EmailChannel(c, ["a@example.com"]))
        n.submit(AlertNotice(1, "Site", "cam1", "x", "d", "Mon 02:00"))
        n.wait_idle()
        assert "hunter2" not in str(store.audit_events())
    finally:
        s.close()


def test_login_sent_when_configured(smtp):
    c = cfg(smtp, user="u", password="pw")
    assert deliver(c, ["a@example.com"], "s", "b") == (1, None)
    assert smtp.logins


def test_config_from_env_rules(monkeypatch):
    for k in ("VP_SMTP_HOST", "VP_SMTP_FROM", "VP_SMTP_SECURITY", "VP_SMTP_PORT"):
        monkeypatch.delenv(k, raising=False)
    assert SmtpConfig.from_env() is None
    monkeypatch.setenv("VP_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("VP_SMTP_FROM", "patrol@example.com")
    c = SmtpConfig.from_env()
    assert c and (c.port, c.security) == (587, "starttls")
    monkeypatch.setenv("VP_SMTP_SECURITY", "none")
    with pytest.raises(MailConfigError):
        SmtpConfig.from_env()                                          # plaintext only for a local server
    monkeypatch.setenv("VP_SMTP_HOST", "localhost")
    assert SmtpConfig.from_env() is not None
    monkeypatch.setenv("VP_SMTP_SECURITY", "ssl")
    monkeypatch.setenv("VP_SMTP_PORT", "99999")
    with pytest.raises(MailConfigError):
        SmtpConfig.from_env()
    monkeypatch.setenv("VP_SMTP_PORT", "465")
    monkeypatch.setenv("VP_SMTP_HOST", "evil host;rm")
    with pytest.raises(MailConfigError):
        SmtpConfig.from_env()
    monkeypatch.setenv("VP_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("VP_SMTP_FROM", "not-an-address")
    with pytest.raises(MailConfigError):
        SmtpConfig.from_env()


def test_email_channel_needs_recipients(smtp, monkeypatch):
    monkeypatch.delenv("VP_EMAIL_ALERTS_TO", raising=False)
    assert EmailChannel.from_env(cfg(smtp)) is None
    assert EmailChannel.from_env(None) is None
    monkeypatch.setenv("VP_EMAIL_ALERTS_TO", "a@example.com")
    assert EmailChannel.from_env(cfg(smtp)).recipients == 1


def test_multichannel_adds_up_and_names_failures(smtp):
    class Tg:
        name, recipients = "telegram", 2

        def send(self, text, photo=None):
            return 2, None
    bad = EmailChannel(cfg(smtp), ["x@bad.test"])
    multi = MultiChannel([Tg(), bad])
    assert multi.name == "telegram+email" and multi.recipients == 3
    reached, err = multi.send("hello")
    assert reached == 2 and err and err.startswith("email:")


def test_build_message_subject_is_one_line_and_capped(smtp):
    m = build_message(cfg(smtp), "a@example.com", "x" * 500 + "\r\nBcc: z@z.com", "body")
    assert "\n" not in m["Subject"] and len(m["Subject"]) <= 120 and m["Bcc"] is None


# ---- daily report mailer ---------------------------------------------------------------------------
@pytest.fixture
def mailer_env(site, fake, tmp_path, smtp):
    from conftest import ROOT

    from vpatrol.contracts import load_site
    site = load_site(ROOT / "config" / "site.yaml")
    store = Store(tmp_path / "m.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    rm = ReportMailer(cfg(smtp), ["boss@example.com"], "07:00", store, eng.clock, site.site, tmp_path / "sn",
                      site.timezone)
    return rm, store, eng, smtp, site


def at(h, m, day=15):
    return datetime(2026, 12, day, h, m, tzinfo=TZ)


def test_report_sent_once_after_time_with_pdf(mailer_env):
    rm, store, eng, smtp, _ = mailer_env
    assert rm.tick(at(6, 59), False) is False and not smtp.mail          # not yet
    assert rm.tick(at(7, 0), False) is True
    m = parsed(smtp.mail[0][2])
    pdf = [p for p in m.walk() if p.get_content_type() == "application/pdf"][0]
    assert pdf.get_payload(decode=True)[:4] == b"%PDF"
    assert rm.tick(at(7, 5), False) is False and rm.tick(at(23, 0), False) is False   # once a day
    assert len(smtp.mail) == 1 and store.get_setting(KEY) == "2026-12-15"
    assert [e["action"] for e in store.audit_events({"report_emailed"})] == ["report_emailed"]


def test_report_not_resent_after_restart(mailer_env):
    rm, store, eng, smtp, site = mailer_env
    rm.tick(at(8, 0), False)
    rm2 = ReportMailer(rm.cfg, rm.to, "07:00", store, eng.clock, site.site, rm.snap_dir, site.timezone)
    assert rm2.tick(at(9, 0), False) is False and len(smtp.mail) == 1
    smtp.mail.clear()
    # next morning's report goes out. (the retry gap is about failures only)
    assert rm2.tick(at(7, 1, day=16), False) is True and len(smtp.mail) == 1


def test_simulated_clock_never_sends(mailer_env):
    rm, store, eng, smtp, _ = mailer_env
    assert rm.tick(at(12, 0), True) is False and not smtp.mail


def test_failed_send_retries_later_and_is_audited(mailer_env, tmp_path):
    rm, store, eng, smtp, site = mailer_env
    rm.cfg = SmtpConfig("127.0.0.1", 1, "p@example.com", None, None, "none")        # nothing listens
    assert rm.tick(at(8, 0), False) is False
    assert store.audit_events({"report_email_failed"}) and store.get_setting(KEY) is None
    assert rm.tick(at(8, 1), False) is False and len(store.audit_events({"report_email_failed"})) == 1   # waits 15 min
    rm._last_try -= 1000
    rm.cfg = cfg(smtp)
    assert rm.tick(at(8, 20), False) is True and store.get_setting(KEY) == "2026-12-15"


def test_attempts_are_capped_per_day(mailer_env):
    rm, store, eng, smtp, _ = mailer_env
    rm.cfg = SmtpConfig("127.0.0.1", 1, "p@example.com", None, None, "none")
    for _ in range(12):
        rm._last_try -= 1000
        rm.tick(at(9, 0), False)
    assert len(store.audit_events({"report_email_failed"})) == 8


def test_from_env_validation(mailer_env, monkeypatch, smtp):
    rm, store, eng, _, site = mailer_env
    monkeypatch.delenv("VP_EMAIL_REPORT_TO", raising=False)
    assert ReportMailer.from_env(cfg(smtp), store, eng.clock, "S", ".", "Asia/Singapore") is None
    monkeypatch.setenv("VP_EMAIL_REPORT_TO", "a@example.com")
    monkeypatch.setenv("VP_REPORT_TIME", "25:00")
    with pytest.raises(MailConfigError):
        ReportMailer.from_env(cfg(smtp), store, eng.clock, "S", ".", "Asia/Singapore")
    monkeypatch.setenv("VP_REPORT_TIME", "06:30")
    assert ReportMailer.from_env(cfg(smtp), store, eng.clock, "S", ".", "Asia/Singapore").at == "06:30"


def test_send_now_endpoint_roles_and_rate_limit(mailer_env, tmp_path):
    from vpatrol.auth.service import AuthService
    rm, store, eng, smtp, site = mailer_env
    auth = AuthService(store)
    app = create_app(site, eng.det, store, eng, tmp_path / "sn", auth=auth, mailer=rm)
    a = TestClient(app)
    r = a.post("/api/auth/setup", json={"username": "david", "password": "correct horse battery",
                                        "code": auth._setup_code})
    a.headers["X-VP-CSRF"] = r.json()["csrf"]
    a.post("/api/users", json={"username": "olivia", "password": "correct horse battery1", "role": "operator"})
    o = TestClient(app)
    ro = o.post("/api/auth/login", json={"username": "olivia", "password": "correct horse battery1"})
    o.headers["X-VP-CSRF"] = ro.json()["csrf"]
    assert o.get("/api/reports/email").json()["configured"] is True
    assert o.post("/api/reports/email/send").status_code == 403
    assert a.post("/api/reports/email/send").json() == {"status": "sent", "reached": 1, "recipients": 1}
    assert a.post("/api/reports/email/send").status_code == 429
    ev = store.audit_events({"report_emailed"})
    assert ev[0]["actor"] == "david" and "boss@example.com" not in str(ev)


def test_no_mailer_endpoints_when_not_configured(site, fake, tmp_path):
    store = Store(tmp_path / "x.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn"))
    assert c.get("/api/reports/email").json() == {"configured": False}
    assert c.post("/api/reports/email/send").status_code == 409


def test_lab_mode_builds_no_email(monkeypatch, tmp_path):
    from vpatrol.main import make_notifier, make_report_mailer
    monkeypatch.setenv("VP_SMTP_HOST", "localhost")
    monkeypatch.setenv("VP_SMTP_FROM", "p@example.com")
    monkeypatch.setenv("VP_SMTP_SECURITY", "none")
    monkeypatch.setenv("VP_EMAIL_ALERTS_TO", "a@example.com")
    monkeypatch.setenv("VP_EMAIL_REPORT_TO", "a@example.com")
    store = Store(tmp_path / "l.db")
    assert make_notifier(store, lab_mode=True).configured is False
    assert make_report_mailer(True, store, None, None, tmp_path) is None   # type: ignore[arg-type]
    assert make_notifier(store, lab_mode=False).status()["channel"] == "email"
