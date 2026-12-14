"""Checker: attack items tried against #5 logins and roles that held. All tests here must PASS."""
import logging
import threading

from fastapi.routing import APIRoute
from test_auth import PW, admin, client, env, operator  # noqa: F401  (env is a fixture)

from vpatrol.api.app import create_app
from vpatrol.auth import service as svc
from vpatrol.auth.routes import OPERATOR_POSTS, PUBLIC
from vpatrol.auth.service import AuthService
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

ALLOWED_OP_POSTS = {"/api/tours/{tour_id}/run", "/api/alerts/{aid}/ack", "/api/auth/logout", "/api/auth/password"}


def _concrete(path: str) -> str:
    return (path.replace("{tour_id}", "t1").replace("{aid}", "1").replace("{name}", "david")
            .replace("{cam}", "cam1"))


def test_every_route_needs_login_except_public(env):  # noqa: F811
    app = env[0]
    u = client(app)
    for r in app.routes:
        if not isinstance(r, APIRoute) or r.path in PUBLIC:
            continue
        for m in r.methods - {"HEAD"}:
            assert u.request(m, _concrete(r.path)).status_code == 401, (m, r.path)
    assert not any("/api/lab" in getattr(r, "path", "") for r in app.routes)


def test_operator_gets_403_on_every_admin_post(env):  # noqa: F811
    app = env[0]
    o = operator(env)
    for r in app.routes:
        if not isinstance(r, APIRoute) or "POST" not in r.methods or r.path in PUBLIC:
            continue
        code = o.post(_concrete(r.path), json={}).status_code
        if r.path in ALLOWED_OP_POSTS:
            assert code != 403, r.path
        else:
            assert code == 403, (r.path, code)
    assert o.get("/api/users").status_code == 403


def test_path_variants_and_methods_do_not_bypass(env):  # noqa: F811
    app = env[0]
    u, o = client(app), operator(env)
    for p in ["/API/status", "/api//status", "/%61pi/status", "//api/status", "/api/auth/login/", "/api/auth/me/",
              "/snapshots/../a.db", "/snapshots/%2e%2e/a.db", "/docs", "/redoc", "/openapi.json"]:
        assert u.get(p, follow_redirects=False).status_code == 401, p
    for p in ["/api/%75sers", "/api/users/", "/API/users"]:
        assert o.get(p, follow_redirects=False).status_code in (403, 404), p
    for m in ["HEAD", "OPTIONS", "PUT", "DELETE", "PATCH"]:
        assert o.request(m, "/api/users").status_code == 403, m
    assert o.post("/api/%75sers", json={"username": "evil1", "password": PW + "2", "role": "admin"}).status_code == 403
    assert all(not p.match("/api/users/x/disable") for p in OPERATOR_POSTS)


def test_csrf_variants(env):  # noqa: F811
    app = env[0]
    a = admin(env)
    other = client(app)
    other_csrf = other.post("/api/auth/login", json={"username": "david", "password": PW}).json()["csrf"]
    body = {"simulate": None}
    for h in [{"X-VP-CSRF": ""}, {"X-VP-CSRF": "x"}, {"X-VP-CSRF": other_csrf}]:
        assert a.post("/api/clock", json=body, headers=h).status_code == 403, h
    del a.headers["X-VP-CSRF"]
    assert a.post("/api/clock", json=body).status_code == 403
    # token + cookie after logout
    cookie = other.cookies.get("vp_session")
    assert other.post("/api/auth/logout", headers={"X-VP-CSRF": other_csrf}).status_code == 200
    replay = client(app)
    replay.cookies.set("vp_session", cookie)
    assert replay.post("/api/clock", json=body, headers={"X-VP-CSRF": other_csrf}).status_code == 401


def test_throttle_ignores_xff_and_normalises_username(env):  # noqa: F811
    app = env[0]
    admin(env)
    c = client(app)
    for i, name in enumerate(["david", "DAVID", " david ", "David ", "daviD"]):
        c.post("/api/auth/login", json={"username": name, "password": "wrong-password"},
               headers={"X-Forwarded-For": f"10.0.0.{i}"})
    r = c.post("/api/auth/login", json={"username": "david", "password": PW}, headers={"X-Forwarded-For": "10.9.9.9"})
    assert r.status_code == 429


def test_disabled_unknown_wrong_look_the_same_and_all_verify(env, monkeypatch):  # noqa: F811
    app = env[0]
    a = admin(env)
    a.post("/api/users", json={"username": "olga", "password": PW + "1", "role": "operator"})
    a.post("/api/users/olga/disable")
    calls = []
    real = svc.verify_password
    monkeypatch.setattr(svc, "verify_password", lambda p, h: calls.append(1) or real(p, h))
    out = []
    for name, pw in [("olga", PW + "1"), ("nobody", PW), ("david", "wrong-password")]:
        r = client(app).post("/api/auth/login", json={"username": name, "password": pw})
        out.append((r.status_code, r.json()))
    assert len(set(map(str, out))) == 1 and out[0][0] == 401
    assert len(calls) == 3


def test_concurrent_setup_creates_one_admin(env):  # noqa: F811
    app, store, auth = env
    code = auth._setup_code
    res = []

    def go(i):
        r = client(app).post("/api/auth/setup", json={"username": f"adm{i}", "password": PW, "code": code})
        res.append(r.status_code)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert res.count(200) == 1 and store.user_count() == 1
    again = client(app).post("/api/auth/setup", json={"username": "x99", "password": PW, "code": code})
    assert again.status_code == 409


