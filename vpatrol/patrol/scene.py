"""Reference pictures for "expected state" checks (fire exit clear, shutter down, gate closed).

An operator captures the reference from the console when the scene is in its correct state.
Each patrol measures how much of the view now differs from it.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np

from vpatrol.contracts import Rect, ReferenceCfg, SiteCfg

SIZE = (160, 90)
PIXEL_DIFF = 35  # grey levels; ignores sensor noise and small lighting drift


def _crop(img: np.ndarray, r: Rect) -> np.ndarray:
    h, w = img.shape[:2]
    return img[int(r[1] * h):int(r[3] * h), int(r[0] * w):int(r[2] * w)]


def _prepare(frame: np.ndarray, view: Rect | None, roi: Rect) -> np.ndarray:
    img = _crop(frame, view) if view is not None else frame
    img = _crop(img, roi)
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    g = cv2.resize(g, SIZE, interpolation=cv2.INTER_AREA)
    g = cv2.GaussianBlur(g, (5, 5), 0)
    return cv2.equalizeHist(g)  # tolerate overall brightness changes


class References:
    def __init__(self, site: SiteCfg, folder: str | Path):
        self.site = site
        self.dir = Path(folder)
        self.is_physical: Callable[[str], bool] = lambda _c: False   # really-moving camera: preset = whole picture
        self.dir.mkdir(parents=True, exist_ok=True)

    def _cfg(self, name: str) -> ReferenceCfg:
        return self.site.references[name]

    def _view(self, ref: ReferenceCfg) -> Rect | None:
        if ref.preset and not self.is_physical(ref.camera):
            return self.site.camera(ref.camera).ptz_presets.get(ref.preset)
        return None

    def clear(self) -> None:
        """Forget every captured reference picture (lab reset)."""
        for p in self.dir.glob("*.png"):
            p.unlink(missing_ok=True)

    def path(self, name: str) -> Path:
        return self.dir / f"{name}.png"

    def capture(self, name: str, frame: np.ndarray) -> None:
        ref = self._cfg(name)
        cv2.imwrite(str(self.path(name)), _prepare(frame, self._view(ref), ref.roi))

    def captured_at(self, name: str) -> float | None:
        p = self.path(name)
        return p.stat().st_mtime if p.is_file() else None

    def score(self, name: str, frame: np.ndarray) -> float | None:
        """Fraction (0..1) of the reference area that differs now. None = no usable reference."""
        p = self.path(name)
        if not p.is_file():
            return None
        refimg = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
        if refimg is None or refimg.shape[::-1] != SIZE:
            return None
        ref = self._cfg(name)
        cur = _prepare(frame, self._view(ref), ref.roi)
        return float((cv2.absdiff(cur, refimg) > PIXEL_DIFF).mean())

    def status(self) -> list[dict[str, object]]:
        return [{"name": n, "camera": r.camera, "preset": r.preset, "description": r.description,
                 "captured_at": self.captured_at(n)} for n, r in self.site.references.items()]


