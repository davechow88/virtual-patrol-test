"""AI descriptions by a local model: background, opt-in, never blocks patrol, never leaves the machine."""
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from conftest import person
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.describe.ollama import DescriberConfigError, OllamaDescriber, check_url, clean
from vpatrol.describe.worker import DescribeWorker
from vpatrol.main import make_describer
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store


class FakeOllama:
    def __init__(self, reply="A person stands near the door.\n", status=200, delay=0.0):
        self.reply, self.status, self.delay, self.requests = reply, status, delay, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                outer.requests.append((self.path, json.loads(self.rfile.read(n))))
                time.sleep(outer.delay)
                body = json.dumps({"response": outer.reply}).encode()
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def ollama():
    f = FakeOllama()
    yield f
    f.close()


def snap(tmp_path, data=b"\xff\xd8fakejpeg"):
    p = tmp_path / "s.jpg"
    p.write_bytes(data)
    return p


def test_ollama_request_and_cleaning(ollama, tmp_path):
    d = OllamaDescriber(ollama.url, "moondream")
    out = d.describe(snap(tmp_path), "cam3: 1 person detected\x00 in corridor")
    assert out == "A person stands near the door."
    path, body = ollama.requests[0]
    assert path == "/api/generate" and body["model"] == "moondream" and body["stream"] is False
    assert base64.b64decode(body["images"][0]) == b"\xff\xd8fakejpeg"
    assert "\x00" not in body["prompt"] and "identity" in body["prompt"]      # asks not to identify people


def test_clean_caps_and_strips():
    assert clean("a\n\nb\t\x07c " + "x" * 1000).startswith("a b c ") and len(clean("x" * 1000)) == 400


@pytest.mark.parametrize("url", ["https://ollama:11434", "http://example.com:11434", "http://8.8.8.8:11434",
                                 "http://user:pw@ollama:11434", "http://ollama:11434/x", "http://ollama:99999",
                                 "http://ollama:11434?x=1", "ftp://ollama", "http://OLLAMA.evil.com",
                                 "http://ollama.evil.com:11434", "http://169.254.169.254"])
def test_url_guard_refuses_outside_hosts(url):
    with pytest.raises(DescriberConfigError):
        check_url(url)


@pytest.mark.parametrize("url", ["http://ollama:11434", "http://localhost:11434", "http://127.0.0.1:1234",
                                 "http://host.docker.internal:11434", "http://ollama"])
def test_url_guard_allows_local(url):
    assert check_url(url).startswith("http://")


def test_bad_model_name_refused():
    with pytest.raises(DescriberConfigError):
        OllamaDescriber("http://ollama:11434", "bad model; rm -rf")


def test_http_error_raises(tmp_path):
    f = FakeOllama(status=500)
    try:
        with pytest.raises(Exception):  # noqa: B017
            OllamaDescriber(f.url).describe(snap(tmp_path), "x")
    finally:
        f.close()


def test_huge_snapshot_refused(ollama, tmp_path):
    with pytest.raises(ValueError):
        OllamaDescriber(ollama.url).describe(snap(tmp_path, b"x" * 4_000_001), "x")


def test_store_description_once_and_audit_chain(tmp_path):
    s = Store(tmp_path / "d.db")
    aid = s.raise_alert("cam1", "zone_empty:lobby", "1 person", "s.jpg", 1)
    assert s.set_alert_description(aid, "A person in the lobby.") is True
    assert s.set_alert_description(aid, "overwritten?") is False       # first description stands
    assert s.set_alert_description(999, "x") is False
    assert s.alerts()[0]["description"] == "A person in the lobby."
    assert s.verify_audit()["ok"]
    s._db.execute("UPDATE alerts SET description='tampered'")           # editing the table is still detected
    s._db.commit()
    assert not s.verify_audit()["ok"]


