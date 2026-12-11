"""Checker: failing tests proving bugs in the Telegram notification feature."""
from __future__ import annotations

import logging

import httpx
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.notify.base import AlertNotice, Notifier
from vpatrol.notify.telegram import TelegramChannel, parse_chats
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

TOKEN = "123456789:AAHsecretSECRETsecretSECRETsecret_xyz"


def _ok_client(record=None, limit_text=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(req)
        if limit_text is not None and req.url.path.endswith("/sendMessage"):
            text = httpx.QueryParams(req.content.decode()).get("text", "")
            if len(text) > limit_text:
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: message is too long"})
        return httpx.Response(200, json={"ok": True})
    return httpx.Client(transport=httpx.MockTransport(handler))


def _notice(i=1, **kw):
    d = dict(alert_id=i, site="S", camera="cam1", check="c", detail="d", site_time="Fri 02:00")
    d.update(kw)
    return AlertNotice(**d)


# 1. main.py sets logging INFO; httpx logs every request URL, which contains the bot token.
def test_token_not_written_to_logs_by_http_client(caplog):
    caplog.set_level(logging.INFO)  # what vpatrol.main configures (basicConfig level=INFO)
    ch = TelegramChannel(TOKEN, ["42"], _ok_client())
    assert ch.send("hello") == (1, None)
    assert TOKEN not in caplog.text, "bot token leaked into application log via httpx INFO logging"


# 2. Error text is truncated to 200 chars BEFORE redaction, so a token straddling the cut leaks partly.
def test_error_redaction_happens_before_truncation():
    def handler(req):
        raise httpx.ConnectError("x" * 120 + f" while connecting to {req.url}")
    ch = TelegramChannel(TOKEN, ["42"], httpx.Client(transport=httpx.MockTransport(handler)))
    reached, err = ch.send("hi")
    assert reached == 0 and err
    assert "123456789:AAH" not in err, f"partial token leaked: {err!r}"


# 3. Text messages are never truncated; Telegram rejects >4096 chars, so a long description loses the alert.
def test_long_alert_text_still_delivered(tmp_path):
    ch = TelegramChannel(TOKEN, ["42"], _ok_client(limit_text=4096))
    n = Notifier(Store(tmp_path / "n.db"), ch)
    n.submit(_notice(description="A person is walking near the parked car. " * 120))
    n.wait_idle()
    assert n.status()["sent"] == 1, f"alert lost: {n.status()['last']}"


# 4. Duplicate chat ids in VP_TELEGRAM_CHATS send every alert twice to the same person.
def test_duplicate_chat_ids_are_deduplicated():
    assert parse_chats("42, 42") == ["42"]


# 5. The unauthenticated test endpoint bypasses the rate limit: anyone reaching the console can
#    make the bot spam every recipient without bound.
def test_test_message_endpoint_is_rate_limited(site, fake, tmp_path):
    sent = []
    store = Store(tmp_path / "e.db")
    notifier = Notifier(store, TelegramChannel(TOKEN, ["42"], _ok_client(sent)), max_per_window=3)
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=0.0, notifier=notifier)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "snaps"))
    for _ in range(20):
        c.post("/api/notifications/test", json={"by": "x"})
    assert len(sent) <= 3, f"{len(sent)} test messages delivered to each recipient"
