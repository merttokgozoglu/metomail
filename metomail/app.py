"""The FastAPI application: middleware, routers and the web UI."""

from __future__ import annotations

import hmac
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from metomail import __version__
from metomail.api import accounts as accounts_api
from metomail.api import auth as auth_api
from metomail.api import mail as mail_api
from metomail.api import settings as settings_api
from metomail.auth import SESSION_COOKIE
from metomail.context import AppContext
from metomail.settings import Settings

log = logging.getLogger("metomail")

PUBLIC_API = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/setup"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; font-src 'self'; connect-src 'self'; "
    "frame-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'self'"
)


def _default_frontend() -> Path | None:
    here = Path(__file__).resolve().parent
    for candidate in (here / "web", here.parent / "frontend" / "dist"):
        if (candidate / "index.html").is_file():
            return candidate
    return None


def _host_only(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def create_app(settings: Settings | None = None, start_sync: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    ctx = AppContext(settings, start_sync=start_sync)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ctx.start()
        token = ctx.auth.setup_token() if settings.auth_enabled else None
        if token:
            log.warning(
                "\n\n  metomail is not set up yet. Open the web UI and enter this setup "
                "code to choose your password:\n\n      %s\n",
                token,
            )
        if not settings.auth_enabled:
            log.warning(
                "Authentication is disabled (METOMAIL_AUTH=false). Only loopback "
                "host names are accepted."
            )
        yield
        ctx.stop()

    app = FastAPI(
        title="metomail",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.ctx = ctx

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        host = _host_only(request.headers.get("host", ""))

        # With authentication off, a DNS-rebinding page could otherwise read
        # mail through the browser of someone running metomail on loopback.
        if not settings.auth_enabled and host not in LOOPBACK_HOSTS:
            return JSONResponse({"detail": "Host not allowed"}, status_code=421)

        if path.startswith("/api/") and request.method not in SAFE_METHODS:
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if origin:
                netloc = urlsplit(origin).netloc.lower()
                if settings.auth_enabled:
                    # Proxies often drop the port from Host; the CSRF token
                    # below is the real check here.
                    same = _host_only(netloc) == host
                else:
                    # No token without auth: any other localhost port is
                    # another site and must not be able to send mail.
                    same = netloc == request.headers.get("host", "").lower()
                if not same:
                    return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
            if not origin and not settings.auth_enabled:
                return JSONResponse({"detail": "Missing Origin header"}, status_code=403)

        if settings.auth_enabled and path.startswith("/api/") and path not in PUBLIC_API:
            session = ctx.auth.get_session(request.cookies.get(SESSION_COOKIE))
            if session is None:
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
            if request.method not in SAFE_METHODS:
                sent = request.headers.get("x-csrf-token", "")
                if not sent or not hmac.compare_digest(sent, session.csrf_token):
                    return JSONResponse(
                        {"detail": "CSRF token missing or invalid"}, status_code=403
                    )

        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        headers.setdefault("Content-Security-Policy", CSP)
        if path.startswith("/api/"):
            headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(ValueError)
    async def value_error(request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc) or "Invalid request"}, status_code=400)

    @app.get("/api/health")
    def health() -> dict[str, object]:
        return {"ok": True, "version": __version__}

    app.include_router(auth_api.router, prefix="/api")
    app.include_router(accounts_api.router, prefix="/api")
    app.include_router(mail_api.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")

    frontend = settings.frontend_dir or _default_frontend()
    if frontend and (frontend / "index.html").is_file():
        root = frontend.resolve()
        if (root / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> Response:
            if path.startswith("api/"):
                return JSONResponse({"detail": "Not found"}, status_code=404)
            candidate = (root / path).resolve()
            if path and candidate.is_relative_to(root) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})

    return app
