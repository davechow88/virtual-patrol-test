"""Daily patrol report as PDF."""
from __future__ import annotations

import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from vpatrol.store.db import Store

_SGT = ZoneInfo("Asia/Singapore")


def _t(ts: float | None, tz: ZoneInfo = _SGT) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%d %b %H:%M:%S") if ts else "-"


def build_daily_report(store: Store, site_name: str, snap_dir: str | Path, hours: float = 24,
                       timezone: str = "Asia/Singapore") -> bytes:
    tz = ZoneInfo(timezone)
    end = time.time()
    start = end - hours * 3600
    rounds = store.rounds_between(start, end)
    alerts = store.alerts_between(start, end)
    cps = [c for r in rounds for c in r["checkpoints"]]
    done = [r for r in rounds if r["status"] != "running"]
    passed = sum(1 for c in cps if c["passed"])
    audit = store.verify_audit()

    ss = getSampleStyleSheet()
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm, title="Virtual patrol report")
    story = [
        Paragraph(f"Virtual Patrol Report: {escape(site_name)}", ss["Title"]),
        Paragraph(f"Period: {_t(start, tz)} to {_t(end, tz)}  ·  PROTOTYPE, simulated cameras", ss["Normal"]),
        Spacer(1, 6 * mm),
    ]
    summary = [["Rounds completed", str(len(done))],
               ["Checkpoints checked", str(len(cps))],
               ["Checkpoints passed", f"{passed} ({(100 * passed / len(cps)) if cps else 0:.0f}%)"],
               ["Exceptions raised", str(len(alerts))],
               ["Open exceptions", str(sum(1 for a in alerts if a["status"] == "open"))],
               ["Audit log integrity", "VERIFIED" if audit["ok"] else f"BROKEN at entry {audit.get('broken_at')}"]]
    t = Table(summary, colWidths=[60 * mm, 100 * mm])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                           ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke)]))
    story += [t, Spacer(1, 6 * mm), Paragraph("Exceptions", ss["Heading2"])]
    if not alerts:
        story.append(Paragraph("No exceptions in this period.", ss["Normal"]))
    elif len(alerts) > 40:
        story.append(Paragraph(f"Showing the latest 40 of {len(alerts)} exceptions. "
                               "The full list is in the console and audit log.", ss["Normal"]))
    rows = [["Time", "Camera", "Check", "Detail", "Status", "Snapshot"]]
    for a in alerts[:40]:
        img: Any = "-"
        p = Path(snap_dir) / (a["snapshot"] or "")
        if a["snapshot"] and p.is_file():
            try:
                ImageReader(str(p)).getSize()  # corrupt/empty files must not break the whole report
                img = Image(str(p), width=40 * mm, height=24 * mm)
            except Exception:
                img = "(snapshot unreadable)"
        status = a["status"] + (f"\nby {a['acked_by']}" if a["acked_by"] else "")
        rows.append([_t(a["created_at"], tz), a["camera"], a["check_name"],
                     Paragraph(escape(str(a["detail"])), ss["BodyText"]), status, img])
    if alerts:
        at = Table(rows, colWidths=[24 * mm, 22 * mm, 26 * mm, 40 * mm, 22 * mm, 42 * mm], repeatRows=1)
        at.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                                ("VALIGN", (0, 0), (-1, -1), "TOP"), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
        story.append(at)
    story += [Spacer(1, 6 * mm), Paragraph("Rounds", ss["Heading2"])]
    rr = [["Round", "Tour", "Started", "Finished", "Result"]]
    rr += [[str(r["id"]), r["tour"], _t(r["started_at"], tz), _t(r["finished_at"], tz), r["status"]]
           for r in rounds[:60]]
    if len(rounds) > 60:
        story.append(Paragraph(f"Showing the latest 60 of {len(rounds)} rounds.", ss["Normal"]))
    rt = Table(rr, repeatRows=1)
    rt.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    story.append(rt)
    doc.build(story)
    return buf.getvalue()
