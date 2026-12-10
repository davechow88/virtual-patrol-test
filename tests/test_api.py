from conftest import person
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store


def test_console_api_round_trip(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    snaps = tmp_path / "snaps"
    eng = PatrolEngine(site, fake, store, snaps, time_scale=0.01)
    fake.dets["cam3"] = [person(0.3, 0.2, 0.5, 0.9)]
    eng.run_round(site.tours[0])
    c = TestClient(create_app(site, fake, store, eng, snaps))
    assert c.get("/").status_code == 200
    assert len(c.get("/api/status").json()["cameras"]) == 4
    assert c.get("/api/cameras/cam1/live.jpg").headers["content-type"] == "image/jpeg"
    aid = c.get("/api/alerts?status=open").json()[0]["id"]
    assert c.post(f"/api/alerts/{aid}/ack", json={"by": "op", "note": "ok"}).status_code == 200
    assert c.post(f"/api/alerts/{aid}/ack", json={"by": "op"}).status_code == 409
    pdf = c.get("/api/reports/daily.pdf")
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    assert c.get("/api/audit").json()["integrity"]["ok"]
    assert c.post("/api/tours/nope/run").status_code == 404
