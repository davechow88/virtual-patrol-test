"""Pure check logic (no I/O) so it is easy to test."""
from __future__ import annotations

from vpatrol.contracts import (
    CameraCfg,
    CameraState,
    Check,
    CheckResult,
    Detection,
    Point,
    Rect,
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


def evaluate(checks: list[Check], samples: list[CameraState], cam: CameraCfg,
             preset: str | None) -> list[CheckResult]:
    view = cam.ptz_presets.get(preset) if preset else None
    out: list[CheckResult] = []
    for c in checks:
        name = check_name(c)
        if c == "camera_online":
            ok = bool(samples) and all(s.online for s in samples)
            out.append(CheckResult(check=name, passed=ok,
                                   detail="video signal OK" if ok else "camera offline / no video"))
        elif isinstance(c, ZoneEmpty):
            poly = cam.zones.get(c.zone_empty)
            if not samples or not all(s.online for s in samples):
                out.append(CheckResult(check=name, passed=False,
                                       detail=f"cannot verify {c.zone_empty}: no live video/detection"))
                continue
            if poly is None:
                out.append(CheckResult(check=name, passed=False, detail=f"unknown zone {c.zone_empty}"))
                continue
            objects: dict[str, int] = {}
            for s in samples:
                seen: dict[str, int] = {}
                for d in s.detections:
                    if d.label != "motion" and in_zone(d, poly, view):
                        seen[d.label] = seen.get(d.label, 0) + 1
                for k, v in seen.items():
                    objects[k] = max(objects.get(k, 0), v)
            motion_samples = sum(1 for s in samples
                                 if any(d.label == "motion" and in_zone(d, poly, view) for d in s.detections))
            if objects:
                what = ", ".join(f"{n} {k}{'s' if n > 1 else ''}" for k, n in sorted(objects.items()))
                out.append(CheckResult(check=name, passed=False,
                                       detail=f"{what} detected in {c.zone_empty}"))
            elif motion_samples >= SUSTAINED_MOTION_SAMPLES:
                out.append(CheckResult(check=name, passed=False,
                                       detail=f"sustained activity in {c.zone_empty} "
                                              f"({motion_samples}/{len(samples)} samples)"))
            else:
                out.append(CheckResult(check=name, passed=True, detail=f"{c.zone_empty} clear"))
    return out
