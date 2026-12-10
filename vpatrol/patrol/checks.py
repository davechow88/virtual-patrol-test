"""Pure check logic (no I/O) so it is easy to test."""
from __future__ import annotations

from vpatrol.contracts import (
    CameraCfg,
    CameraState,
    Check,
    CheckResult,
    Detection,
    MaxCount,
    Point,
    Rect,
    SceneMatches,
    ZoneEmpty,
    check_name,
)

SUSTAINED_MOTION_SAMPLES = 2


def to_view(box: Rect, view: Rect | None) -> Rect | None:
    """Map a full-frame box into a preset view (crop). None if outside the view."""
    if view is None:
        return box
    vx1, vy1, vx2, vy2 = view
    x1, y1, x2, y2 = max(box[0], vx1), max(box[1], vy1), min(box[2], vx2), min(box[3], vy2)
    if x1 >= x2 or y1 >= y2:
        return None
    vw, vh = vx2 - vx1, vy2 - vy1
    return ((x1 - vx1) / vw, (y1 - vy1) / vh, (x2 - vx1) / vw, (y2 - vy1) / vh)


def point_in_polygon(p: Point, poly: list[Point]) -> bool:
    x, y = p
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_zone(d: Detection, poly: list[Point], view: Rect | None) -> bool:
    b = to_view(d.box, view)
    if b is None:
        return False
    foot = ((b[0] + b[2]) / 2, min(b[3], 0.999))  # bottom-centre = where the object stands
    return point_in_polygon(foot, poly)


def _all_live(samples: list[CameraState]) -> bool:
    return bool(samples) and all(s.online for s in samples)


def _peak_counts(samples: list[CameraState], poly: list[Point], view: Rect | None) -> dict[str, int]:
    """Highest number of each object type seen in the zone in any single sample."""
    peak: dict[str, int] = {}
    for s in samples:
        seen: dict[str, int] = {}
        for d in s.detections:
            if d.label != "motion" and in_zone(d, poly, view):
                seen[d.label] = seen.get(d.label, 0) + 1
        for k, v in seen.items():
            peak[k] = max(peak.get(k, 0), v)
    return peak


def _plural(n: int, label: str) -> str:
    return f"{n} {label}{'s' if n > 1 else ''}"


def evaluate(checks: list[Check], samples: list[CameraState], cam: CameraCfg, preset: str | None,
             active_windows: set[str] | None = None,
             scene_scores: dict[str, float | None] | None = None) -> list[CheckResult]:
    """active_windows: names of time windows open right now (None = treat every window as open).
    scene_scores: reference name -> measured change vs the reference (None = no reference captured)."""
    view = cam.ptz_presets.get(preset) if preset else None
    out: list[CheckResult] = []
    for c in checks:
        name = check_name(c)
        if c == "camera_online":
            ok = _all_live(samples)
            out.append(CheckResult(check=name, passed=ok,
                                   detail="video signal OK" if ok else "camera offline / no video"))
            continue
        assert not isinstance(c, str)
        if c.when is not None and active_windows is not None and c.when not in active_windows:
            out.append(CheckResult(check=name, passed=True, skipped=True,
                                   detail=f"not checked: only active during {c.when}"))
            continue
        if not _all_live(samples):  # never report "clear" for something we could not see
            out.append(CheckResult(check=name, passed=False, detail="cannot verify: no live video/detection"))
            continue
        if isinstance(c, ZoneEmpty):
            poly = cam.zones[c.zone_empty]
            peak = _peak_counts(samples, poly, view)
            if c.labels is not None:
                peak = {k: v for k, v in peak.items() if k in c.labels}
            motion_samples = sum(1 for s in samples
                                 if any(d.label == "motion" and in_zone(d, poly, view) for d in s.detections))
            if peak:
                what = ", ".join(_plural(n, k) for k, n in sorted(peak.items()))
                out.append(CheckResult(check=name, passed=False, detail=f"{what} detected in {c.zone_empty}"))
            elif c.labels is None and motion_samples >= SUSTAINED_MOTION_SAMPLES:
                out.append(CheckResult(check=name, passed=False,
                                       detail=f"sustained activity in {c.zone_empty} "
                                              f"({motion_samples}/{len(samples)} samples)"))
            else:
                out.append(CheckResult(check=name, passed=True, detail=f"{c.zone_empty} clear"))
        elif isinstance(c, MaxCount):
            m = c.max_count
            n = _peak_counts(samples, cam.zones[m.zone], view).get(m.label, 0)
            ok = n <= m.max
            out.append(CheckResult(check=name, passed=ok,
                                   detail=f"{_plural(n, m.label) if n else 'no ' + m.label + 's'} in {m.zone} "
                                          f"(allowed: {m.max})"))
        elif isinstance(c, SceneMatches):
            score = (scene_scores or {}).get(c.scene_matches)
            if score is None:
                out.append(CheckResult(check=name, passed=False,
                                       detail=f"no reference picture for {c.scene_matches} yet: "
                                              "capture one in the console"))
            else:
                ok = score <= c.max_change
                out.append(CheckResult(check=name, passed=ok,
                                       detail=f"{c.scene_matches}: {score:.0%} of the view differs from the "
                                              f"reference (limit {c.max_change:.0%})"
                                              + ("" if ok else ": check the scene")))
    return out
