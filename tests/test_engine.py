from conftest import person

from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store


def make(site, fake, tmp_path):
    store = Store(tmp_path / "p.db")
    return PatrolEngine(site, fake, store, tmp_path / "snaps", time_scale=0.01), store


def test_clear_site_gives_all_clear_round_with_snapshots(site, fake, tmp_path):
    eng, store = make(site, fake, tmp_path)
    eng.run_round(site.tours[0])
    r = store.rounds()[0]
    assert r["status"] == "all_clear"
    assert len(r["checkpoints"]) == len(site.tours[0].checkpoints)
    assert all((tmp_path / "snaps" / c["snapshot"]).exists() for c in r["checkpoints"])
    assert store.alerts() == []


def test_intruder_raises_one_alert_and_repeat_is_deduplicated(site, fake, tmp_path):
    eng, store = make(site, fake, tmp_path)
    fake.dets["cam1"] = [person(0.4, 0.3, 0.5, 0.8)]
    eng.run_round(site.tours[0])
    eng.run_round(site.tours[0])
    alerts = store.alerts()
    assert len(alerts) == 1 and alerts[0]["camera"] == "cam1"
    assert [r["status"] for r in store.rounds()] == ["exceptions", "exceptions"]


def test_camera_offline_raises_alert_without_snapshot(site, fake, tmp_path):
    eng, store = make(site, fake, tmp_path)
    fake.online["cam2"] = False
    eng.run_round(site.tours[0])
    a = {x["check_name"]: x for x in store.alerts() if x["camera"] == "cam2"}
    assert a["camera_online"]["snapshot"] is None
    assert "cannot verify" in a["zone_empty:driveway"]["detail"]  # offline never reads as "clear"
