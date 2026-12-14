"""HTTP side of logins: /api/auth/*, /api/users/* and the guard that protects everything else."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from vpatrol.auth.service import COOKIE, AuthError, AuthService

PUBLIC = {"/", "/api/auth/state", "/api/auth/login", "/api/auth/setup"}
OPERATOR_POSTS = [re.compile(p) for p in (
    r"^/api/tours/[^/]+/run$", r"^/api/alerts/\d+/ack$", r"^/api/auth/logout$", r"^/api/auth/password$")]
SAFE = {"GET", "HEAD", "OPTIONS"}


def required_role(method: str, path: str) -> str:
    """Least privilege: reading is for any signed-in user; changing things is admin unless listed."""
    if path.startswith("/api/users"):
        return "admin"
    if method in SAFE or any(p.match(path) for p in OPERATOR_POSTS):
        return "operator"
    return "admin"


class Creds(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class SetupBody(Creds):
    code: str = Field(max_length=64)


class PasswordBody(BaseModel):
    current: str = Field(max_length=256)
    new: str = Field(max_length=256)


class NewUser(Creds):
    role: str = Field(max_length=16)


class NewPassword(BaseModel):
    password: str = Field(max_length=256)


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _fail(e: AuthError) -> JSONResponse:
    return JSONResponse({"detail": e.message}, e.status,
                        headers={"Retry-After": str(e.retry_after)} if e.retry_after else None)


def _set_cookie(auth: AuthService, resp: Response, token: str) -> None:
    resp.set_cookie(COOKIE, token, max_age=int(auth.session_s), httponly=True, samesite="strict",
                    secure=auth.secure_cookie, path="/")


def build_router(auth: AuthService) -> APIRouter:
    r = APIRouter()

    @r.get("/api/auth/state")
    def state() -> dict[str, bool]:
        return {"auth": True, "setup_needed": auth.needs_setup()}

    @r.post("/api/auth/setup")
    def setup(body: SetupBody, request: Request) -> Response:
        try:
            token, info = auth.setup(body.username, body.password, body.code, _ip(request))
        except AuthError as e:
            return _fail(e)
        resp = JSONResponse(info)
        _set_cookie(auth, resp, token)
        return resp

    @r.post("/api/auth/login")
    def login(body: Creds, request: Request) -> Response:
        try:
            token, info = auth.login(body.username, body.password, _ip(request))
        except AuthError as e:
            return _fail(e)
        resp = JSONResponse(info)
        _set_cookie(auth, resp, token)
        return resp

    @r.post("/api/auth/logout")
    def logout(request: Request) -> Response:
        auth.logout(request.state.session)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @r.get("/api/auth/me")
    def me(request: Request) -> dict[str, Any]:
        s = request.state.session
        return {"username": s["username"], "role": s["role"], "csrf": s["csrf"]}

    @r.post("/api/auth/password")
    def password(body: PasswordBody, request: Request) -> Response:
        try:
            auth.change_own_password(request.state.session, body.current, body.new, _ip(request))
        except AuthError as e:
            return _fail(e)
        return JSONResponse({"ok": True})

    @r.get("/api/users")
    def users() -> list[dict[str, Any]]:
        return [{"username": u["username"], "role": u["role"], "disabled": bool(u["disabled"]),
                 "created_at": u["created_at"]} for u in auth.store.list_users()]

    @r.post("/api/users")
    def add_user(body: NewUser, request: Request) -> Response:
        try:
            return JSONResponse(auth.create_user(request.state.session["username"], body.username,
                                                 body.password, body.role))
        except AuthError as e:
            return _fail(e)

    def _toggle(name: str, request: Request, disabled: bool) -> Response:
        try:
            auth.set_disabled(request.state.session["username"], name.lower(), disabled)
        except AuthError as e:
            return _fail(e)
        return JSONResponse({"ok": True})

    @r.post("/api/users/{name}/disable")
    def disable(name: str, request: Request) -> Response:
        return _toggle(name, request, True)

    @r.post("/api/users/{name}/enable")
    def enable(name: str, request: Request) -> Response:
        return _toggle(name, request, False)

    @r.post("/api/users/{name}/password")
    def reset_password(name: str, body: NewPassword, request: Request) -> Response:
        try:
            sess = request.state.session
            auth.reset_password(sess["username"], name.lower(), body.password,
                                keep_session=sess["token_hash"] if sess["username"] == name.lower() else None)
        except AuthError as e:
            return _fail(e)
        return JSONResponse({"ok": True})

    return r


def install(app: FastAPI, auth: AuthService) -> None:
    app.include_router(build_router(auth))

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        path = request.url.path
        if path in PUBLIC:
            resp = await call_next(request)
            resp.headers["Cache-Control"] = "no-store"
            return resp
        sess = await run_in_threadpool(auth.session_for, request.cookies.get(COOKIE))
        if sess is None:
            return JSONResponse({"detail": "login required"}, 401, headers={"Cache-Control": "no-store"})
        if required_role(request.method, path) == "admin" and sess["role"] != "admin":
            return JSONResponse({"detail": "admin only"}, 403, headers={"Cache-Control": "no-store"})
        if request.method not in SAFE:
            import hmac
            sent = request.headers.get("x-vp-csrf", "")
            if not hmac.compare_digest(sent.encode(), sess["csrf"].encode()):
                return JSONResponse({"detail": "missing or wrong CSRF token"}, 403,
                                    headers={"Cache-Control": "no-store"})
        request.state.session = sess
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        return resp
