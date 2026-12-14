"""Whole-codebase security check (checker 2 of 3): attacks that were tried and are handled. Every test PASSES."""
from __future__ import annotations

import ast
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml
from conftest import person
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate
from starlette.routing import Mount

from vpatrol.api.app import create_app
from vpatrol.auth.service import AuthService
from vpatrol.lab.api import LabContext
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"


@pytest.fixture
def env(site, fake, tmp_path):
    store = Store(tmp_path / "a.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    fake.dets["cam3"] = [person(0.3, 0.2, 0.5, 0.9)]
    eng.run_round(site.tours[0])
    auth = AuthService(store)
    app = create_app(site, fake, store, eng, snaps, auth=auth)
    return app, store, auth, snaps, site, fake, eng


def _admin(env):
    app, store, auth, *_ = env
    c = TestClient(app)
    code = auth._setup_code
    r = c.post("/api/auth/setup", json={"username": "david", "password": PW, "code": code})
    assert r.status_code == 200
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    return c, code


def _operator(env, admin):
    assert admin.post("/api/users", json={"username": "olivia", "password": PW + "1", "role": "operator"}
                      ).status_code == 200
    c = TestClient(env[0])
    r = c.post("/api/auth/login", json={"username": "olivia", "password": PW + "1"})
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    return c


def _all_paths(app):
    out = []
    for r in app.routes:
        if isinstance(r, Mount):
            out.append(("GET", r.path + "/x.jpg"))
        elif isinstance(r, APIRoute) or hasattr(r, "methods"):
            path = re.sub(r"\{[^}]+\}", "1", r.path)
            for m in sorted(r.methods or []):
                out.append((m, path))
    return out


# ---- auth surface ---------------------------------------------------------------------------------------------
def test_every_route_incl_docs_openapi_and_mounts_refuses_no_session_expired_and_disabled(env):
    app, store, auth, *_ = env
    admin, _ = _admin(env)
    op = _operator(env, admin)
    paths = _all_paths(app)
    assert ("GET", "/openapi.json") in paths and ("GET", "/docs") in paths and ("GET", "/snapshots/x.jpg") in paths
    public = {"/", "/api/auth/state", "/api/auth/login", "/api/auth/setup"}
    anon = TestClient(app)
    # expired session: same cookie, expiry moved into the past
    expired = TestClient(app)
    expired.cookies.set("vp_session", op.cookies.get("vp_session"))
    expired.headers.update(op.headers)
    store._db.execute("UPDATE sessions SET expires_at=1")
    store._db.commit()
    for m, p in paths:
        if p in public:
            continue
        assert anon.request(m, p).status_code == 401, (m, p)
        assert expired.request(m, p).status_code == 401, (m, p)
    # disabled user: a fresh session, then the admin disables the account
    op2 = TestClient(app)
    r = op2.post("/api/auth/login", json={"username": "olivia", "password": PW + "1"})
    op2.headers["X-VP-CSRF"] = r.json()["csrf"]
    assert op2.get("/api/status").status_code == 200
    admin = TestClient(app)          # the earlier admin session was expired above
    r = admin.post("/api/auth/login", json={"username": "david", "password": PW})
    admin.headers["X-VP-CSRF"] = r.json()["csrf"]
    assert admin.post("/api/users/olivia/disable").status_code == 200
    store._db.execute("UPDATE sessions SET expires_at=9e12")   # even if the session row came back
    store._db.commit()
    for m, p in paths:
        if p not in public:
            assert op2.request(m, p).status_code == 401, (m, p)


@pytest.mark.parametrize("path", ["//api/users", "/api/%75sers", "/API/users", "/api/users/", "/api/users;x",
                                  "/./api/users", "/api/./users", "/api/users%2f", "/api//users",
                                  "/api/auth/state/../../users", "/api/auth/state%2f..%2f..%2fusers",
                                  "/api/users.", "/api/users%00"])
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "POST"])
def test_path_tricks_never_reach_admin_routes_as_operator_or_anonymous(env, path, method):
    admin, _ = _admin(env)
    op = _operator(env, admin)
    for c in (op, TestClient(env[0])):
        r = c.request(method, path, json={"username": "mallory99", "password": PW, "role": "admin"},
                      follow_redirects=False)
        assert r.status_code in (301, 302, 307, 308, 401, 403, 404, 405), (method, path, r.status_code)
    assert env[1].get_user("mallory99") is None


