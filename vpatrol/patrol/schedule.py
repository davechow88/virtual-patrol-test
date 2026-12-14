"""Editing patrol timings from the console (timings only).

What can change: each window's start, end and days; each tour's interval (every_seconds) and which windows
it runs in. What cannot: adding or removing windows, tours, checkpoints, rules, cameras or zones. Those stay in
config/site.yaml.

Changes are saved in the database (the YAML file and the image are never touched), applied to the running
patrol at once, and re-applied on every start. "Restore config file values" drops them again.
"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vpatrol.contracts import DAYS, SiteCfg, Window
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

KEY = "schedule_overrides"
MIN_EVERY, MAX_EVERY = 30, 86400


class WindowEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: str = Field(max_length=5)
    end: str = Field(max_length=5)
    days: list[str] = Field(max_length=7)


class TourEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    every_seconds: int = Field(ge=10, le=MAX_EVERY)
    active: list[str] = Field(min_length=1, max_length=50)


class SchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    windows: dict[str, WindowEdit] = Field(default_factory=dict, max_length=50)
    tours: dict[str, TourEdit] = Field(default_factory=dict, max_length=50)


class ScheduleManager:
    def __init__(self, site: SiteCfg, store: Store, engine: PatrolEngine):
        self.site, self.store, self.engine = site, store, engine
        self.lock = threading.Lock()
        # the values in config/site.yaml, taken before any saved change is applied
        self.defaults = self._snapshot()

    # ---- state -------------------------------------------------------------------------------------
    def _snapshot(self) -> dict[str, Any]:
        return {"windows": {n: {"start": w.start, "end": w.end, "days": list(w.days)}
                            for n, w in self.site.windows.items()},
                "tours": {t.id: {"every_seconds": t.every_seconds, "active": list(t.active or [])}
                          for t in self.site.tours if t.active is not None}}

    def current(self) -> dict[str, Any]:
        return self._snapshot()

    def is_customised(self) -> bool:
        return self.store.get_setting(KEY) is not None

    # ---- validation ---------------------------------------------------------------------------------
    def normalise(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Check a patch against the live site; returns only what really changes. Raises ValueError."""
        try:
            patch = SchedulePatch.model_validate(raw)
        except ValidationError as e:
            first = e.errors()[0]
            raise ValueError(f"{'.'.join(str(x) for x in first['loc'])}: {first['msg']}") from None
        cur = self._snapshot()
        out: dict[str, Any] = {"windows": {}, "tours": {}}
        for name, w in patch.windows.items():
            if name not in self.site.windows:
                raise ValueError(f"unknown window {name!r} (windows cannot be added here)")
            days = [d for d in DAYS if d in {x.lower() for x in w.days}]
            if len(days) != len({x.lower() for x in w.days}) or not days:
                raise ValueError(f"window {name}: choose at least one day (mon..sun)")
            try:
                new = Window(start=w.start, end=w.end, days=days)  # type: ignore[arg-type]
            except ValidationError:
                raise ValueError(f"window {name}: times must be HH:MM (24h)") from None
            item = {"start": new.start, "end": new.end, "days": list(new.days)}
            if item != cur["windows"][name]:
                out["windows"][name] = item
        for tid, t in patch.tours.items():
            if tid not in cur["tours"]:
                raise ValueError(f"unknown or always-on tour {tid!r}")
            if len(set(t.active)) != len(t.active) or any(a not in self.site.windows for a in t.active):
                raise ValueError(f"tour {tid}: choose existing windows, each once")
            titem: dict[str, Any] = {"every_seconds": t.every_seconds, "active": list(t.active)}
            if t.every_seconds < MIN_EVERY and t.every_seconds != cur["tours"][tid]["every_seconds"]:
                raise ValueError(f"tour {tid}: every_seconds must be at least {MIN_EVERY}")
            if titem != cur["tours"][tid]:
                out["tours"][tid] = titem
        return out

    # ---- apply ----------------------------------------------------------------------------------------
    def _apply(self, changes: dict[str, Any]) -> None:
        for name, w in changes.get("windows", {}).items():
            self.site.windows[name] = Window(start=w["start"], end=w["end"], days=w["days"])
        for t in self.site.tours:
            c = changes.get("tours", {}).get(t.id)
            if c is None:
                continue
            t.active = list(c["active"])
            if c["every_seconds"] < t.every_seconds:   # a shorter interval takes effect at once
                due = self.engine.next_due.get(t.id)
                if due is not None:
                    self.engine.next_due[t.id] = min(due, time.time() + c["every_seconds"])
            t.every_seconds = c["every_seconds"]

    def update(self, actor: str, raw: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            changes = self.normalise(raw)
            if not changes["windows"] and not changes["tours"]:
                return {"changed": False}
            before = self._snapshot()
            saved = self.store.get_setting(KEY) or {"windows": {}, "tours": {}}
            merged = copy.deepcopy(saved)
            merged.setdefault("windows", {}).update(changes["windows"])
            for tid, item in changes["tours"].items():
                # save only what was really changed, so a later YAML change to the other setting is not shadowed
                part = {k: v for k, v in item.items() if v != before["tours"][tid][k]}
                merged.setdefault("tours", {}).setdefault(tid, {}).update(part)
            # saved and audited in one transaction, then applied: if either fails nothing has changed
            self.store.change_setting_audited(KEY, merged, actor, "schedule_changed", {
                "before": {k: {n: before[k][n] for n in changes[k]} for k in changes},
                "after": changes})
            self._apply(changes)
            return {"changed": True}

    def restore_defaults(self, actor: str) -> dict[str, Any]:
        with self.lock:
            had = self.store.get_setting(KEY) is not None
            before = self._snapshot()
            self.store.change_setting_audited(KEY, None, actor, "schedule_restored",
                                              {"was_customised": had, "before": before})
            self._apply(copy.deepcopy(self.defaults))
            return {"restored": True}

    def load_saved(self) -> None:
        """At start: re-apply what was saved. An entry that no longer fits the YAML (e.g. a window that was
        removed) is dropped on its own; the rest still applies. What was dropped is audited, and the saved
        value is rewritten without it so later saves are not poisoned by it."""
        import logging
        saved = self.store.get_setting(KEY)
        if not saved:
            return
        keep: dict[str, Any] = {"windows": {}, "tours": {}}
        full: dict[str, Any] = {"windows": {}, "tours": {}}   # saved items completed with the YAML values
        dropped: list[str] = []
        for kind in ("windows", "tours"):
            for name, item in (saved.get(kind) or {}).items() if isinstance(saved, dict) else []:
                try:
                    if kind == "tours" and isinstance(item, dict) and name in self.defaults["tours"]:
                        base = self.defaults["tours"][name]
                        item = {k: v for k, v in item.items() if k not in base or v != base[k]}   # drop no-ops
                        if not item:
                            continue
                        expanded = {**base, **item}
                    else:
                        expanded = item
                    self.normalise({kind: {name: expanded}})
                    keep[kind][name] = item
                    full[kind][name] = expanded
                except ValueError as e:
                    dropped.append(f"{kind}/{str(name)[:40]}")
                    logging.getLogger("schedule").error("saved schedule entry %s/%s ignored: %s", kind, name, e)
        changes = self.normalise(full)
        self._apply(changes)
        if dropped or keep != saved:
            self.store.change_setting_audited(KEY, keep if (keep["windows"] or keep["tours"]) else None,
                                              "system", "schedule_load_failed" if dropped else "schedule_loaded",
                                              {"dropped": dropped, "applied": {k: list(v) for k, v in changes.items()}})
        else:
            self.store.audit("system", "schedule_loaded", {"windows": list(changes["windows"]),
                                                           "tours": list(changes["tours"])})
