"""Lab-mode endpoints (only mounted when VP_LAB_MODE=1; every one needs the X-Lab-Token header)."""
from __future__ import annotations

import hmac
import os
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from vpatrol.detection.scripted import ScriptedDetector
from vpatrol.lab import checks
from vpatrol.lab.scenarios import MAX_DURATION_S, MIN_DURATION_S, ScenarioRunner, ScenarioRunning
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.store.db import Store

MIN_TOKEN_LEN = 16


class LabConfigError(RuntimeError):
    pass


class LabContext:
    def __init__(self, token: str, scenarios: ScenarioRunner):
        self._token = token
        self.scenarios = scenarios
        self.mutex = threading.Lock()   # reset holds it; scenario starts and clock changes wait for it

    def token_ok(self, supplied: str | None) -> bool:
        return supplied is not None and hmac.compare_digest(supplied.encode(), self._token.encode())

    def require(self, x_lab_token: str | None = Header(default=None)) -> None:
        if not self.token_ok(x_lab_token):
            raise HTTPException(401, "lab token required")  # same answer for missing and wrong


def lab_enabled() -> bool:
    return os.environ.get("VP_LAB_MODE") == "1"


def context_from_env(scenarios: ScenarioRunner) -> LabContext:
    """Refuses to start lab mode without a usable token. The token is never echoed."""
    token = os.environ.get("VP_LAB_TOKEN", "")
    if len(token) < MIN_TOKEN_LEN:
        raise LabConfigError(f"lab mode needs VP_LAB_TOKEN (at least {MIN_TOKEN_LEN} characters)")
    return LabContext(token, scenarios)


class StartBody(BaseModel):
    duration_s: float | None = Field(default=None, ge=MIN_DURATION_S, le=MAX_DURATION_S)


def seed_references(engine: PatrolEngine, det: ScriptedDetector) -> None:
    """The lab's starting state has every reference picture captured (from the still pictures), so a fresh lab
    shows no unrelated "no reference picture" exception. Not audited: it is part of the starting state."""
    for name, ref in engine.site.references.items():
        engine.refs.capture(name, det.still(ref.camera))


def build_router(ctx: LabContext, store: Store, engine: PatrolEngine, snap_dir: Path,
                 det: ScriptedDetector) -> APIRouter:
    seed_references(engine, det)
    router = APIRouter(prefix="/api/lab", dependencies=[Depends(ctx.require)])

    @router.get("/scenarios")
    def list_scenarios() -> dict[str, object]:
        return {"scenarios": ctx.scenarios.listing(), "running": ctx.scenarios.running()}

    @router.post("/scenarios/{name}")
    async def start_scenario(name: str, request: Request) -> dict[str, object]:
        # the body is read here (not by FastAPI) so the token check always answers first
        raw = await request.body()
        duration = None
        if raw.strip():
            try:
                duration = StartBody.model_validate_json(raw).duration_s
            except ValidationError:
                raise HTTPException(422, "body must be JSON like {\"duration_s\": 60}") from None
        return await run_in_threadpool(_start, name, duration)

    def _start(name: str, duration: float | None) -> dict[str, object]:
        try:
            with ctx.mutex:
                return ctx.scenarios.start(name, duration)
        except KeyError:
            raise HTTPException(404, "unknown scenario") from None
        except ScenarioRunning as e:
            raise HTTPException(409, f"scenario {e.name!r} is already running; start 'clear' to stop it") from None
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    @router.post("/reset")
    def reset() -> dict[str, object]:
        t0 = time.monotonic()
        with ctx.mutex, engine.paused():
            ctx.scenarios.forget()
            engine.clock.simulate(None)
            store.reset()
            for p in snap_dir.iterdir():
                if p.is_file():
                    p.unlink(missing_ok=True)
            engine.refs.clear()
            seed_references(engine, det)
            store.audit("lab", "lab_reset", {})
            store.audit("lab", "lab_started", {"after_reset": True})
        return {"ok": True, "took_s": round(time.monotonic() - t0, 2)}

    @router.get("/checks")
    def get_checks() -> dict[str, object]:
        return checks.compute(store, ctx.scenarios.scenarios)

    return router