def test_snapshot_and_reference_traversal_never_serve_the_database(env):
    admin, _ = _admin(env)
    for p in ["/snapshots/../a.db", "/snapshots/%2e%2e/a.db", "/snapshots/..%2fa.db", "/snapshots/%2e%2e%2fa.db",
              "/snapshots/....//a.db", "/snapshots//etc/passwd", "/api/references/..%2f..%2fa.db.png",
              "/api/references/%2e%2e%2fa.png"]:
        r = admin.get(p)
        assert r.status_code in (400, 404), (p, r.status_code)
        assert b"SQLite" not in r.content and b"root:" not in r.content


def test_csrf_missing_wrong_or_cross_session_is_refused(env):
    app, store, auth, *_ = env
    admin, _ = _admin(env)
    other = TestClient(app)
    other_csrf = other.post("/api/auth/login", json={"username": "david", "password": PW}).json()["csrf"]
    for hdr in ({}, {"X-VP-CSRF": ""}, {"X-VP-CSRF": "x"}, {"X-VP-CSRF": other_csrf},
                {"X-VP-CSRF": admin.headers["X-VP-CSRF"] + " "}):
        c = TestClient(app)
        c.cookies.set("vp_session", admin.cookies.get("vp_session"))
        r = c.post("/api/users", json={"username": "evilbob", "password": PW, "role": "admin"}, headers=hdr)
        assert r.status_code == 403
    assert store.get_user("evilbob") is None


def test_login_and_setup_refuse_simple_cross_site_bodies(env):
    """Login CSRF: a cross-site form can only send text/plain or form encodings without a CORS preflight."""
    app, _, auth, *_ = env
    c = TestClient(app)
    body = '{"username": "david", "password": "x", "code": "y"}'
    for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"):
        for p in ("/api/auth/login", "/api/auth/setup"):
            r = c.post(p, content=body, headers={"Content-Type": ct})
            assert r.status_code == 422, (p, ct, r.status_code)
            assert "vp_session" not in r.headers.get("set-cookie", "")


def test_cookie_flags_session_rotation_and_logout_invalidation(env, monkeypatch):
    app, store, auth, *_ = env
    admin, _ = _admin(env)
    c = TestClient(app)
    c.cookies.set("vp_session", "attacker-chosen-fixation-value")
    r = c.post("/api/auth/login", json={"username": "david", "password": PW})
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=strict" in sc and "path=/" in sc
    tok = r.cookies.get("vp_session")
    assert tok != "attacker-chosen-fixation-value" and len(tok) >= 40
    assert store.get_session(tok) is None                # only the hash is stored
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    assert c.post("/api/auth/logout").status_code == 200
    replay = TestClient(app)
    replay.cookies.set("vp_session", tok)
    assert replay.get("/api/status").status_code == 401
    secure = AuthService(store, secure_cookie=True)
    _, _, _, snaps, site, fake, eng = env
    app2 = create_app(site, fake, store, eng, snaps, auth=secure)
    r2 = TestClient(app2).post("/api/auth/login", json={"username": "david", "password": PW})
    assert "secure" in r2.headers["set-cookie"].lower()


def test_setup_code_cannot_be_reused_after_first_admin(env):
    app, store, auth, *_ = env
    _, code = _admin(env)
    r = TestClient(app).post("/api/auth/setup", json={"username": "mallory", "password": PW, "code": code})
    assert r.status_code in (409, 429) and store.get_user("mallory") is None
    assert TestClient(app).get("/api/auth/state").json()["setup_needed"] is False


