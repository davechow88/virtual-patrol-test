"""SQLite store with a hash-chained audit log (tamper-evident)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from vpatrol.contracts import CheckpointResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds(
  id INTEGER PRIMARY KEY, tour TEXT, started_at REAL, finished_at REAL, status TEXT, site_time TEXT);
CREATE TABLE IF NOT EXISTS checkpoints(
  id INTEGER PRIMARY KEY, round_id INTEGER, seq INTEGER, camera TEXT, preset TEXT,
  started_at REAL, finished_at REAL, passed INTEGER, results TEXT, snapshot TEXT);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, created_at REAL, camera TEXT, check_name TEXT, detail TEXT,
  snapshot TEXT, round_id INTEGER, status TEXT, acked_at REAL, acked_by TEXT, note TEXT, description TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL, role TEXT NOT NULL,
  created_at REAL, disabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, csrf TEXT NOT NULL, created_at REAL, expires_at REAL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, at REAL, actor TEXT, action TEXT, data TEXT, prev_hash TEXT, hash TEXT);
"""


def _hash(prev: str, at: float, actor: str, action: str, data: str) -> str:
    # JSON array encoding: unambiguous field boundaries (no "a|b" + "c" == "a" + "b|c")
    return hashlib.sha256(json.dumps([prev, f"{at:.6f}", actor, action, data]).encode()).hexdigest()


