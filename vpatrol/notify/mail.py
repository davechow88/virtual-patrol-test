"""Email channel (SMTP) for alerts, and the shared SMTP settings used by the emailed daily report.

Sending email to real people is a one-way door, so nothing is sent unless the host, the sender and an explicit
recipient list are set in the host's environment (.env, never the repo). The SMTP password lives only there.
Every message is sent separately to each recipient, so one bad address cannot block the others and nobody sees
anyone else's address. Errors are reported by type and SMTP code only, never with the password.
"""
from __future__ import annotations

import logging
import os
import re
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

log = logging.getLogger("notify")

_ADDR = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}$")
MAX_RECIPIENTS = 20
SUBJECT_MAX = 120
LOCAL_HOSTS = {"localhost", "127.0.0.1", "host.docker.internal"}
TIMEOUT_S = 20


class MailConfigError(ValueError):
    pass


def parse_addresses(raw: str, what: str = "recipient") -> list[str]:
    out: list[str] = []
    for part in re.split(r"[,;\s]+", raw.strip()):
        if not part:
            continue
        p = part.lower()
        if _ADDR.match(p) and len(p) <= 254:
            if p not in out:
                out.append(p)
        else:
            log.warning("ignoring invalid %s address %r", what, part[:3] + "…")   # never echo a whole address
    if len(out) > MAX_RECIPIENTS:
        raise MailConfigError(f"at most {MAX_RECIPIENTS} {what} addresses")
    return out


@dataclass
class SmtpConfig:
    host: str
    port: int
    sender: str
    user: str | None
    password: str | None
    security: str   # "starttls" | "ssl" | "none"

    @classmethod
    def from_env(cls) -> SmtpConfig | None:
        host = os.environ.get("VP_SMTP_HOST", "").strip().lower()
        sender = os.environ.get("VP_SMTP_FROM", "").strip().lower()
        if not host or not sender:
            return None
        if not _ADDR.match(sender):
            raise MailConfigError("VP_SMTP_FROM is not a valid email address")
        if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", host):
            raise MailConfigError("VP_SMTP_HOST must be a host name")
        security = (os.environ.get("VP_SMTP_SECURITY") or "starttls").strip().lower()
        if security not in ("starttls", "ssl", "none"):
            raise MailConfigError("VP_SMTP_SECURITY must be starttls, ssl or none")
        try:
            port = int(os.environ.get("VP_SMTP_PORT") or {"starttls": 587, "ssl": 465, "none": 25}[security])
        except ValueError:
            raise MailConfigError("VP_SMTP_PORT must be a number") from None
        if not 1 <= port <= 65535:
            raise MailConfigError("VP_SMTP_PORT must be 1-65535")
        user = os.environ.get("VP_SMTP_USER", "").strip() or None
        password = os.environ.get("VP_SMTP_PASSWORD") or None
        if security == "none" and host not in LOCAL_HOSTS:
            raise MailConfigError("VP_SMTP_SECURITY=none is only allowed for a local mail server; "
                                  "use starttls or ssl for a real one")
        return cls(host, port, sender, user, password, security)


def _error_text(e: BaseException) -> str:
    """Type and SMTP code only: the server's reply text or our own message could echo credentials."""
    code = getattr(e, "smtp_code", None)
    return f"{type(e).__name__}" + (f" {code}" if code else "")


def _connect(cfg: SmtpConfig) -> smtplib.SMTP:
    ctx = ssl.create_default_context()
    if cfg.security == "ssl":
        s: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=TIMEOUT_S, context=ctx)
    else:
        s = smtplib.SMTP(cfg.host, cfg.port, timeout=TIMEOUT_S)
    try:
        s.ehlo()
        if cfg.security == "starttls":
            s.starttls(context=ctx)
            s.ehlo()
        if cfg.user and cfg.password:
            s.login(cfg.user, cfg.password)
    except BaseException:
        try:
            s.close()
        except Exception:
            pass
        raise
    return s


def build_message(cfg: SmtpConfig, to: str, subject: str, body: str, photo: bytes | None = None,
                  attachment: tuple[str, bytes, str, str] | None = None) -> EmailMessage:
    m = EmailMessage()
    m["From"] = cfg.sender
    m["To"] = to
    m["Subject"] = " ".join(subject.split())[:SUBJECT_MAX]      # one line: no header injection
    m["Date"] = formatdate(localtime=False)
    m["Message-ID"] = make_msgid(domain=cfg.sender.split("@", 1)[1])
    m["Auto-Submitted"] = "auto-generated"
    m.set_content(body)
    if photo is not None:
        m.add_attachment(photo, maintype="image", subtype="jpeg", filename="snapshot.jpg")
    if attachment is not None:
        name, data, maintype, subtype = attachment
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m


def deliver(cfg: SmtpConfig, recipients: list[str], subject: str, body: str, photo: Path | None = None,
            attachment: tuple[str, bytes, str, str] | None = None) -> tuple[int, str | None]:
    """One message per recipient over one connection. Returns (reached, first error or None). Never raises."""
    reached, first_err = 0, None
    pic: bytes | None = None
    if photo is not None:      # read once; an unreadable picture means a text-only email, never a lost alert
        try:
            if photo.stat().st_size <= 4_000_000:
                pic = photo.read_bytes()
        except OSError:
            pic = None
    deadline = time.monotonic() + 3 * TIMEOUT_S      # one overall limit, so a slow server cannot hold up later alerts
    try:
        s = _connect(cfg)
    except BaseException as e:
        return 0, _error_text(e)
    try:
        for to in recipients:
            if time.monotonic() > deadline:
                first_err = first_err or "TimeoutError"
                break
            try:
                s.send_message(build_message(cfg, to, subject, body, pic, attachment),
                               from_addr=cfg.sender, to_addrs=[to])
                reached += 1
            except Exception as e:
                first_err = first_err or _error_text(e)
    finally:
        try:
            s.quit()
        except Exception:
            pass
    return reached, first_err


class EmailChannel:
    name = "email"

    def __init__(self, cfg: SmtpConfig, recipients: list[str]):
        self.cfg, self.to = cfg, recipients
        self.recipients = len(recipients)

    @classmethod
    def from_env(cls, cfg: SmtpConfig | None) -> EmailChannel | None:
        if cfg is None:
            return None
        to = parse_addresses(os.environ.get("VP_EMAIL_ALERTS_TO", ""), "alert")
        return cls(cfg, to) if to else None

    def send(self, text: str, photo: Path | None = None) -> tuple[int, str | None]:
        first = text.strip().splitlines()[0] if text.strip() else "alert"
        return deliver(self.cfg, self.to, f"[Virtual Patrol] {first}", text, photo)


class MultiChannel:
    """Send through several channels (e.g. Telegram and email). Reaches the sum of the recipients reached."""

    def __init__(self, channels: list):
        self.channels = channels
        self.name = "+".join(c.name for c in channels)
        self.recipients = sum(c.recipients for c in channels)

    def send(self, text: str, photo: Path | None = None) -> tuple[int, str | None]:
        reached, err = 0, None
        for c in self.channels:
            n, e = c.send(text, photo)
            reached += n
            err = err or (f"{c.name}: {e}" if e else None)
        return reached, err
