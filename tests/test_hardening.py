"""Defence in depth: even if markup reaches the data, the console and the PDF must not run or choke on it."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from vpatrol.detection.frigate import _clean_label
from vpatrol.reports.daily import build_daily_report
from vpatrol.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
BAD = 'x" onmouseover="alert(1)//<img src="/nonexistent/x.png"/>'


def test_detection_labels_are_plain_words():
    assert _clean_label("Person") == "person"
    assert _clean_label("traffic light") == "traffic light"
    for bad in (BAD, "", None, "a" * 40, "<b>", 'x"y'):
        assert _clean_label(bad) == "object"


def test_daily_pdf_survives_markup_in_alert_text(tmp_path):
    st = Store(tmp_path / "t.db")
    rid = st.start_round("t", "x")
    st.raise_alert("cam1", "zone_empty", BAD + "<b>unclosed", None, rid, None)
    pdf = build_daily_report(st, "Site <i>&", tmp_path, 24, "Asia/Singapore")
    assert bytes(pdf)[:4] == b"%PDF"


def test_console_escapes_check_details_in_title_attributes():
    html = (ROOT / "vpatrol/api/static/index.html").read_text()
    assert 'title="${esc(c.results.map(' in html
    node = shutil.which("node") or "/opt/node22/bin/node"
    if not Path(node).exists():
        pytest.skip("no node")
    start = html.index("async function rounds() {")
    end = html.index("async function audit()", start)
    data = [{"id": 1, "tour": "t", "status": "exceptions", "started_at": 1.0, "site_time": "x", "checkpoints": [
        {"camera": "cam1", "preset": None, "passed": False, "snapshot": None,
         "results": [{"check": "c", "passed": False, "detail": BAD, "skipped": False}]}]}]
    esc_js = html[html.index("const esc = "):].split("\n", 1)[0]    # the console's own escaping helper
    js = (esc_js + "\nconst out = {}; const $ = id => (out[id] = out[id] || {});\n"
          f"const DATA = {json.dumps(data)};\nconst j = async () => DATA; const t = x => String(x);\n"
          + html[start:end] + "\nrounds().then(() => process.stdout.write(out.rounds.innerHTML));\n")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30).stdout
    assert "onmouseover" in out and '" onmouseover=' not in out   # present only as harmless escaped text