def _legacy_hash(prev: str, at: float, actor: str, action: str, data: str) -> str:
    """The very first version joined the fields with '|'. Old databases still verify (only before any new entry)."""
    return hashlib.sha256(f"{prev}|{at:.6f}|{actor}|{action}|{data}".encode()).hexdigest()


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = Path(path)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # migrate databases created by earlier versions
            for table, col in (("rounds", "site_time"), ("alerts", "description")):
                cols = [r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")]
                if col not in cols:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
            # rounds cut off by a restart must not stay "running" forever
            stale = self._db.execute("SELECT id FROM rounds WHERE status='running'").fetchall()
            for r in stale:
                self._db.execute("UPDATE rounds SET status='interrupted', finished_at=? WHERE id=?",
                                 (time.time(), r["id"]))
                self._audit_locked("system", "round_finished", {"round": r["id"], "status": "interrupted"})

    # ---- users and sessions (see vpatrol/auth) -------------------------------------------------
    def user_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def create_user(self, username: str, pw_hash: str, role: str, only_if_none: bool = False) -> bool:
        """False if the name is taken (or, with only_if_none, if any user already exists)."""
        with self._lock:
            if only_if_none and self._db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
                return False
            try:
                self._db.execute("INSERT INTO users(username,pw_hash,role,created_at) VALUES(?,?,?,?)",
                                 (username, pw_hash, role, time.time()))
            except sqlite3.IntegrityError:
                return False
            self._db.commit()
            return True

    def get_user(self, username: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(r) if r else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT id,username,role,created_at,disabled FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def active_admins(self) -> int:
        with self._lock:
            return int(self._db.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin' AND disabled=0").fetchone()[0])

    def set_user_disabled(self, username: str, disabled: bool) -> str:
        """'ok', 'not_found' or 'last_admin'. The last-active-admin check and the update are one step."""
        with self._lock:
            u = self._db.execute("SELECT role, disabled FROM users WHERE username=?", (username,)).fetchone()
            if u is None:
                return "not_found"
            if disabled and u["role"] == "admin" and not u["disabled"] and self._db.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND disabled=0").fetchone()[0] <= 1:
                return "last_admin"
            cur = self._db.execute("UPDATE users SET disabled=? WHERE username=?", (int(disabled), username))
            if disabled and cur.rowcount:
                self._db.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE username=?)",
                                 (username,))
            self._db.commit()
            return "ok"

    def set_user_password(self, username: str, pw_hash: str, keep_session: str | None = None) -> bool:
        """New password: every session of that user ends, except `keep_session` (their current one)."""
        with self._lock:
            cur = self._db.execute("UPDATE users SET pw_hash=? WHERE username=?", (pw_hash, username))
            self._db.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE username=?)"
                             " AND token_hash IS NOT ?", (username, keep_session))
            self._db.commit()
            return bool(cur.rowcount)

    def get_setting(self, key: str) -> Any | None:
        with self._lock:
            r = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else None

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
            self._db.commit()

    def change_setting_audited(self, key: str, value: Any | None, actor: str, action: str,
                               data: dict[str, Any]) -> None:
        """Save (or, with value None, delete) a setting and write its audit entry in ONE transaction:
        a change is never stored without its audit record, nor the other way round."""
        with self._lock:
            try:
                if value is None:
                    self._db.execute("DELETE FROM settings WHERE key=?", (key,))
                else:
                    self._db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
                self._audit_locked(actor, action, data)      # commits both
            except Exception:
                self._db.rollback()
                raise

    def delete_setting(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM settings WHERE key=?", (key,))
            self._db.commit()

    def remove_all_users(self) -> int:
        with self._lock:
            n = self._db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            self._db.execute("DELETE FROM sessions")
            self._db.execute("DELETE FROM users")
            self._db.commit()
            return int(n)

    def create_session(self, token_hash: str, username: str, csrf: str, expires_at: float) -> None:
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
            self._db.execute(
                "INSERT INTO sessions(token_hash,user_id,csrf,created_at,expires_at)"
                " VALUES(?,(SELECT id FROM users WHERE username=?),?,?,?)",
                (token_hash, username, csrf, time.time(), expires_at))
            self._db.commit()

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        """The live session with its user, or None if unknown, expired or the user is disabled."""
        with self._lock:
            r = self._db.execute(
                "SELECT s.csrf, s.expires_at, u.username, u.role FROM sessions s JOIN users u ON u.id=s.user_id"
                " WHERE s.token_hash=? AND s.expires_at>? AND u.disabled=0", (token_hash, time.time())).fetchone()
        return dict(r) if r else None

    def delete_session(self, token_hash: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
            self._db.commit()

    def reset(self) -> None:
        """Lab reset: wipe every table. The audit chain starts again from GENESIS (and still verifies,
        because the tables it is replayed against are empty too)."""
        with self._lock:
            for table in ("checkpoints", "alerts", "rounds", "audit"):
                self._db.execute(f"DELETE FROM {table}")
            self._db.commit()

    def audit_events(self, actions: set[str] | None = None) -> list[dict[str, Any]]:
        """Audit entries in order (id, action, data, at), optionally only some actions. Read-only."""
        with self._lock:
            rows = self._db.execute("SELECT id,at,actor,action,data FROM audit ORDER BY id").fetchall()
        return [{"id": r["id"], "at": r["at"], "actor": r["actor"], "action": r["action"],
                 "data": json.loads(r["data"])}
                for r in rows if actions is None or r["action"] in actions]

    # ---- audit -------------------------------------------------------
    def audit(self, actor: str, action: str, data: dict[str, Any]) -> None:
        with self._lock:
            self._audit_locked(actor, action, data)

    def _audit_locked(self, actor: str, action: str, data: dict[str, Any]) -> None:
        row = self._db.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        prev = row["hash"] if row else "GENESIS"
        at = time.time()
        payload = json.dumps(data, sort_keys=True)
        h = _hash(prev, at, actor, action, payload)
        self._db.execute(
            "INSERT INTO audit(at,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
            (at, actor, action, payload, prev, h))
        self._db.commit()

    def verify_audit(self) -> dict[str, Any]:
        prev = "GENESIS"
        n = 0
        legacy_ok = True
        with self._lock:   # one short, consistent read of rows AND tables (cheap SQL only); the heavy work is outside
            rows = self._db.execute("SELECT * FROM audit ORDER BY id").fetchall()
            tables = self._read_tables()
        for r in rows:
            expect = _hash(prev, r["at"], r["actor"], r["action"], r["data"])
            if r["prev_hash"] == prev and r["hash"] == expect:
                legacy_ok = False
            elif not (legacy_ok and r["prev_hash"] == prev
                      and r["hash"] == _legacy_hash(prev, r["at"], r["actor"], r["action"], r["data"])):
                return {"ok": False, "broken_at": r["id"], "checked": n}
            prev = r["hash"]
            n += 1
        mismatch = self._replay_matches_tables(rows, tables)
        if mismatch:
            return {"ok": False, "checked": n, "table_mismatch": mismatch}
        return {"ok": True, "checked": n}

    def _read_tables(self) -> tuple[list[Any], list[Any], list[Any]]:
        """Raw rounds, checkpoints and alerts rows as they are now (cheap SQL only; they are parsed outside the
        lock by _replay_matches_tables). Caller holds the store lock."""
        return (self._db.execute("SELECT id,status,site_time FROM rounds").fetchall(),
                self._db.execute("SELECT * FROM checkpoints").fetchall(),
                self._db.execute("SELECT * FROM alerts").fetchall())

    def _read_tables_locked(self) -> tuple[list[Any], list[Any], list[Any]]:
        with self._lock:
            return self._read_tables()

    def _replay_matches_tables(self, rows: list[sqlite3.Row],
                               tables: tuple[list[Any], list[Any], list[Any]] | None = None) -> str | None:
        """Rebuild rounds/checkpoints/alerts from the audit log and compare with the tables,
        so editing a table row without a matching audit entry is detected."""
        rounds: dict[int, tuple[str, str | None]] = {}
        cps: dict[tuple[int, int], dict[str, Any]] = {}
        alerts: dict[int, dict[str, Any]] = {}
        for r in rows:
            d, a = json.loads(r["data"]), r["action"]
            if a == "round_started":
                rounds[d["round"]] = ("running", d.get("site_time"))
            elif a == "round_finished" and d["round"] in rounds:
                rounds[d["round"]] = (d["status"], rounds[d["round"]][1])
            elif a == "checkpoint":
                cps[(d["round"], d["seq"])] = {k: d.get(k) for k in
                                               ("camera", "preset", "passed", "snapshot", "results")}
            elif a == "alert_raised":
                alerts[d["alert"]] = {"camera": d["camera"], "check_name": d["check"], "detail": d["detail"],
                                      "snapshot": d.get("snapshot"), "round_id": d.get("round"),
                                      "status": "open", "acked_by": None, "note": None,
                                      "description": d.get("description")}
            elif a == "alert_described" and d["alert"] in alerts:
                alerts[d["alert"]]["description"] = d["description"]
            elif a == "alert_acknowledged" and d["alert"] in alerts:
                alerts[d["alert"]].update(status="acknowledged", acked_by=r["actor"], note=d["note"])
            elif a == "alert_resolved" and d["alert"] in alerts:
                alerts[d["alert"]]["status"] = "resolved"
        raw_rounds, raw_cps, raw_alerts = tables if tables is not None else self._read_tables_locked()
        t_rounds = {x["id"]: (x["status"], x["site_time"]) for x in raw_rounds}
        t_cps = {(x["round_id"], x["seq"]): {"camera": x["camera"], "preset": x["preset"],
                                              "passed": bool(x["passed"]), "snapshot": x["snapshot"],
                                              "results": json.loads(x["results"])} for x in raw_cps}
        t_alerts = {x["id"]: {k: x[k] for k in ("camera", "check_name", "detail", "snapshot", "round_id",
                                                "status", "acked_by", "note", "description")} for x in raw_alerts}
        if t_rounds != rounds:
            return "rounds"
        if t_cps != cps:
            return "checkpoints"
        if t_alerts != alerts:
            return "alerts"
        return None

    def audit_log(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id,at,actor,action,data FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- rounds ------------------------------------------------------
    def start_round(self, tour: str, site_time: str | None = None) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO rounds(tour,started_at,status,site_time) VALUES(?,?,'running',?)",
                (tour, time.time(), site_time))
            rid = int(cur.lastrowid or 0)
            self._audit_locked("patrol", "round_started", {"round": rid, "tour": tour, "site_time": site_time})
        return rid

    def finish_round(self, rid: int, status: str) -> None:
        with self._lock:
            self._db.execute("UPDATE rounds SET finished_at=?, status=? WHERE id=?",
                             (time.time(), status, rid))
            self._audit_locked("patrol", "round_finished", {"round": rid, "status": status})

    def add_checkpoint(self, r: CheckpointResult) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO checkpoints(round_id,seq,camera,preset,started_at,finished_at,passed,results,snapshot)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (r.round_id, r.seq, r.camera, r.preset, r.started_at, r.finished_at, int(r.passed),
                 json.dumps([x.model_dump() for x in r.results]), r.snapshot))
            self._audit_locked("patrol", "checkpoint", {
                "round": r.round_id, "seq": r.seq, "camera": r.camera, "preset": r.preset,
                "passed": r.passed, "snapshot": r.snapshot,
                "results": [x.model_dump() for x in r.results]})

    def rounds(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                cps = self._db.execute(
                    "SELECT * FROM checkpoints WHERE round_id=? ORDER BY seq", (r["id"],)).fetchall()
                d["checkpoints"] = [{**dict(c), "results": json.loads(c["results"]),
                                     "passed": bool(c["passed"])} for c in cps]
                out.append(d)
        return out

    def rounds_between(self, start: float, end: float) -> list[dict[str, Any]]:
        return [r for r in self.rounds(10_000) if start <= r["started_at"] < end]

    # ---- alerts ------------------------------------------------------
    def open_alert_exists(self, camera: str, check: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM alerts WHERE camera=? AND check_name=? AND status IN ('open','acknowledged')",
                (camera, check)).fetchone()
        return row is not None

    def resolve_alerts(self, camera: str, check: str, round_id: int) -> None:
        """A later patrol found the condition clear: close open alerts for it."""
        with self._lock:
            ids = [r["id"] for r in self._db.execute(
                "SELECT id FROM alerts WHERE camera=? AND check_name=? AND status IN ('open','acknowledged')",
                (camera, check))]
            for aid in ids:
                self._db.execute("UPDATE alerts SET status='resolved' WHERE id=?", (aid,))
                self._audit_locked("patrol", "alert_resolved", {"alert": aid, "round": round_id})

    def raise_alert(self, camera: str, check: str, detail: str, snapshot: str | None, round_id: int,
                    description: str | None = None) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO alerts(created_at,camera,check_name,detail,snapshot,round_id,status,description)"
                " VALUES(?,?,?,?,?,?,'open',?)",
                (time.time(), camera, check, detail, snapshot, round_id, description))
            aid = int(cur.lastrowid or 0)
            self._audit_locked("patrol", "alert_raised",
                               {"alert": aid, "camera": camera, "check": check, "detail": detail,
                                "snapshot": snapshot, "round": round_id, "description": description})
        return aid

    def set_alert_description(self, aid: int, text: str) -> bool:
        """Add an AI description to an alert that has none yet. False if the alert is gone or already has one."""
        with self._lock:
            cur = self._db.execute("UPDATE alerts SET description=? WHERE id=? AND description IS NULL", (text, aid))
            if not cur.rowcount:
                return False
            self._audit_locked("describer", "alert_described", {"alert": aid, "description": text})
        return True

    def ack_alert(self, aid: int, by: str, note: str) -> str:
        """Returns "ok", "not_found" or "not_open" (already acknowledged or resolved)."""
        with self._lock:
            if not 0 < aid < 2**62:
                return "not_found"
            row = self._db.execute("SELECT status FROM alerts WHERE id=?", (aid,)).fetchone()
            if row is None:
                return "not_found"
            if row["status"] != "open":
                return "not_open"   # already acknowledged, or a patrol resolved it meanwhile: nothing to do
            self._db.execute("UPDATE alerts SET status='acknowledged', acked_at=?, acked_by=?, note=? WHERE id=?",
                             (time.time(), by, note, aid))
            self._audit_locked(by, "alert_acknowledged", {"alert": aid, "note": note})
        return "ok"

    def alerts(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        q = "SELECT * FROM alerts" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT ?"
        args: tuple[Any, ...] = (status, limit) if status else (limit,)
        with self._lock:
            return [dict(r) for r in self._db.execute(q, args).fetchall()]

    def alerts_between(self, start: float, end: float) -> list[dict[str, Any]]:
        return [a for a in self.alerts(limit=10_000) if start <= a["created_at"] < end]
