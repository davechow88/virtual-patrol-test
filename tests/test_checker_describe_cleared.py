"""CHECKER cleared items for feature #4 (AI descriptions by a local model). All pass today."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml
from conftest import person
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.auth.service import AuthService
from vpatrol.describe.base import NullDescriber
from vpatrol.describe.ollama import DescriberConfigError, OllamaDescriber, check_url, clean
from vpatrol.describe.worker import DescribeWorker
from vpatrol.main import make_describer
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]


class Srv:
    """Fake HTTP server recording every request; handler(h) customises the reply."""

    def __init__(self, reply=None):
        self.hits, outer = [], self
        self.reply = reply or (lambda h: (200, {"Content-Type": "application/json"},
                                          json.dumps({"response": "ok"}).encode()))

        class H(BaseHTTPRequestHandler):
            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.hits.append((self.command, self.path, self.headers.get("Host"), self.rfile.read(n)))
                code, hdrs, body = outer.reply(self)
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_POST = do_GET = do_CONNECT = _any

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def snap(tmp_path):
    p = tmp_path / "s.jpg"
    p.write_bytes(b"\xff\xd8secretpixels")
    return p


def wait_for(cond, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


# ---- 1. URL guard --------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "http://ollama:11434@evil.com", "http://evil.com\\@ollama", "http://ollama\\@evil.com", "http://[::1]:11434",
    "http://[::ffff:127.0.0.1]", "http://ollamа:11434", "http://xn--ollam-u4e:11434x", "http://ollama.:11434",
    "http://localhost.:11434", "http://localhost.evil.com", "http://127.0.0.1.nip.io", "http://%6Fllama",
    "http://ollama%2eevil.com", "http://ollama :11434", "http://2130706433", "http://0x7f000001", "http://0177.1",
    "http://127.1", "http://ollama:11434/../x", "http://ollama:-1", "http://ollama:+11434", "http:ollama",
    "http:///ollama", "//ollama:11434", "HTTPS://ollama", "http://ollama:11434 ", "http://evil.com#@ollama",
    "http://ollama\x00.evil.com", "http://ollama:１１４３４", "http://ｏllama", "http://a.b",
    "http://" + "a" * 64])
def test_url_guard_rejects_bypasses(url):
    with pytest.raises(DescriberConfigError):
        check_url(url)


@pytest.mark.parametrize("url,want", [
    ("HTTP://OLLAMA:11434", "http://ollama:11434"), ("http://ollama\n:11434", "http://ollama:11434"),
    ("http://oll\tama", "http://ollama:11434"), ("http://ollama:0", "http://ollama:11434"),
    ("http://ollama/", "http://ollama:11434")])
def test_url_guard_normalises_to_validated_host(url, want):
    assert check_url(url) == want          # what is used for the request is rebuilt from the checked host only


def test_redirect_to_other_host_not_followed(tmp_path):
    other = Srv()
    first = Srv(lambda h: (302, {"Location": other.url + "/api/generate"}, b""))
    try:
        with pytest.raises(Exception):  # noqa: B017
            OllamaDescriber(first.url).describe(snap(tmp_path), "c")
        assert len(first.hits) == 1 and other.hits == []
    finally:
        first.close()
        other.close()


def test_proxy_env_ignored(tmp_path, monkeypatch):
    proxy, real = Srv(), Srv()
    try:
        for k in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "HTTPS_PROXY"):
            monkeypatch.setenv(k, proxy.url)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        assert OllamaDescriber(real.url).describe(snap(tmp_path), "c") == "ok"
        assert proxy.hits == [] and len(real.hits) == 1
    finally:
        proxy.close()
        real.close()


def test_request_contains_only_prompt_image_and_model(tmp_path):
    s = Srv()
    try:
        OllamaDescriber(s.url).describe(snap(tmp_path), "cam1: 1 person in zone lobby")
        (method, path, _, raw), = s.hits
        body = json.loads(raw)
        assert method == "POST" and path == "/api/generate"
        assert set(body) == {"model", "prompt", "stream", "images", "options"}
    finally:
        s.close()


# ---- 2. Output handling --------------------------------------------------------------------------------
def test_clean_controls_newlines_length():
    out = clean("<script>alert(1)</script>\x00\x1b[31m\n[x](http://e.vil) " + "é" * 1000)
    assert "\x00" not in out and "\x1b" not in out and "\n" not in out and " " not in out
    assert len(out) <= 400


def test_console_escapes_description_and_status_uses_textcontent():
    html = (ROOT / "vpatrol/api/static/index.html").read_text()
    assert "${esc(x.description)}" in html
    assert '$("describer-status").textContent' in html


def test_description_never_goes_to_notifier(site, fake, tmp_path):
    got = []

    class N:
        def submit(self, n):
            got.append(n)

    class D:
        def describe(self, s, c):
            return "should never reach the phone"
    eng = PatrolEngine(site, fake, Store(tmp_path / "n.db"), tmp_path / "sn", time_scale=0.01, describer=D(),
                       notifier=N())
    eng.describe_worker.start()
    try:
        fake.dets["cam3"] = [person(0.3, 0.2, 0.5, 0.9)]
        eng.run_round(site.tours[0])
        assert got and all(n.description is None for n in got)
    finally:
        eng.stop()


def test_daily_report_has_no_description_column():
    assert "description" not in (ROOT / "vpatrol/reports/daily.py").read_text()


# ---- 3. Worker robustness ------------------------------------------------------------------------------
@pytest.mark.parametrize("exc", [MemoryError, FileNotFoundError, PermissionError, RecursionError, UnicodeError])
def test_worker_survives_exceptions(tmp_path, exc):
    s = Store(tmp_path / "w.db")
    a1, a2 = s.raise_alert("c", "x", "d", "s", 1), s.raise_alert("c2", "x", "d", "s", 1)

    class D:
        n = 0

        def describe(self, sn, c):
            D.n += 1
            if D.n == 1:
                raise exc("boom")
            return "fine"
    w = DescribeWorker(D(), s)
    w.start()
    w.submit(a1, tmp_path / "s", "c")
    w.submit(a2, tmp_path / "s", "c")
    try:
        assert wait_for(lambda: w.described == 1 and w.failed == 1)
        assert w.last_error == exc.__name__
    finally:
        w.stop()


def test_missing_snapshot_counts_as_failure(tmp_path):
    s = Store(tmp_path / "w.db")
    aid = s.raise_alert("c", "x", "d", "s", 1)
    w = DescribeWorker(OllamaDescriber("http://127.0.0.1:9"), s)
    w.start()
    w.submit(aid, tmp_path / "gone.jpg", "c")
    try:
        assert wait_for(lambda: w.failed == 1) and w.last_error == "FileNotFoundError"
    finally:
        w.stop()


def test_lone_surrogate_output_fails_safely(tmp_path):
    s_ = Srv(lambda h: (200, {}, b'{"response": "a \\ud800 b"}'))
    s = Store(tmp_path / "w.db")
    aid = s.raise_alert("c", "x", "d", "s", 1)
    w = DescribeWorker(OllamaDescriber(s_.url), s)
    w.start()
    w.submit(aid, snap(tmp_path), "c")
    try:
        # builder change after finding 3: lone surrogates are now stripped by clean(), so it is stored cleaned
        assert wait_for(lambda: s.alerts()[0]["description"] == "a b")
        assert w.failed == 0 and s.verify_audit()["ok"]
    finally:
        w.stop()
        s_.close()


def test_description_after_ack_or_resolve_still_attaches_and_verifies(tmp_path):
    s = Store(tmp_path / "w.db")
    a = s.raise_alert("c", "x", "d", "s", 1)
    b = s.raise_alert("c2", "x", "d", "s", 1)
    s.ack_alert(a, "op", "seen")
    s.resolve_alerts("c2", "x", 2)
    assert s.set_alert_description(a, "late") and s.set_alert_description(b, "late2")
    assert s.verify_audit()["ok"]


def test_stop_and_submit_after_stop_harmless(tmp_path):
    s = Store(tmp_path / "w.db")
    w = DescribeWorker(NullDescriber(), s)
    w.start()
    w.stop()
    assert w.submit(1, tmp_path / "x", "c") in (True, False)


# ---- 4. Audit / replay ---------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["😀 emoji ‮ bidi", "x" * 400, '"quotes" \\ back {json}', "ünïcödé nbsp"])
def test_odd_text_roundtrips_through_audit_replay(tmp_path, text):
    s = Store(tmp_path / "a.db")
    aid = s.raise_alert("c", "x", "d", "s", 1)
    assert s.set_alert_description(aid, clean(text))
    assert s.verify_audit()["ok"]


def test_described_event_for_unknown_alert_is_ignored(tmp_path):
    s = Store(tmp_path / "a.db")
    s.audit("describer", "alert_described", {"alert": 77, "description": "ghost"})
    assert s.verify_audit()["ok"]


def test_concurrent_describe_and_ack_keep_chain(tmp_path):
    s = Store(tmp_path / "a.db")
    ids = [s.raise_alert(f"c{i}", "x", "d", "s", 1) for i in range(60)]
    ts = [threading.Thread(target=lambda: [s.set_alert_description(i, f"d{i}") for i in ids]),
          threading.Thread(target=lambda: [s.ack_alert(i, "op", "n") for i in ids]),
          threading.Thread(target=lambda: [s.set_alert_description(i, "other") for i in reversed(ids)])]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert s.verify_audit()["ok"]
    assert len([e for e in s.audit_events({"alert_described"})]) == 60


# ---- 5. Engine integration -----------------------------------------------------------------------------
def test_none_and_null_describer_no_worker_no_thread(site, fake, tmp_path):
    for d in (None, NullDescriber()):
        eng = PatrolEngine(site, fake, Store(tmp_path / f"{id(d)}.db"), tmp_path / "sn", time_scale=0.01, describer=d)
        assert eng.describe_worker is None


def test_submit_before_start_only_queues(site, fake, tmp_path):
    calls = []

    class D:
        def describe(self, s, c):
            calls.append(1)
            return "x"
    store = Store(tmp_path / "e.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01, describer=D())
    fake.dets["cam3"] = [person(0.3, 0.2, 0.5, 0.9)]
    eng.run_round(site.tours[0])
    time.sleep(0.3)
    assert calls == [] and eng.describe_worker.status()["queued"] >= 1 and store.verify_audit()["ok"]


def test_no_snapshot_no_submit(site, fake, tmp_path):
    class D:
        def describe(self, s, c):
            return "x"
    store = Store(tmp_path / "e.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01, describer=D())
    for c in fake.online:
        fake.online[c] = False                                  # offline cameras: alerts without a picture
    eng.run_round(site.tours[0])
    assert store.alerts() and all(a["snapshot"] is None for a in store.alerts())
    assert eng.describe_worker.status()["queued"] == 0


# ---- 6. API --------------------------------------------------------------------------------------------
def test_describer_status_needs_login_and_has_no_url(site, fake, tmp_path):
    store = Store(tmp_path / "e.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01,
                       describer=OllamaDescriber("http://127.0.0.1:9"))
    app = create_app(site, fake, store, eng, tmp_path / "sn", auth=AuthService(store))
    assert TestClient(app).get("/api/describer").status_code == 401
    st = eng.describe_worker.status()
    assert "127.0.0.1" not in json.dumps(st)


# ---- 7/8. Config, compose, privacy ---------------------------------------------------------------------
def test_compose_ollama_internal_and_opt_in():
    dc = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    o = dc["services"]["ollama"]
    assert o["profiles"] == ["ai"] and "ports" not in o and "network_mode" not in o
    assert dc["services"]["vpatrol"]["environment"]["VP_DESCRIBER"] == "${VP_DESCRIBER:-}"
    lab = (ROOT / "docker-compose.lab.yml").read_text()
    assert "VP_DESCRIBER" not in lab and "OLLAMA" not in lab


def test_env_example_values_empty():
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            assert re.fullmatch(r"[A-Z0-9_]+=", line), line


def test_lab_mode_never_describes(monkeypatch):
    monkeypatch.setenv("VP_DESCRIBER", "ollama")
    monkeypatch.setenv("VP_OLLAMA_URL", "http://127.0.0.1:1")
    assert make_describer(True) is None
    monkeypatch.setenv("VP_DESCRIBER", " OLLAMA ")
    assert isinstance(make_describer(False), OllamaDescriber)   # constructing makes no request


@pytest.mark.parametrize("m", ["a b", "x;rm", "../../etc", "-rf", "a\nb", "a$(id)"])
def test_model_name_guard(m):
    with pytest.raises(DescriberConfigError):
        OllamaDescriber("http://ollama", m)