def test_setup_code_exposure_and_regeneration(site, fake, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    auth = AuthService(store)
    code = auth._setup_code
    app = create_app(site, fake, store, eng, tmp_path / "sn", auth=auth)
    c = client(app)
    texts = [c.get("/").text, c.get("/api/auth/state").text]
    r = c.post("/api/auth/setup", json={"username": "david", "password": PW, "code": code})
    texts.append(r.text)
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    texts += [c.get("/api/auth/me").text, c.get("/api/audit").text, c.get("/openapi.json").text]
    assert all(code not in t for t in texts)
    assert sum(code in rec.getMessage() for rec in caplog.records) == 1
    assert AuthService(store)._setup_code is None     # restart with users: no new code
    assert PW not in caplog.text and PW not in c.get("/api/audit?limit=1000").text


def test_by_is_never_trusted(env):  # noqa: F811
    app, store, auth = env
    o = operator(env)
    a = client(app)
    a.headers["X-VP-CSRF"] = a.post("/api/auth/login", json={"username": "david", "password": PW}).json()["csrf"]
    aid = o.get("/api/alerts?status=open").json()[0]["id"]
    assert o.post(f"/api/alerts/{aid}/ack", json={"by": "system", "note": "n"}).status_code == 200
    assert a.post("/api/clock", json={"simulate": "21:00", "by": "system"}).status_code == 200
    a.post("/api/references/x/capture", json={"by": "system"})
    tid = o.get("/api/status").json()["tours"][0]["id"]
    assert o.post(f"/api/tours/{tid}/run").status_code == 200
    ev = {e["action"]: e["actor"] for e in store.audit_events()}
    assert ev["alert_acknowledged"] == "olivia" and ev["clock_simulated"] == "david"
    assert ev["manual_round_requested"] == "olivia"
    assert o.get("/api/alerts?status=acknowledged").json()[0]["acked_by"] == "olivia"


def test_session_rules(env):  # noqa: F811
    app, store, auth = env
    a = admin(env)
    a.post("/api/users", json={"username": "olga", "password": PW + "1", "role": "operator"})
    c1, c2 = client(app), client(app)
    c1.cookies.set("vp_session", "attacker-fixed-token")
    r = c1.post("/api/auth/login", json={"username": "olga", "password": PW + "1"})
    assert "attacker-fixed-token" not in r.headers["set-cookie"]
    assert auth.session_for("attacker-fixed-token") is None
    c1 = client(app)
    c1.post("/api/auth/login", json={"username": "olga", "password": PW + "1"})
    c2.post("/api/auth/login", json={"username": "olga", "password": PW + "1"})
    assert c1.get("/api/auth/me").status_code == 200 and c2.get("/api/auth/me").status_code == 200
    long = client(app)
    long.cookies.set("vp_session", "A" * 5000)
    assert long.get("/api/status").status_code == 401
    a.post("/api/users/olga/disable")
    assert c1.get("/api/auth/me").status_code == 401
    a.post("/api/users/olga/enable")
    assert c2.get("/api/auth/me").status_code == 401       # sessions were deleted, not just hidden
    r = client(app).post("/api/auth/logout")
    assert r.status_code == 401


def test_user_rules(env):  # noqa: F811
    a = admin(env)
    j = "/api/users"
    assert a.post(j, json={"username": "David", "password": PW + "1", "role": "operator"}).status_code == 409
    assert a.post(j, json={"username": "olivia", "password": "OLIVIA", "role": "operator"}).status_code == 422
    assert a.post(j, json={"username": "olivia1234", "password": "OLIVIA1234", "role": "operator"}
                  ).status_code == 422
    assert a.post(j, json={"username": "x" * 5, "password": "p" * 129, "role": "operator"}).status_code == 422
    assert a.post(j, json={"username": "<img>", "password": PW, "role": "operator"}).status_code == 422
    assert a.post(j, json={"username": "abc\n", "password": PW, "role": "operator"}).status_code in (200, 422)
    assert a.post("/api/users", json={"username": "op1", "password": PW, "role": "root"}).status_code == 422
    assert a.post("/api/users/david/disable").status_code == 409
    assert a.post("/api/users/nobody/password", json={"password": PW}).status_code == 404
    c = client(env[0])
    assert c.post("/api/auth/login", json={"username": "david", "password": "p" * 257}).status_code == 422


def test_audit_chain_verifies_after_auth_events(env):  # noqa: F811
    app, store, auth = env
    a = admin(env)
    a.post("/api/users", json={"username": "olga", "password": PW + "1", "role": "operator"})
    client(app).post("/api/auth/login", json={"username": "olga", "password": "wrong-password"})
    a.post("/api/users/olga/disable")
    a.post("/api/users/olga/enable")
    a.post("/api/users/olga/password", json={"password": PW + "2"})
    a.post("/api/auth/password", json={"current": PW, "new": PW + "3"})
    a.post("/api/auth/logout")
    acts = {e["action"] for e in store.audit_events()}
    assert {"user_created", "user_disabled", "user_enabled", "password_reset", "password_changed", "login",
            "login_failed", "logout"} <= acts
    assert store.verify_audit()["ok"]


def test_headers_no_cors_no_cache(env):  # noqa: F811
    app = env[0]
    o = operator(env)
    u = client(app)
    assert u.get("/api/status").headers["cache-control"] == "no-store"
    for p in ["/api/status", "/api/cameras/cam1/live.jpg", "/api/audit"]:
        r = o.get(p, headers={"Origin": "https://evil.example"})
        assert r.headers.get("cache-control") == "no-store" and "access-control-allow-origin" not in r.headers
    assert "Access-Control-Allow-Origin" not in str(o.options("/api/status", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}).headers)
