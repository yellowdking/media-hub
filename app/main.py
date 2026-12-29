"""FastAPI application factory and lifespan manager for media-hub."""

import hashlib
import hmac
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.api import downloader, library, rss, wall
from app.container import build_container
from app.db.connection import Database
from app.settings import APP_VERSION, get_settings

WEB_DIR = Path(__file__).parent / "web"
_SENSITIVE_KEYS = frozenset(
    {"password", "api_key", "api_token", "token", "passkey", "rsskey", "sign", "auth_password"}
)
_AUTH_EXEMPT_PATHS = frozenset({"/api/library/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"})


def _redact_validation_value(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: ("***" if str(k).lower() in _SENSITIVE_KEYS else _redact_validation_value(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_validation_value(x) for x in obj]
    return obj


def _session_token(password: str) -> str:
    secret = hashlib.sha256(f"media-hub:{password}".encode("utf-8")).digest()
    return hmac.new(secret, password.encode("utf-8"), hashlib.sha256).hexdigest()


class _AuthLoginReq(BaseModel):
    password: str = ""


def create_app(*, db_path: Path | None = None, start_scheduler: bool = True) -> FastAPI:
    """Create and configure the Media Hub FastAPI application."""
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    resolved_db = db_path or settings.db_path
    data_dir = resolved_db.parent if db_path is not None else settings.data_dir
    db = Database(resolved_db)
    container = build_container(db, data_dir=data_dir)
    auth_pw = settings.auth_password
    expected_cookie = _session_token(auth_pw) if auth_pw else ""
    login_failures: dict[str, list[float]] = {}
    _LOGIN_WINDOW_SEC = 300.0
    _LOGIN_MAX_ATTEMPTS = 5

    def _client_ip(req: Request) -> str:
        fwd = req.headers.get("x-forwarded-for", "").split(",")[0].strip()
        return fwd or (req.client.host if req.client else "unknown")

    def _is_https(req: Request) -> bool:
        proto = req.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return req.url.scheme == "https" or proto == "https"

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if start_scheduler:
            container.scheduler.start()
        try:
            yield
        finally:
            if start_scheduler:
                await container.scheduler.stop()

    app = FastAPI(title="media-hub", version=APP_VERSION, lifespan=lifespan)
    app.state.container = container

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        sanitized = _redact_validation_value(exc.errors())
        return JSONResponse(status_code=422, content={"detail": sanitized})

    @app.middleware("http")
    async def _optional_auth_middleware(request: Request, call_next: Any) -> Any:
        path = request.url.path
        is_local_hook = (
            path == "/api/downloader/on-torrent-added"
            and not request.headers.get("x-forwarded-for", "").strip()
            and bool(request.client and request.client.host in ("127.0.0.1", "::1", "localhost", "testclient"))
        )
        is_protected_path = (
            (path.startswith("/api/") and path not in _AUTH_EXEMPT_PATHS and not is_local_hook)
            or path in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc")
        )
        if auth_pw and is_protected_path:
            cookie_tok = request.cookies.get("mh_session", "")
            bearer = ""
            auth_hdr = request.headers.get("Authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                bearer = auth_hdr[7:].strip()
            api_key = request.headers.get("X-API-Key", "").strip()
            authorized = (
                (cookie_tok and hmac.compare_digest(cookie_tok, expected_cookie))
                or (bearer and hmac.compare_digest(bearer, auth_pw))
                or (api_key and hmac.compare_digest(api_key, auth_pw))
            )
            if not authorized:
                return JSONResponse(status_code=401, content={"detail": "需要登录"})
        return await call_next(request)

    @app.get("/api/auth/status", tags=["auth"])
    async def auth_status(request: Request) -> dict[str, Any]:
        if not auth_pw:
            return {"auth_enabled": False, "authenticated": True, "version": APP_VERSION}
        tok = request.cookies.get("mh_session", "")
        ok = bool(tok and hmac.compare_digest(tok, expected_cookie))
        return {"auth_enabled": True, "authenticated": ok, "version": APP_VERSION}

    @app.post("/api/auth/login", tags=["auth"])
    async def auth_login(payload: _AuthLoginReq, request: Request) -> JSONResponse:
        if not auth_pw:
            return JSONResponse({"ok": True})
        ip = _client_ip(request)
        now = time.monotonic()
        recent = [ts for ts in login_failures.get(ip, []) if (now - ts) < _LOGIN_WINDOW_SEC]
        if len(recent) >= _LOGIN_MAX_ATTEMPTS:
            login_failures[ip] = recent
            raise HTTPException(status_code=429, detail="登录尝试过多，请稍后再试")
        if not payload.password or not hmac.compare_digest(payload.password, auth_pw):
            if len(login_failures) > 1000:
                login_failures.clear()
            recent.append(now)
            login_failures[ip] = recent
            raise HTTPException(status_code=401, detail="密码错误")
        login_failures.pop(ip, None)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            key="mh_session",
            value=expected_cookie,
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            max_age=30 * 86400,
        )
        return resp

    @app.post("/api/auth/logout", tags=["auth"])
    async def auth_logout() -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie("mh_session")
        return resp

    app.include_router(wall.router)
    app.include_router(rss.router)
    app.include_router(downloader.router)
    app.include_router(library.router)

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")
        _asset_ver_re = re.compile(r"(/static/(?:app\.css|favicon\.svg|js/[A-Za-z0-9_.-]+\.js))\?v=[^\"']+")
        _index_html = _asset_ver_re.sub(
            rf"\1?v={APP_VERSION}",
            (WEB_DIR / "index.html").read_text(encoding="utf-8"),
        )

        @app.get("/", include_in_schema=False)
        def serve_index() -> HTMLResponse:
            return HTMLResponse(_index_html, headers={"Cache-Control": "no-cache"})

        @app.get("/favicon.ico", include_in_schema=False)
        def serve_favicon() -> FileResponse:
            return FileResponse(WEB_DIR / "favicon.svg", media_type="image/svg+xml")

    return app
