"""CHECKER findings for the console schedule editor. Every test here FAILS today and documents a defect."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vpatrol.api.app import create_app
from vpatrol.contracts import load_site
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.patrol.schedule import KEY, ScheduleManager
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "vpatrol" / "api" / "static" / "index.html"


@pytest.fixture
def site():
    return load_site(ROOT / "config" / "site.yaml")


@pytest.fixture
def stack(site, fake, tmp_path):
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    mgr = ScheduleManager(site, store, eng)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn", schedule_mgr=mgr),
                   raise_server_exceptions=False)
    return c, site, store, eng, mgr


def restart(store, fake, tmp_path, drop_window=None):
    """Fresh site/engine/manager on the same DB, as main.py does (manager built, then load_saved)."""
    s = load_site(ROOT / "config" / "site.yaml")
    if drop_window:
        del s.windows[drop_window]          # the YAML was edited: this window no longer exists
    eng = PatrolEngine(s, fake, store, tmp_path / "sn-r", time_scale=0.01)
    mgr = ScheduleManager(s, store, eng)
    mgr.load_saved()
    app = create_app(s, fake, store, eng, tmp_path / "sn-r", schedule_mgr=mgr)
    return s, mgr, TestClient(app, raise_server_exceptions=False)


def tour(s, tid):
    return next(t for t in s.tours if t.id == tid)


def test_stale_saved_override_poisons_every_later_save(stack, fake, tmp_path):
    """MEDIUM. vpatrol/patrol/schedule.py:118-121 (update merges into the stale saved dict) + :136-146
    (load_saved drops ALL saved changes if one entry is stale). Once a saved window is gone from the YAML,
    every later console change is accepted (200, applied live, audited) but silently thrown away at the
    next restart, forever, until someone presses Restore. Fix: in load_saved prune entries that no longer
    fit (per item), apply the rest, re-save the pruned dict and audit what was dropped."""
    c, site, store, eng, mgr = stack
    assert c.put("/api/schedule", json={"windows": {"late_night": {"start": "22:00", "end": "05:00",
                                                                     "days": ["mon"]}}}).status_code == 200
    # the site's YAML drops late_night; restart: saved changes ignored (accepted behaviour)
    s2, mgr2, c2 = restart(store, fake, tmp_path, drop_window="late_night")
    # the admin now makes a perfectly valid change; it is accepted and applied live
    r = c2.put("/api/schedule", json={"tours": {"night_round": {"every_seconds": 77,
                                                                "active": ["after_hours", "sunday"]}}})
    assert r.status_code == 200 and tour(s2, "night_round").every_seconds == 77
    # next restart (same YAML): the change the console reported as saved is gone
    s3, mgr3, c3 = restart(store, fake, tmp_path, drop_window="late_night")
    assert tour(s3, "night_round").every_seconds == 77


def test_ignored_saved_changes_leave_no_operator_visible_trace(stack, fake, tmp_path):
    """LOW. vpatrol/patrol/schedule.py:141-144 + vpatrol/api/app.py:102. When saved changes are ignored at
    start, only a server log line is written: no audit entry, and GET /api/schedule still reports
    customised=true although the running site uses the YAML values. Fix: audit `schedule_load_failed`
    (with the reason) and make `customised` reflect what was actually applied."""
    c, site, store, eng, mgr = stack
    c.put("/api/schedule", json={"windows": {"late_night": {"start": "22:00", "end": "05:00", "days": ["mon"]}},
                                 "tours": {"night_round": {"every_seconds": 77, "active": ["after_hours", "sunday"]}}})
    s2, mgr2, c2 = restart(store, fake, tmp_path, drop_window="late_night")
    # fixed behaviour: the entry that no longer fits is dropped alone, the valid change still applies,
    # the drop is audited and the saved value no longer contains the stale entry
    assert tour(s2, "night_round").every_seconds == 77
    acts = [e["action"] for e in store.audit_events()]
    assert "schedule_load_failed" in acts
    assert "late_night" not in (store.get_setting(KEY) or {}).get("windows", {})


def test_non_ascii_digits_accepted_as_window_times(stack):
    """LOW. vpatrol/contracts.py:29 `_HHMM` uses `\\d`, which matches any Unicode digit; WindowEdit only caps
    length. "0٧:0٠" (Arabic-Indic digits) is accepted, saved and applied; the console's <input type=time>
    cannot show it, so the editor then sends "" and every later save is refused until Restore.
    Fix: `[0-9]` (or re.ASCII) in _HHMM, and fullmatch instead of `$`."""
    c, site, store, eng, mgr = stack
    r = c.put("/api/schedule", json={"windows": {"business_hours": {"start": "0٧:0٠", "end": "19:00",
                                                                     "days": ["mon"]}}})
    assert r.status_code == 422, (r.status_code, site.windows["business_hours"].start,
                                  store.get_setting(KEY))


def test_yaml_interval_below_editor_minimum_locks_the_editor(site, fake, tmp_path):
    """LOW. vpatrol/patrol/schedule.py:36 (TourEdit every_seconds ge=30) vs vpatrol/contracts.py:122
    (TourCfg every_seconds ge=10). A YAML tour with every_seconds 10..29 (valid config) makes every save
    from the console fail, because the editor always sends every scheduled tour (index.html:276-279) and
    the unchanged value is refused. Fix: only validate bounds for tours whose value actually changes, or
    align the bounds."""
    tour(site, "night_round").every_seconds = 15            # as if site.yaml said 15 (allowed by TourCfg)
    store = Store(tmp_path / "s.db")
    eng = PatrolEngine(site, fake, store, tmp_path / "sn", time_scale=0.01)
    mgr = ScheduleManager(site, store, eng)
    c = TestClient(create_app(site, fake, store, eng, tmp_path / "sn", schedule_mgr=mgr))
    body = mgr.current()                                    # what the editor sends: everything as it is ...
    body["windows"]["business_hours"]["end"] = "18:00"      # ... plus one unrelated edit
    r = c.put("/api/schedule", json=body)
    assert r.status_code == 200, r.text


def _ui_minutes_roundtrip(seconds: int) -> int:
    """Run the editor's exact JS conversion (display, then parse back on save) in node."""
    html = INDEX.read_text()
    show = re.search(r'value="\$\{(Math\.round\(t\.every_seconds / 6\) / 10)\}"', html)
    back = re.search(r"ei\.value === ei\.dataset\.shown \? parseInt\(ei\.dataset\.orig, 10\) : "
                     r"Math\.round\(parseFloat\(ei\.value\) \* 60\)", html)
    assert show and back, "editor conversion code changed"
    # untouched field: the input still holds the shown value, so the exact original seconds go back
    js = (f"const t={{every_seconds:{seconds}}}; const shown=String({show.group(1)});"
          f"const ei={{value:shown,dataset:{{shown:shown,orig:String(t.every_seconds)}}}};"
          f"console.log({back.group(0)});")
    out = subprocess.run([shutil.which("node") or "/opt/node22/bin/node", "-e", js],
                         capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


@pytest.mark.skipif(not (shutil.which("node") or Path("/opt/node22/bin/node").exists()), reason="needs node")
def test_editor_silently_changes_intervals_not_multiple_of_6s(stack):
    """MEDIUM. vpatrol/api/static/index.html:263 (shows Math.round(s/6)/10 min) + :278 (sends
    round(min*60)). Any interval that is not a multiple of 6 s (e.g. 45 s, set earlier from the console or
    the YAML) is rewritten on EVERY save, even when the admin only edited a window: 45 -> 48 s, 100 -> 102 s,
    and a schedule_changed audit claims the admin changed it. Fix: show/parse seconds exactly (or only
    send tours whose inputs were touched)."""
    c, site, store, eng, mgr = stack
    assert c.put("/api/schedule", json={"tours": {"day_round": {"every_seconds": 45,
                                                                "active": ["business_hours"]}}}).status_code == 200
    sent = _ui_minutes_roundtrip(45)
    body = mgr.current()
    body["tours"]["day_round"]["every_seconds"] = sent          # what the untouched editor field sends back
    body["windows"]["sunday"]["end"] = "18:00"                  # the only thing the admin changed
    c.put("/api/schedule", json=body)
    assert tour(site, "day_round").every_seconds == 45, f"editor sent {sent} for 45"


def test_audit_failure_leaves_change_saved_and_live_but_unaudited(stack, monkeypatch):
    """LOW. vpatrol/patrol/schedule.py:121-125. Order is save -> apply -> audit. If the audit write fails
    the client gets a 500 (the console shows "Not saved.") while the change IS saved and live, with no
    audit record. Fix: write setting + audit in one DB transaction before applying (or roll back both)."""
    c, site, store, eng, mgr = stack

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(store, "_audit_locked", boom)   # the audit write now happens inside the save transaction
    r = c.put("/api/schedule", json={"tours": {"day_round": {"every_seconds": 600, "active": ["business_hours"]}}})
    assert r.status_code == 500
    assert tour(site, "day_round").every_seconds == 300 and store.get_setting(KEY) is None
