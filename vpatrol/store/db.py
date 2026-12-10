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
  id INTEGER PRIMARY KEY, tour TEXT, started_at REAL, finished_at REAL, status TEXT);
CREATE TABLE IF NOT EXISTS checkpoints(
  id INTEGER PRIMARY KEY, round_id INTEGER, seq INTEGER, camera TEXT, preset TEXT,
  started_at REAL, finished_at REAL, passed INTEGER, results TEXT, snapshot TEXT);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, created_at REAL, camera TEXT, check_name TEXT, detail TEXT,
  snapshot TEXT, round_id INTEGER, status TEXT, acked_at REAL, acked_by TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, at REAL, actor TEXT, action TEXT, data TEXT, prev_hash TEXT, hash TEXT);
"""


def _hash(prev: str, at: float, actor: str, action: str, data: str) -> str:
    return hashlib.sha256(f"{prev}|{at:.6f}|{actor}|{action}|{data}".encode()).hexdigest()


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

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
        with self._lock:
            rows = self._db.execute("SELECT * FROM audit ORDER BY id").fetchall()
        for r in rows:
            expect = _hash(prev, r["at"], r["actor"], r["action"], r["data"])
            if r["prev_hash"] != prev or r["hash"] != expect:
                return {"ok": False, "broken_at": r["id"], "checked": n}
            prev = r["hash"]
            n += 1
        return {"ok": True, "checked": n}

    def audit_log(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id,at,actor,action,data FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- rounds ------------------------------------------------------
    def start_round(self, tour: str) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO rounds(tour,started_at,status) VALUES(?,?,'running')", (tour, time.time()))
            rid = int(cur.lastrowid or 0)
            self._audit_locked("patrol", "round_started", {"round": rid, "tour": tour})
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
                "passed": r.passed, "snapshot": r.snapshot})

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
    def open_alert_exists(self, camera: str, check: str, since: float) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM alerts WHERE camera=? AND check_name=? AND status='open' AND created_at>=?",
                (camera, check, since)).fetchone()
        return row is not None

    def raise_alert(self, camera: str, check: str, detail: str, snapshot: str | None, round_id: int) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO alerts(created_at,camera,check_name,detail,snapshot,round_id,status)"
                " VALUES(?,?,?,?,?,?,'open')", (time.time(), camera, check, detail, snapshot, round_id))
            aid = int(cur.lastrowid or 0)
            self._audit_locked("patrol", "alert_raised",
                               {"alert": aid, "camera": camera, "check": check, "detail": detail})
        return aid

    def ack_alert(self, aid: int, by: str, note: str) -> bool:
        with self._lock:
            cur = self._db.execute(
                "UPDATE alerts SET status='acknowledged', acked_at=?, acked_by=?, note=? WHERE id=? AND status='open'",
                (time.time(), by, note, aid))
            if cur.rowcount == 0:
                self._db.commit()
                return False
            self._audit_locked(by, "alert_acknowledged", {"alert": aid, "note": note})
        return True

    def alerts(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        q = "SELECT * FROM alerts" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT ?"
        args: tuple[Any, ...] = (status, limit) if status else (limit,)
        with self._lock:
            return [dict(r) for r in self._db.execute(q, args).fetchall()]

    def alerts_between(self, start: float, end: float) -> list[dict[str, Any]]:
        return [a for a in self.alerts(limit=10_000) if start <= a["created_at"] < end]