def wait_for(cond, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_worker_adds_description_later_and_counts(tmp_path, ollama):
    s = Store(tmp_path / "w.db")
    aid = s.raise_alert("cam1", "x", "d", "s.jpg", 1)
    w = DescribeWorker(OllamaDescriber(ollama.url), s)
    w.start()
    assert w.submit(aid, snap(tmp_path), "cam1: d")
    assert wait_for(lambda: s.alerts()[0]["description"])
    assert w.status()["described"] == 1 and s.verify_audit()["ok"]
    w.stop()


def test_worker_failure_leaves_alert_and_reports_type_only(tmp_path):
    s = Store(tmp_path / "w.db")
    aid = s.raise_alert("cam1", "x", "d", "s.jpg", 1)

    class Boom:
        def describe(self, snapshot, context):
            raise RuntimeError("secret http://internal:1234 detail")
    w = DescribeWorker(Boom(), s)
    w.start()
    w.submit(aid, snap(tmp_path), "c")
    assert wait_for(lambda: w.failed == 1)
    assert s.alerts()[0]["description"] is None
    assert w.status()["last_error"] == "RuntimeError" and "internal" not in json.dumps(w.status())
    w.stop()


def test_worker_queue_is_bounded(tmp_path):
    s = Store(tmp_path / "w.db")
    w = DescribeWorker(OllamaDescriber("http://127.0.0.1:9"), s)       # never started: nothing drains
    results = [w.submit(i, tmp_path / "x.jpg", "c") for i in range(30)]
    assert results.count(True) == 20 and w.dropped == 10


def test_slow_model_does_not_delay_the_patrol(site, fake, tmp_path):
    started = threading.Event()

    class Slow:
        def describe(self, snapshot, context):
            started.set()
            time.sleep(3)
            return "late description"
    store = Store(tmp_path / "e.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01, describer=Slow())
    eng.start()
    try:
        fake.dets["cam3"] = [person(0.3, 0.2, 0.5, 0.9)]
        t0 = time.time()
        eng.run_round(site.tours[0])
        assert time.time() - t0 < 2.5                                 # the round did not wait for the model
        a = store.alerts("open")[0]
        assert a["description"] is None                               # alert exists at once, without one
        assert wait_for(lambda: store.alerts("open")[0]["description"] == "late description", 8)
        assert store.verify_audit()["ok"]
    finally:
        eng.stop()


def test_status_endpoint_and_off_by_default(site, fake, tmp_path, ollama):
    store = Store(tmp_path / "e.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    assert TestClient(create_app(site, fake, store, eng, tmp_path / "sn")).get("/api/describer").json() == {
        "enabled": False}
    eng2 = PatrolEngine(site, fake, store, tmp_path / "sn2", time_scale=0.01, describer=OllamaDescriber(ollama.url))
    st = TestClient(create_app(site, fake, store, eng2, tmp_path / "sn2")).get("/api/describer").json()
    assert st["enabled"] is True and st["model"] and "url" not in json.dumps(st)


def test_make_describer_env_and_lab(monkeypatch):
    monkeypatch.delenv("VP_DESCRIBER", raising=False)
    assert make_describer(False) is None
    monkeypatch.setenv("VP_DESCRIBER", "ollama")
    assert isinstance(make_describer(False), OllamaDescriber)
    assert make_describer(True) is None                               # never in lab mode
    monkeypatch.setenv("VP_OLLAMA_URL", "http://example.com:11434")
    with pytest.raises(SystemExit):
        make_describer(False)


def test_clean_cuts_at_last_full_sentence():
    t = "The image shows a hall with a person walking. " * 12
    out = clean(t)
    assert out.endswith(".") and len(out) <= 400
    assert clean("Short and cut") == "Short and cut"


def test_description_follow_up_goes_to_phone_once(tmp_path, ollama):
    import httpx

    from vpatrol.notify.base import AlertNotice, Notifier
    from vpatrol.notify.telegram import TelegramChannel
    sent = []

    def handler(req):
        sent.append((req.url.path.rsplit("/", 1)[-1], req.content.decode("latin-1")))
        return httpx.Response(200, json={"ok": True})
    ch = TelegramChannel("1:T", ["111"], httpx.Client(transport=httpx.MockTransport(handler)))
    s = Store(tmp_path / "w.db")
    n = Notifier(s, ch)
    aid = s.raise_alert("cam1", "x", "d", "s.jpg", 1)
    w = DescribeWorker(OllamaDescriber(ollama.url), s)
    w.on_described = n.submit_description
    w.start()
    notice = AlertNotice(aid, "Site", "cam1", "x", "d", "Fri 02:00")
    w.submit(aid, snap(tmp_path), "cam1: d", notice)
    w.submit(aid + 99, snap(tmp_path), "cam1: d", notice)       # alert gone: no description, no message
    assert wait_for(lambda: s.alerts()[0]["description"])
    n.wait_idle()
    assert [m for m, _ in sent] == ["sendMessage"]
    assert "A+person+stands+near+the+door." in sent[0][1] and "AI+description" in sent[0][1]
    w.stop()