@pytest.mark.parametrize("variant", ["DAVID", " david", "david ", "DaViD"])
def test_username_case_and_space_variants_share_the_throttle(env, variant):
    app, store, auth, *_ = env
    _admin(env)
    c = TestClient(app)
    for _ in range(5):
        assert c.post("/api/auth/login", json={"username": "david", "password": "wrong-pass-1"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": variant, "password": PW})
    assert r.status_code == 429      # the variant is the same throttle key, not a fresh budget


@pytest.mark.parametrize("variant", ["ｄａｖｉｄ", "da​vid", "david\x00", "davıd"])
def test_unicode_lookalike_usernames_never_log_in_and_cannot_be_created(env, variant):
    app, store, auth, *_ = env
    admin, _ = _admin(env)
    assert TestClient(app).post("/api/auth/login", json={"username": variant, "password": PW}).status_code == 401
    assert admin.post("/api/users", json={"username": variant, "password": PW + "2", "role": "operator"}
                      ).status_code == 422


@pytest.mark.parametrize("name", ["admin", "ADMIN", "system", "lab", "root", "setup", "patrol", "operator"])
def test_reserved_usernames_refused(env, name):
    admin, _ = _admin(env)
    assert admin.post("/api/users", json={"username": name, "password": PW + "2", "role": "operator"}
                      ).status_code == 422


# ---- secrets in API / audit / errors ----------------------------------------------------------------------------
def test_no_api_answer_or_audit_entry_contains_hashes_tokens_codes_or_passwords(env):
    app, store, auth, *_ = env
    admin, code = _admin(env)
    _operator(env, admin)
    TestClient(app).post("/api/auth/login", json={"username": "olivia", "password": "typo-" + PW})
    TestClient(app).post("/api/auth/login", json={"username": PW, "password": PW})   # password typed as name
    admin.post("/api/users/olivia/password", json={"password": "another " + PW})
    tok = admin.cookies.get("vp_session")
    blob = "".join(admin.get(p).text for p in ("/api/users", "/api/audit?limit=1000", "/api/auth/me",
                                               "/api/status", "/api/alerts", "/api/rounds"))
    for secret in (PW, "another " + PW, code, tok, "scrypt$"):
        assert secret not in blob, secret[:8]


def test_unhandled_error_has_no_traceback_or_paths(env, monkeypatch):
    app, store, auth, *_ = env
    admin, _ = _admin(env)
    monkeypatch.setattr(store, "alerts", lambda *a, **k: 1 / 0)
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set("vp_session", admin.cookies.get("vp_session"))
    r = c.get("/api/alerts")
    assert r.status_code == 500 and "Traceback" not in r.text and "ZeroDivision" not in r.text and ".py" not in r.text


# ---- injection --------------------------------------------------------------------------------------------------
def test_sql_fstrings_only_use_constant_identifiers_and_yaml_is_safe_load():
    bad = []
    for f in (ROOT / "vpatrol").rglob("*.py"):
        src = f.read_text()
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("execute", "executemany", "executescript") \
                    and n.args and isinstance(n.args[0], ast.JoinedStr):
                names = {ast.unparse(v.value) for v in n.args[0].values if isinstance(v, ast.FormattedValue)}
                if not names <= {"table", "col"}:
                    bad.append((f.name, names))
        assert "yaml.load(" not in src and "pickle" not in src and "eval(" not in src.replace("literal_eval(", "")
        assert "shell=True" not in src and "os.system" not in src
    assert bad == []
    db = (ROOT / "vpatrol" / "store" / "db.py").read_text()   # the loop variables are fixed tuples of names
    assert 'for table, col in (("rounds", "site_time"), ("alerts", "description"))' in db
    assert 'for table in ("checkpoints", "alerts", "rounds", "audit")' in db


def test_ack_note_and_by_are_stored_verbatim_and_rendered_escaped(env):
    """Stored-XSS attempt through an acknowledgement: by is replaced by the signed-in name; note goes through esc()."""
    app, store, auth, *_ = env
    admin, _ = _admin(env)
    aid = admin.get("/api/alerts?status=open").json()[0]["id"]
    xss = '<img src=x onerror=alert(1)>"\'</div>'
    assert admin.post(f"/api/alerts/{aid}/ack", json={"by": xss, "note": xss}).status_code == 200
    a = [x for x in admin.get("/api/alerts").json() if x["id"] == aid][0]
    assert a["acked_by"] == "david" and a["note"] == xss
    html = (ROOT / "vpatrol" / "api" / "static" / "index.html").read_text()
    assert "esc(x.note)" in html and "esc(x.acked_by)" in html and "esc(x.description)" in html
    assert "esc(x.detail)" in html and "esc(x.username)" in html


def test_pdf_builder_refuses_http_urls_in_markup():
    """SSRF via reportlab <img src="http://..."> is blocked by reportlab's default trustedHosts (None)."""
    hits: list[str] = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    import io
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/x.png"
        with pytest.raises(Exception):  # noqa: B017
            SimpleDocTemplate(io.BytesIO()).build([Paragraph(f'<img src="{url}"/>', getSampleStyleSheet()["Normal"])])
        time.sleep(0.2)
    finally:
        srv.shutdown()
    assert hits == []


# ---- lab mode -------------------------------------------------------------------------------------------------
def test_lab_token_check_is_constant_time_and_lab_cannot_have_logins(site, fake, tmp_path):
    src = (ROOT / "vpatrol" / "lab" / "api.py").read_text()
    assert "hmac.compare_digest(supplied.encode(), self._token.encode())" in src
    ctx = LabContext("t" * 16, None)
    assert not ctx.token_ok(None) and not ctx.token_ok("") and not ctx.token_ok("t" * 15)
    assert not ctx.token_ok("T" * 16) and not ctx.token_ok("t" * 16 + " ") and ctx.token_ok("t" * 16)
    store = Store(tmp_path / "l.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "s", time_scale=0.01)
    with pytest.raises(ValueError):
        create_app(site, fake, store, eng, tmp_path / "s", lab=ctx, auth=AuthService(store))


def test_lab_mode_short_token_refused(monkeypatch):
    from vpatrol.lab.api import LabConfigError, context_from_env
    for t in ("", "short", "x" * 15):
        monkeypatch.setenv("VP_LAB_TOKEN", t)
        with pytest.raises(LabConfigError):
            context_from_env(None)


# ---- secrets in git and compose exposure ----------------------------------------------------------------------
def _git(*a):
    return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def test_no_secret_files_in_head_and_history_has_only_the_known_frigate_jwt_secrets():
    pat = re.compile(r"(^|/)(\.env$|\.jwt_secret$|.*\.(pem|key|p12|db|sqlite)$|id_rsa|credentials)", re.I)
    head = [f for f in _git("ls-files").splitlines() if pat.search(f)]
    assert head == []
    hist = sorted({f for f in _git("log", "--all", "--format=", "--name-only", "--diff-filter=A").splitlines()
                   if f and pat.search(f)})
    assert hist == ["deploy/frigate/.jwt_secret", "frigate/.jwt_secret"]
    tg = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")      # Telegram bot token shape
    assert not tg.search(_git("log", "--all", "-p"))


def test_compose_publishes_only_console_and_frigate_auth_port():
    full = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    published = {n: s.get("ports", []) for n, s in full.items() if s.get("ports")}
    assert published == {"frigate": ["8971:8971"], "vpatrol": ["8080:8080"]}   # MQTT, MediaMTX, Ollama internal
    lab = yaml.safe_load((ROOT / "docker-compose.lab.yml").read_text())["services"]
    assert {n: s["ports"] for n, s in lab.items() if s.get("ports")} == {"vpatrol": ["8080:8080"]}
    for s in lab.values():
        assert "network_mode" not in s and not s.get("privileged") and "cap_add" not in s
    dockerfile = (ROOT / "Dockerfile").read_text()
    ignore = (ROOT / ".dockerignore").read_text().split()
    assert ".env" in ignore and "var" in ignore and "COPY . " not in dockerfile
