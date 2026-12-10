"""Seam for a future AI model that describes what a snapshot shows (e.g. Claude vision or a local model).

Nothing is described yet: NullDescriber returns None. A real describer must decide where footage goes
(off-site API vs on-site model) before it is switched on.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol


class Describer(Protocol):
    def describe(self, snapshot: Path, context: str) -> str | None: ...


class NullDescriber:
    def describe(self, snapshot: Path, context: str) -> str | None:
        return None
