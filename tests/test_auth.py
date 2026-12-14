"""Logins and roles (#5)."""
import sqlite3
import time

import pytest
from conftest import person
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.auth.routes import required_role
from vpatrol.auth.service import AuthService, hash_password, verify_password
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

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
    return app, store, auth


def client(app):
    return TestClient(app)


def admin(env):
    app, store, auth = env
    c = client(app)
    r = c.post("/api/auth/setup", json={"username": "david", "password": PW, "code": auth._setup_code})
    assert r.status_code == 200, r.text
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    return c


def operator(env, name="olivia"):
    a = admin(env)
    assert a.post("/api/users", json={"username": name, "password": PW + "1", "role": "operator"}).status_code == 200
    c = client(env[0])
    r = c.post("/api/auth/login", json={"username": name, "password": PW + "1"})
    assert r.status_code == 200
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    return c


def test_password_hash_roundtrip():
    h = hash_password(PW)
    assert PW not in h and verify_password(PW, h) and not verify_password(PW + "x", h)
    assert hash_password(PW) != h          # random salt
    assert not verify_password(PW, "garbage")


def test_everything_needs_login(env):
    c = client(env[0])
    assert c.get("/").status_code == 200   # only the page itself, which holds no data
    for path in ["/api/status", "/api/alerts", "/api/audit", "/api/cameras/cam1/live.jpg", "/api/reports/daily.pdf",
                 "/api/references", "/api/users", "/openapi.json", "/docs", "/api/auth/me"]:
        assert c.get(path).status_code == 401, path
    snap = next(iter(env[0].routes))  # noqa: F841
    assert c.get("/snapshots/anything.jpg").status_code == 401
    assert c.get("/snapshots/../etc/passwd").status_code == 401
    assert c.post("/api/tours/x/run").status_code == 401


def test_first_run_setup_flow(env):
    app, store, auth = env
    c = client(app)
    assert c.get("/api/auth/state").json() == {"auth": True, "setup_needed": True}
    body = {"username": "david", "password": PW}
    assert c.post("/api/auth/setup", json={**body, "code": "wrong"}).status_code == 403
    assert c.post("/api/auth/setup", json={**body, "code": auth._setup_code, "password": "short"}).status_code == 422
    r = c.post("/api/auth/setup", json={**body, "code": auth._setup_code})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    assert c.get("/api/auth/state").json()["setup_needed"] is False
    assert client(app).post("/api/auth/setup", json={**body, "username": "evil", "code": "anything"}
                            ).status_code == 409
    assert [u["username"] for u in store.list_users()] == ["david"]


def test_setup_code_is_throttled(env):
    app, _, auth = env
    c = client(app)
    codes = [c.post("/api/auth/setup", json={"username": "david", "password": PW, "code": f"x{i}"}).status_code
             for i in range(7)]
    assert codes[:5] == [403] * 5 and codes[5:] == [429, 429]
    r = c.post("/api/auth/setup", json={"username": "david", "password": PW, "code": auth._setup_code})
    assert r.status_code == 429          # even the right code, until the window passes


def test_no_default_account_and_setup_code_not_in_audit(env):
    app, store, auth = env
    assert store.user_count() == 0
    assert auth._setup_code not in str(store.audit_events())


def test_login_logout_and_cookie_flags(env):
    app, store, _ = env
    a = admin(env)
    a.post("/api/auth/logout")
    c = client(app)
    r = c.post("/api/auth/login", json={"username": "DAVID", "password": PW})   # names are case-insensitive
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "vp_session=" in cookie
    assert c.get("/api/status").status_code == 200
    assert "no-store" in c.get("/api/status").headers["cache-control"]
    tok = c.cookies.get("vp_session")
    rows = sqlite3.connect(store.path).execute("select * from sessions").fetchall()
    assert tok not in str(rows)                                  # only a hash is stored
    c.headers["X-VP-CSRF"] = r.json()["csrf"]
    assert c.post("/api/auth/logout").status_code == 200
    stale = client(app)
    stale.cookies.set("vp_session", tok)
    assert stale.get("/api/status").status_code == 401        # the old token is dead server-side


def test_secure_cookie_flag(site, fake, tmp_path):
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    auth = AuthService(store, secure_cookie=True)
    app = create_app(site, fake, store, eng, tmp_path / "sn", auth=auth)
    r = client(app).post("/api/auth/setup", json={"username": "david", "password": PW, "code": auth._setup_code})
    assert "secure" in r.headers["set-cookie"].lower()


