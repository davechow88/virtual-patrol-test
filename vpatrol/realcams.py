"""Which cameras are REAL (pulled from an actual camera) rather than simulated clips.

The camera bridge (deploy/cameras.sh) does the connecting and writes the names of the cameras it really started
into a small file on a volume the app can only read. The app never sees camera addresses, and a camera whose
address the bridge refused is not listed. (A listed camera can still show NO VIDEO if the camera is unreachable.)
"""
from __future__ import annotations

import os
from pathlib import Path

from vpatrol.contracts import SiteCfg

DEFAULT_STATE = "/state/real_cameras"


def real_camera_ids(site: SiteCfg, state_file: str | Path | None = None) -> list[str]:
    path = Path(state_file or os.environ.get("VP_BRIDGE_STATE") or DEFAULT_STATE)
    try:
        listed = set(path.read_text(errors="replace").split())
    except OSError:
        return []
    return [c.id for c in site.cameras if c.id in listed]
