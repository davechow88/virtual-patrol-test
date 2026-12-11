"""Notifications: formatting, Telegram calls (fake server), throttling, token secrecy, engine wiring, API."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.notify.base import AlertNotice, Notifier, format_notice
from vpatrol.notify.telegram import TelegramChannel, parse_chats
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

TOKEN = "123456:SECRET-TOKEN-VALUE"


class FakeTelegram:
    """Records requests; behaves per `mode`."""

    def __init__(self, mode="ok"):
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.mode = mode

    def handler(self, req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        body = req.content.decode("latin-1")
        self.calls.append((method, {"raw": body}))
        if self.mode == "down":
            raise httpx.ConnectError(f"cannot reach {req.url}")
        if self.mode == "photo_bad" and method == "sendPhoto":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: wrong file"})
        if self.mode == "blocked":
            return httpx.Response(403, json={"ok": False, "description": "Forbidden: bot was blocked by the user"})
        return httpx.Response(200, json={"ok": True})

    def channel(self, chats=("111",)):
        return TelegramChannel(TOKEN, list(chats), httpx.Client(transport=httpx.MockTransport(self.handler)))


def _notice(snap=None, **kw):
    base = dict(alert_id=1, site="Demo Site", camera="cam2", check="zone_empty:driveway[person]",
                detail="1 person detected in driveway", site_time="Fri 02:00")
    base.update(kw)
    return AlertNotice(snapshot=snap, **base)


def test_format_includes_what_where_when():
    t = format_notice(_notice(description="A person near a car"), "http://x:8080")
    assert "cam2 · zone_empty:driveway[person]" in t and "1 person detected" in t
    assert "Fri 02:00" in t and "A person near a car" in t and "Console: http://x:8080" in t
    assert "TEST" not in t
    assert format_notice(_notice(simulated=True)).startswith("TEST: simulated clock")


def test_parse_chats():
    assert parse_chats("123, -100456\n789") == ["123", "-100456", "789"]
    assert parse_chats("abc, 12;3, ") == []
    assert parse_chats("") == []


def test_from_env_needs_token_and_recipients(monkeypatch):
    monkeypatch.delenv("VP_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("VP_TELEGRAM_CHATS", raising=False)
    assert TelegramChannel.from_env() is None
    monkeypatch.setenv("VP_TELEGRAM_TOKEN", TOKEN)
    assert TelegramChannel.from_env() is None  # token alone sends nothing: no recipients approved
    monkeypatch.setenv("VP_TELEGRAM_CHATS", "42")
    ch = TelegramChannel.from_env()
    assert ch is not None and ch.recipients == 1


def test_text_vs_photo_and_every_recipient(tmp_path):
    ft = FakeTelegram()
    ch = ft.channel(["1", "2"])
    assert ch.send("hello") == (2, None)
    assert [m for m, _ in ft.calls] == ["sendMessage", "sendMessage"]
    img = tmp_path / "s.jpg"
    img.write_bytes(b"\xff\xd8fake")
    ft.calls.clear()
    assert ch.send("with pic", img) == (2, None)
    assert [m for m, _ in ft.calls] == ["sendPhoto", "sendPhoto"]


def test_photo_failure_falls_back_to_text(tmp_path):
    ft = FakeTelegram("photo_bad")
    img = tmp_path / "s.jpg"
    img.write_bytes(b"x")
    assert ft.channel().send("alert", img) == (1, None)
    assert [m for m, _ in ft.calls] == ["sendPhoto", "sendMessage"]


def test_errors_never_leak_the_token_and_never_raise():
    for mode in ("down", "blocked"):
        reached, err = FakeTelegram(mode).channel().send("x")
        assert reached == 0 and err
        assert TOKEN not in err and "SECRET" not in err


def test_one_bad_recipient_does_not_block_others():
    ft = FakeTelegram()
    orig = ft.handler

    def handler(req):
        if b"chat_id=2" in req.content:
            return httpx.Response(403, json={"description": "blocked"})
        return orig(req)
    ft.handler = handler
    reached, err = ft.channel(["1", "2", "3"]).send("x")
    assert reached == 2 and err


def test_notifier_sends_audits_and_never_logs_secrets(tmp_path):
    store = Store(tmp_path / "n.db")
    ft = FakeTelegram()
    n = Notifier(store, ft.channel(), "http://console")
    n.submit(_notice())
    n.wait_idle()
    assert len(ft.calls) == 1 and n.status()["sent"] == 1
    log = store.audit_log()
    assert log[0]["action"] == "notification_sent"
    assert TOKEN not in str(log) and "111" not in str(log)  # no token, no chat id in the audit trail
    assert store.verify_audit()["ok"]


def test_failed_send_is_audited_and_status_shows_it(tmp_path):
    store = Store(tmp_path / "n.db")
    n = Notifier(store, FakeTelegram("down").channel())
    n.submit(_notice())
    n.wait_idle()
    assert n.status()["failed"] == 1 and n.status()["last"]["ok"] is False
    assert store.audit_log()[0]["action"] == "notification_failed"


def test_flood_is_limited_with_one_notice(tmp_path):
    store = Store(tmp_path / "n.db")
    ft = FakeTelegram()
    n = Notifier(store, ft.channel(), max_per_window=3, window_s=600)
    for i in range(8):
        n.submit(_notice(alert_id=i))
    n.wait_idle()
    texts = [c[1]["raw"] for c in ft.calls]
    assert len(texts) == 4  # 3 alerts + exactly one "too many" notice
    assert "many+exceptions" in texts[-1] or "many exceptions" in texts[-1]


def test_no_channel_means_nothing_queued(tmp_path):
    n = Notifier(Store(tmp_path / "n.db"), None)
    n.submit(_notice())
    assert not n.configured and n.status()["recipients"] == 0
    assert n.send_test("x") == (0, "not configured")


def _engine(site, fake, tmp_path, ft):
    store = Store(tmp_path / "e.db")
    notifier = Notifier(store, ft.channel())
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=0.0, notifier=notifier)
    return eng, store, notifier


def test_engine_notifies_once_per_new_exception_not_per_round(site, fake, tmp_path):
    ft = FakeTelegram()
    eng, store, notifier = _engine(site, fake, tmp_path, ft)
    fake.online[site.cameras[0].id] = False        # a camera that is down raises exceptions
    tour = eng._tour(site.tours[0].id)
    eng.run_round(tour)
    notifier.wait_idle()
    raised = len(store.alerts("open"))
    assert raised >= 1 and len(ft.calls) == raised   # one message per new exception
    eng.run_round(tour)                              # still down: same open exceptions, no repeats
    notifier.wait_idle()
    assert len(store.alerts("open")) == raised and len(ft.calls) == raised


def test_notification_failure_never_breaks_the_patrol(site, fake, tmp_path):
    eng, store, notifier = _engine(site, fake, tmp_path, FakeTelegram("down"))
    fake.online[site.cameras[0].id] = False
    rid = eng.run_round(eng._tour(site.tours[0].id))
    notifier.wait_idle()
    assert store.rounds(1)[0]["id"] == rid and store.alerts("open")


@pytest.fixture
def client(site, fake, tmp_path):
    ft = FakeTelegram()
    eng, store, notifier = _engine(site, fake, tmp_path, ft)
    return TestClient(create_app(site, fake, store, eng, tmp_path / "snaps")), ft, store


def test_api_status_and_test_message(client):
    c, ft, store = client
    s = c.get("/api/notifications").json()
    assert s["configured"] and s["recipients"] == 1 and "token" not in str(s).lower()
    r = c.post("/api/notifications/test", json={"by": "David"})
    assert r.status_code == 200 and r.json()["reached"] == 1
    assert any("test+message" in c_[1]["raw"].lower() for c_ in ft.calls)
    assert store.audit_log()[0]["actor"] == "David"


def test_api_when_not_configured(site, fake, tmp_path):
    store = Store(tmp_path / "x.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "snaps", notifier=Notifier(store, None))
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "snaps"))
    assert c.get("/api/notifications").json()["configured"] is False
    assert c.post("/api/notifications/test", json={}).status_code == 409