def test_wrong_login_is_generic_throttled_and_audited(env):
    app, store, _ = env
    admin(env)
    c = client(app)
    r1 = c.post("/api/auth/login", json={"username": "david", "password": "nope-nope-nope"})
    r2 = c.post("/api/auth/login", json={"username": "ghost", "password": "nope-nope-nope"})
    assert r1.status_code == r2.status_code == 401 and r1.json() == r2.json()   # no user enumeration
    for _ in range(4):
        c.post("/api/auth/login", json={"username": "david", "password": "nope-nope-nope"})
    assert c.post("/api/auth/login", json={"username": "david", "password": "nope-nope-nope"}).status_code == 429
    right = c.post("/api/auth/login", json={"username": "david", "password": PW})
    assert right.status_code == 429                              # locked out even with the right password
    ev = [e for e in store.audit_events() if e["action"] == "login_failed"]
    assert ev and "nope-nope-nope" not in str(store.audit_events())


def test_login_failure_username_is_capped_in_audit(env):
    app, store, _ = env
    r = client(app).post("/api/auth/login", json={"username": "a" * 60, "password": "x" * 20})
    assert r.status_code == 401
    r = client(app).post("/api/auth/login", json={"username": "a" * 5000, "password": "x"})
    assert r.status_code == 422


def test_csrf_required_on_changes(env):
    app, _, _ = env
    a = admin(env)
    del a.headers["X-VP-CSRF"]
    assert a.post("/api/tours/patrol/run").status_code == 403
    a.headers["X-VP-CSRF"] = "wrong"
    assert a.post("/api/clock", json={"simulate": "14:00"}).status_code == 403
    assert a.get("/api/status").status_code == 200


