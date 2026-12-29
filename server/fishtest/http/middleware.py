"""Define the Starlette and FastAPI middleware stack.

Preserve legacy fishtest behavior while keeping middleware ordering explicit and
testable.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from fishtest.api import PRIMARY_ONLY_WORKER_API_PATHS
from fishtest.http.cookie_session import (
    authenticated_user_from_data,
)

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send


def _external_base_url_from_request(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
    scheme = forwarded or request.url.scheme
    host = request.headers.get("host")
    if host:
        return f"{scheme}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


class ShutdownGuardMiddleware:
    """Return HTTP 503 when the app is shutting down."""

    def __init__(self, app: ASGIApp) -> None:
        """Store the downstream ASGI app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Short-circuit requests once shutdown has started."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        rundb = getattr(request.app.state, "rundb", None)
        if rundb is not None and getattr(rundb, "_shutdown", False):
            response = PlainTextResponse("", status_code=503)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _duration_from_request(request: Request) -> float:
    started_at = getattr(request.state, "request_started_at", None)
    if isinstance(started_at, (int, float)):
        return max(0.0, time.monotonic() - float(started_at))
    return 0.0


class RejectNonPrimaryWorkerApiMiddleware:
    """Return a stable worker-protocol error when misrouted to a secondary instance."""

    def __init__(self, app: ASGIApp) -> None:
        """Store the downstream ASGI app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Reject worker API calls on a non-primary instance with a stable error."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        path = request.url.path
        if path not in PRIMARY_ONLY_WORKER_API_PATHS:
            await self.app(scope, receive, send)
            return

        rundb = getattr(request.app.state, "rundb", None)
        if rundb is None:
            await self.app(scope, receive, send)
            return

        try:
            is_primary = bool(rundb.is_primary_instance())
        except AttributeError, RuntimeError, TypeError:
            is_primary = True

        if is_primary:
            await self.app(scope, receive, send)
            return

        response = JSONResponse(
            {
                "error": f"{path}: primary instance required",
                "duration": _duration_from_request(request),
            },
            status_code=503,
        )
        await response(scope, receive, send)


class AttachRequestStateMiddleware:
    """Attach DB handles to request.state and set base_url once."""

    def __init__(self, app: ASGIApp) -> None:
        """Store the downstream ASGI app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Attach app state handles to request.state and stamp base_url."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        # Used by centralized exception handlers (e.g., worker protocol duration).
        if getattr(request.state, "request_started_at", None) is None:
            request.state.request_started_at = time.monotonic()

        rundb = getattr(request.app.state, "rundb", None)
        if rundb is not None:
            request.state.rundb = rundb
            request.state.userdb = getattr(request.app.state, "userdb", None)
            request.state.actiondb = getattr(request.app.state, "actiondb", None)
            request.state.workerdb = getattr(request.app.state, "workerdb", None)

            if not getattr(rundb, "_base_url_set", True):
                rundb.base_url = _external_base_url_from_request(request)
                rundb._base_url_set = True  # noqa: SLF001

        await self.app(scope, receive, send)


class ClearInvalidSessionMiddleware:
    """Empty a session that is no longer valid.

    The session of a blocked, pending or removed user, or one from before the last
    password change, continues as an anonymous request, so a public page stays
    served and a login-only route meets its usual answer.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Store the downstream ASGI app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Check the user and the password of a logged-in session."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if path.startswith(("/api", "/static")):
            await self.app(scope, receive, send)
            return

        app = scope.get("app")
        userdb = getattr(getattr(app, "state", None), "userdb", None)
        if userdb is None:
            await self.app(scope, receive, send)
            return

        session_data = scope.get("session")
        if not isinstance(session_data, dict):
            await self.app(scope, receive, send)
            return

        username = authenticated_user_from_data(session_data)
        if not username:
            await self.app(scope, receive, send)
            return

        current = await run_in_threadpool(
            userdb.is_current_session,
            session_data,
            username,
        )
        if not current:
            session_data.clear()

        await self.app(scope, receive, send)
