"""Checker findings for #5 logins and roles. Every test here FAILS on the code as delivered."""
import threading

import pytest
from test_auth import PW, admin, client, env, operator  # noqa: F401  (env is a fixture)

from vpatrol.auth.service import AuthError


def _run_threads(fns):
    errs = []

    def wrap(fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=wrap, args=(f,)) for f in fns]
    for t in ts:
        t.start()
    for t in ts:
        t.join(15)
    return errs


def test_concurrent_disable_cannot_leave_zero_admins(env):  # noqa: F811
    """MEDIUM. vpatrol/auth/service.py:211-216 (set_disabled): the last-admin check (active_admins) and the
    update (set_user_disabled) take the store lock separately. Two admins disabling each other at the same
    time both see 2 active admins and both succeed -> zero active admins, console locked (needs reset script)."""
    app, store, auth = env
    a = admin(env)
    assert a.post("/api/users", json={"username": "bob", "password": PW + "1", "role": "admin"}).status_code == 200
    real = store.active_admins
    barrier = threading.Barrier(2)

    def interleaved() -> int:
        n = real()
        barrier.wait(timeout=3)   # both requests have done their check before either writes
        return n
    store.active_admins = interleaved
    _run_threads([lambda: auth.set_disabled("david", "bob", True),
                  lambda: auth.set_disabled("bob", "david", True)])
    store.active_admins = real
    assert store.active_admins() >= 1


def test_parallel_wrong_passwords_are_throttled(env):  # noqa: F811
    """MEDIUM. vpatrol/auth/service.py:150-163 (login): throttle is check-then-act; failures are only recorded
    after the (30 ms) scrypt verify. N parallel guesses all pass wait_s() first, so an attacker gets N password
    checks per window instead of 5 (and N concurrent 16 MiB scrypt runs). Same pattern in setup() for codes."""
    app, store, auth = env
    admin(env)
    n = 12
    barrier = threading.Barrier(n)
    real = store.get_user

    def gu(name):
        barrier.wait(timeout=3)   # every request is past the throttle check before any has failed
        return real(name)
    store.get_user = gu
    statuses: list[int] = []

    def guess(i):
        try:
            auth.login("david", f"wrong-guess-{i:04d}", "203.0.113.9")
            statuses.append(200)
        except AuthError as e:
            statuses.append(e.status)
    _run_threads([lambda i=i: guess(i) for i in range(n)])
    store.get_user = real
    assert statuses.count(401) <= 5, f"{statuses.count(401)} password checks for one ip+user in one window"


def test_throttle_memory_is_bounded(env):  # noqa: F811
    """LOW. vpatrol/auth/service.py:78-87 (Throttle._prune via defaultdict): wait_s() creates a dict entry for
    every key it is asked about and entries are never dropped (only on success). One ip sending distinct
    usernames grows login_throttle._fails without limit, even while that ip is already refused with 429."""
    auth = env[2]
    for i in range(3000):
        try:
            auth.login(f"nouser{i}", "x" * 12, "198.51.100.7")
        except AuthError:
            pass
    assert len(auth.login_throttle._fails) < 100, len(auth.login_throttle._fails)


def test_setup_writes_setup_completed_audit(env):  # noqa: F811
    """LOW. vpatrol/auth/service.py:136-139 (setup): design requires a setup_completed audit record; the code
    only writes user_created(by=setup) + login."""
    admin(env)
    assert any(e["action"] == "setup_completed" for e in env[1].audit_events())


def test_usernames_cannot_impersonate_audit_actors(env):  # noqa: F811
    """LOW. vpatrol/auth/service.py:27,96-100 (USERNAME/check_username): names used as built-in audit actors
    ("system", "patrol", "lab", "setup") are accepted, so that user's logins/acks/clock changes appear in the
    audit trail as if done by the system or the patrol engine."""
    a = admin(env)
    for name in ("system", "patrol", "lab"):
        r = a.post("/api/users", json={"username": name, "password": PW + "9", "role": "operator"})
        assert r.status_code == 422, (name, r.status_code)


def test_failed_login_does_not_store_password_typed_as_username(env):  # noqa: F811
    """LOW. vpatrol/auth/service.py:162 (login): login_failed stores the raw username field (up to 64 chars,
    any characters). A password typed into the username box (common slip) lands in the audit log, which every
    operator can read via /api/audit. Store it only if it is a valid/existing username, else a marker."""
    app, store, auth = env
    secret = "Tr0ub4dor&3 my real password"
    client(app).post("/api/auth/login", json={"username": secret, "password": "whatever-123"})
    assert all(secret.lower() not in str(e["data"]) for e in store.audit_events())


def test_ack_note_length_is_capped(env):  # noqa: F811
    """LOW (pre-existing, item 11). vpatrol/api/app.py:41 (AckBody.note: str = ""): no max_length; any operator
    can write megabytes of text into the alerts table and the hash-chained audit log in one request."""
    o = operator(env)
    aid = o.get("/api/alerts?status=open").json()[0]["id"]
    r = o.post(f"/api/alerts/{aid}/ack", json={"note": "A" * 500_000})
    assert r.status_code == 422


@pytest.mark.xfail(reason="ACCEPTED RISK (builder decision): per-address cap of 30 failures also bounds "
                   "scrypt load; documented in README", strict=True)
def test_failed_logins_for_other_names_do_not_lock_out_correct_password(env):  # noqa: F811
    """LOW. vpatrol/auth/service.py:119,153 (ip_throttle 30/300 s): 30 wrong logins for ANY names from one
    address refuse the correct password of every user from that address for 5 min. README says only "that
    username" is locked. Behind NAT / a reverse proxy / Docker Desktop port forwarding (one source ip) anyone
    can keep the admin out. Fix: document it, or let the ip limit only cover unknown usernames."""
    app = env[0]
    admin(env)
    c = client(app)
    for i in range(30):
        c.post("/api/auth/login", json={"username": f"guess{i}", "password": "nope-nope-nope"})
    assert c.post("/api/auth/login", json={"username": "david", "password": PW}).status_code == 200


def test_admin_resetting_own_password_keeps_session(env):  # noqa: F811
    """LOW. vpatrol/auth/service.py:227-232 + routes.py:150: an admin using Users > Reset password on their own
    row is signed out mid-action (keep_session not passed), unlike /api/auth/password; the UI then says
    "Their sessions were ended" and drops to the sign-in gate."""
    a = admin(env)
    assert a.post("/api/users/david/password", json={"password": PW + "new"}).status_code == 200
    assert a.get("/api/auth/me").status_code == 200


def test_no_store_on_csrf_refusal_and_login_response(env):  # noqa: F811
    """LOW/nit. vpatrol/auth/routes.py:168 (CSRF 403) and routes.py:77-83 (login/setup responses carry the CSRF
    token) have no Cache-Control: no-store, unlike every other authenticated/401 response."""
    app = env[0]
    a = admin(env)
    r = a.post("/api/clock", json={"simulate": None}, headers={"X-VP-CSRF": "bad"})
    assert r.status_code == 403 and r.headers.get("cache-control") == "no-store"
    r = client(app).post("/api/auth/login", json={"username": "david", "password": PW})
    assert r.status_code == 200 and r.headers.get("cache-control") == "no-store"
