"""The FastAPI application: middleware, routers and the web UI."""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from metomail import __version__, mcp, smtp
from metomail.agents import TOKEN_PREFIX, bearer, route_scope
from metomail.api import accounts as accounts_api
from metomail.api import agents as agents_api
from metomail.api import auth as auth_api
from metomail.api import imports as imports_api
from metomail.api import mail as mail_api
from metomail.api import oauth as oauth_api
from metomail.api import settings as settings_api
from metomail.auth import SESSION_COOKIE
from metomail.context import AppContext
from metomail.notmuch import NotmuchError
from metomail.settings import Settings

log = logging.getLogger("metomail")

PUBLIC_API = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/setup"}
MCP_PATH = mcp.PATH
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; font-src 'self'; connect-src 'self'; "
    "frame-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'self'"
)


class _TooLarge(BaseException):
    # BaseException: FastAPI turns any Exception raised while it reads a body
    # into "400 error parsing the body", and this must reach BodyLimit.
    pass


class BodyLimit:
    """Refuse request bodies over a size, counted as they arrive (413).

    Nothing limited them: a 64 MB body to the unauthenticated login was read,
    parsed and hashed (robustness audit). Sending mail may carry 25 MB of
    attachments; everything else is small JSON.
    """

    DEFAULT = 2 * 1024 * 1024
    LIMITS = ((re.compile(r"^/api/accounts/[^/]+/send$"), smtp.MAX_REQUEST),)

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        limit = next((n for pattern, n in self.LIMITS if pattern.match(path)), self.DEFAULT)
        for name, value in scope.get("headers", []):
            if name == b"content-length" and value.isdigit() and int(value) > limit:
                await self._refuse(scope, receive, send)
                return
        received = 0
        started = False

        async def counting() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _TooLarge
            return message

        async def tracking(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting, tracking)
        except _TooLarge:
            if started:
                raise
            await self._refuse(scope, receive, send)
        except BaseExceptionGroup as group:
            # Middleware that runs the app in a task group (BaseHTTPMiddleware)
            # hands the signal back wrapped.
            if started or group.subgroup(_TooLarge) is None:
                raise
            await self._refuse(scope, receive, send)

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"detail": "The request is too large"}, status_code=413)
        await response(scope, receive, send)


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


def _secured(response: Response, path: str) -> Response:
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    headers.setdefault("Content-Security-Policy", CSP)
    if path.startswith("/api/") or path == MCP_PATH:
        headers.setdefault("Cache-Control", "no-store")
    return response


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

        # Agents: an access token, never the session cookie. A token proves the
        # request is meant (no CSRF token needed); what it may reach is the
        # list in metomail.agents and the scopes it was given.
        secret = bearer(request.headers.get("authorization"))
        if secret is not None and not secret.startswith(TOKEN_PREFIX):
            # Someone else's bearer token (a proxy's own, oauth2-proxy's JWT):
            # not for metomail, so the session decides, as without it.
            secret = None
        if path == MCP_PATH or (secret is not None and path.startswith("/api/")):
            origin = request.headers.get("origin") or ""
            if (
                origin
                and urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()
            ):
                return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
            agent = ctx.agents.verify(secret)
            if agent is None:
                return JSONResponse(
                    {"detail": "A valid agent token is required"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="metomail"'},
                )
            if path != MCP_PATH and not agent.allows("api"):
                log.info(
                    "Agent %r (%s): refused %s %s, the token is for MCP only",
                    agent.name,
                    agent.prefix,
                    request.method,
                    path,
                )
                return JSONResponse(
                    {
                        "detail": "This token is for MCP only: make one with "
                        "'Also the HTTP API' ticked in Settings -> Agents"
                    },
                    status_code=403,
                )
            if path != MCP_PATH:
                scope = route_scope(request.method, path)
                if scope is None:
                    log.warning(
                        "Agent %r (%s): refused %s %s",
                        agent.name,
                        agent.prefix,
                        request.method,
                        path,
                    )
                    return JSONResponse(
                        {"detail": "Agent tokens cannot use this endpoint"}, status_code=403
                    )
                if not agent.allows(scope):
                    log.info(
                        "Agent %r (%s): refused %s %s, the token lacks %s",
                        agent.name,
                        agent.prefix,
                        request.method,
                        path,
                        scope,
                    )
                    return JSONResponse(
                        {"detail": f"This token does not allow {scope}"}, status_code=403
                    )
            request.state.agent = agent
            if path != MCP_PATH and request.method not in SAFE_METHODS:
                log.info("Agent %r (%s): %s %s", agent.name, agent.prefix, request.method, path)
            return _secured(await call_next(request), path)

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

        return _secured(await call_next(request), path)

    app.add_middleware(BodyLimit)

    @app.exception_handler(ValueError)
    async def value_error(request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc) or "Invalid request"}, status_code=400)

    @app.exception_handler(NotmuchError)
    async def notmuch_error(request: Request, exc: NotmuchError) -> JSONResponse:
        log.warning("%s: %s", request.url.path, exc)
        return JSONResponse({"detail": f"The mail index gave no answer: {exc}"}, status_code=503)

    @app.get("/api/health")
    def health() -> dict[str, object]:
        return {"ok": True, "version": __version__}

    app.include_router(auth_api.router, prefix="/api")
    app.include_router(accounts_api.router, prefix="/api")
    app.include_router(mail_api.router, prefix="/api")
    app.include_router(oauth_api.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")
    app.include_router(agents_api.router, prefix="/api")
    app.include_router(imports_api.router, prefix="/api")
    app.include_router(mcp.router)

    frontend = settings.frontend_dir or _default_frontend()
    if frontend and (frontend / "index.html").is_file():
        root = frontend.resolve()
        if (root / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> Response:
            if path.startswith("api/") or path == MCP_PATH.lstrip("/"):
                return JSONResponse({"detail": "Not found"}, status_code=404)
            candidate = (root / path).resolve()
            if path and candidate.is_relative_to(root) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})

    else:
        # Without this line a non-Docker install answered "/" with
        # {"detail":"Not Found"} and said nothing (product audit).
        log.warning(
            "No web UI found%s; only the API is served. Build it with "
            "`cd frontend && npm ci && npm run build` and set METOMAIL_FRONTEND_DIR "
            "to frontend/dist.",
            f" in {frontend}" if frontend else "",
        )

    return app
