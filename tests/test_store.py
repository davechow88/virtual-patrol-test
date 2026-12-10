import sqlite3

from vpatrol.store.db import Store


def test_audit_chain_detects_tampering(tmp_path):
    s = Store(tmp_path / "p.db")
    rid = s.start_round("t")
    s.raise_alert("cam1", "zone_empty:a", "1 person", None, rid)
    s.finish_round(rid, "exceptions")
    assert s.verify_audit()["ok"]
    db = sqlite3.connect(tmp_path / "p.db")
    db.execute("UPDATE audit SET data='{}' WHERE id=2")
    db.commit()
    v = s.verify_audit()
    assert not v["ok"] and v["broken_at"] == 2


def test_alert_ack_is_once_only_and_logged(tmp_path):
    s = Store(tmp_path / "p.db")
    aid = s.raise_alert("cam1", "c", "d", None, 1)
    assert s.ack_alert(aid, "alice", "checked") == "ok"
    assert s.ack_alert(aid, "bob", "again") == "not_open"
    assert s.ack_alert(999, "bob", "x") == "not_found"
    assert s.alerts()[0]["acked_by"] == "alice"
    assert any(e["action"] == "alert_acknowledged" for e in s.audit_log())