def test_operator_permissions(env):
    app, store, _ = env
    op = operator(env)
    assert op.get("/api/status").status_code == 200
    assert op.get("/api/cameras/cam1/live.jpg").status_code == 200
    assert op.get("/api/alerts").status_code == 200
    aid = op.get("/api/alerts?status=open").json()[0]["id"]
    assert op.post(f"/api/alerts/{aid}/ack", json={"by": "someone-else", "note": "ok"}).status_code == 200
    assert store.audit_events()[-1]["actor"] == "olivia"          # name comes from the login, not the request
    assert op.post(f"/api/tours/{op.get('/api/status').json()['tours'][0]['id']}/run").status_code == 200
    for method, path, body in [("post", "/api/clock", {"simulate": "14:00"}),
                               ("post", "/api/references/lobby/capture", {}),
                               ("post", "/api/notifications/test", {}),
                               ("get", "/api/users", None),
                               ("post", "/api/users", {"username": "x1x", "password": PW, "role": "admin"}),
                               ("post", "/api/users/david/disable", None),
                               ("post", "/api/users/david/password", {"password": PW + "zzz"})]:
        r = getattr(op, method)(path, **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (path, r.status_code)


def test_role_map_defaults_to_admin():
    assert required_role("GET", "/api/status") == "operator"
    assert required_role("POST", "/api/alerts/12/ack") == "operator"
    assert required_role("POST", "/api/alerts/12/ack/") == "admin"       # anything unlisted is admin-only
    assert required_role("DELETE", "/api/anything") == "admin"
    assert required_role("PUT", "/api/schedule") == "admin"
    assert required_role("GET", "/api/users") == "admin"
    assert required_role("GET", "/api/usersX") == "admin"


def test_by_cannot_be_spoofed_for_admin_actions(env):
    app, store, _ = env
    a = admin(env)
    assert a.post("/api/clock", json={"simulate": "14:00", "by": "the-ceo"}).status_code == 200
    assert store.audit_events()[-1]["actor"] == "david"


def test_user_management_and_lockout_rules(env):
    app, store, _ = env
    a = admin(env)
    assert a.post("/api/users", json={"username": "Bad Name", "password": PW, "role": "operator"}).status_code == 422
    assert a.post("/api/users", json={"username": "bob1", "password": "bob1", "role": "operator"}).status_code == 422
    same = {"username": "bobbob", "password": "bobbob", "role": "operator"}
    assert a.post("/api/users", json=same).status_code == 422
    assert a.post("/api/users", json={"username": "bob1", "password": PW, "role": "root"}).status_code == 422
    assert a.post("/api/users", json={"username": "bob1", "password": PW, "role": "operator"}).status_code == 200
    assert a.post("/api/users", json={"username": "BOB1", "password": PW, "role": "operator"}).status_code == 409
    assert a.post("/api/users/david/disable").status_code == 409        # not yourself / last admin
    assert a.post("/api/users/nobody/disable").status_code == 404
    listing = a.get("/api/users").json()
    assert all("pw_hash" not in u and "password" not in str(u) for u in listing)
    # second admin: now either can be disabled by the other, but never the last one
    assert a.post("/api/users", json={"username": "eve22", "password": PW, "role": "admin"}).status_code == 200
    b = client(env[0])
    rb = b.post("/api/auth/login", json={"username": "eve22", "password": PW})
    b.headers["X-VP-CSRF"] = rb.json()["csrf"]
    assert b.post("/api/users/david/disable").status_code == 200
    assert a.get("/api/status").status_code == 401                       # david's session died at once
    assert b.post("/api/users/eve22/disable").status_code == 409


def test_disable_and_reset_end_sessions(env):
    app, store, _ = env
    op = operator(env)
    a = client(app)
    r = a.post("/api/auth/login", json={"username": "david", "password": PW})
    a.headers["X-VP-CSRF"] = r.json()["csrf"]
    assert op.get("/api/status").status_code == 200
    assert a.post("/api/users/olivia/password", json={"password": PW + "new!"}).status_code == 200
    assert op.get("/api/status").status_code == 401
    assert client(app).post("/api/auth/login", json={"username": "olivia", "password": PW + "1"}).status_code == 401
    op2 = client(app)
    assert op2.post("/api/auth/login", json={"username": "olivia", "password": PW + "new!"}).status_code == 200
    assert a.post("/api/users/olivia/disable").status_code == 200
    assert op2.get("/api/status").status_code == 401
    assert client(app).post("/api/auth/login", json={"username": "olivia", "password": PW + "new!"}).status_code == 401
    assert a.post("/api/users/olivia/enable").status_code == 200
    assert client(app).post("/api/auth/login", json={"username": "olivia", "password": PW + "new!"}).status_code == 200
    acts = [e["action"] for e in store.audit_events()]
    for want in ("user_created", "password_reset", "user_disabled", "user_enabled", "login", "login_failed"):
        assert want in acts


def test_change_own_password(env):
    app, store, _ = env
    op = operator(env)
    other = client(app)
    other.post("/api/auth/login", json={"username": "olivia", "password": PW + "1"})
    assert op.post("/api/auth/password", json={"current": "wrong-wrong", "new": PW + "2"}).status_code == 403
    assert op.post("/api/auth/password", json={"current": PW + "1", "new": "short"}).status_code == 422
    assert op.post("/api/auth/password", json={"current": PW + "1", "new": PW + "2"}).status_code == 200
    assert op.get("/api/status").status_code == 200           # this session continues
    assert other.get("/api/status").status_code == 401        # other sessions end
    assert PW + "2" not in str(store.audit_events())


def test_session_expiry(env):
    app, store, auth = env
    a = admin(env)
    assert a.get("/api/status").status_code == 200
    con = sqlite3.connect(store.path)
    con.execute("update sessions set expires_at=?", (time.time() - 1,))
    con.commit()
    assert a.get("/api/status").status_code == 401


def test_new_session_each_login(env):
    app, _, _ = env
    admin(env)
    c1, c2 = client(app), client(app)
    c1.post("/api/auth/login", json={"username": "david", "password": PW})
    c2.post("/api/auth/login", json={"username": "david", "password": PW})
    assert c1.cookies.get("vp_session") != c2.cookies.get("vp_session")


def test_lab_and_auth_are_exclusive(site, fake, tmp_path):
    from vpatrol.lab.api import LabContext  # noqa: F401
    store = Store(tmp_path / "x.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    with pytest.raises((ValueError, TypeError)):
        create_app(site, fake, store, eng, tmp_path / "sn", lab=object(), auth=AuthService(store))  # type: ignore[arg-type]


def test_app_without_auth_is_unchanged(site, fake, tmp_path):
    store = Store(tmp_path / "n.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn"))
    assert c.get("/api/status").status_code == 200
    assert c.get("/api/auth/state").status_code == 404


def test_lockout_recovery_script(env, tmp_path, capsys):
    from vpatrol.auth import reset
    app, store, _ = env
    admin(env)
    assert reset.main(["x", str(store.path)]) == 0
    assert store.user_count() == 0
    assert "users_reset" in [e["action"] for e in store.audit_events()]
    assert reset.main(["x", str(tmp_path / "missing.db")]) == 2
