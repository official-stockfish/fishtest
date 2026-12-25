"""Bridge FastAPI requests to the legacy fishtest HTTP surface.

Provide request shims, session-commit helpers, and shared template-context
wiring for the UI and API layers.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from functools import cached_property
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, Protocol, cast

from fastapi import HTTPException
from starlette.requests import Request

from fishtest.http.cookie_session import (
    SESSION_STAMP_KEY,
    CookieSession,
    authenticated_user,
    authenticated_user_from_data,
    is_https,
    mark_session_force_clear,
    mark_session_max_age,
    password_stamp,
)
from fishtest.http.csrf import csrf_or_403
from fishtest.http.dependencies import (
    DependencyNotInitializedError,
    get_actiondb,
    get_rundb,
    get_userdb,
)
from fishtest.http.jinja import static_url
from fishtest.http.open_graph import default_open_graph
from fishtest.http.settings import (
    API_BODY_MAX_BYTES,
    API_TOKEN_BURST,
    API_TOKEN_RATE_PER_SECOND,
    SESSION_REMEMBER_ME_MAX_AGE_SECONDS,
)
from fishtest.http.ui_cookies import read_ui_cookies

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from starlette.responses import Response


class _SessionFlags(Protocol):
    remember: bool
    forget: bool
    remember_max_age: int | None


class _SessionUser(_SessionFlags, Protocol):
    @property
    def raw_request(self) -> Request | None: ...

    @property
    def session(self) -> CookieSession | dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class SessionCommitFlags:
    """Container for session persistence flags."""

    remember: bool
    forget: bool
    remember_max_age: int | None = None


class ApiRequestShim:
    """Minimal request shim to keep the API port mechanical."""

    def __init__(
        self,
        request: Request,
        *,
        raw_body: bytes = b"",
        matchdict: dict[str, str] | None = None,
    ) -> None:
        """Initialize the request shim with parsed request metadata."""
        self._request = request
        self.raw_body = raw_body
        self.matchdict = matchdict or {}
        self.params = request.query_params
        self.headers = request.headers
        self.cookies = request.cookies
        self.url = request.url
        self.scheme = request.url.scheme
        self.host = request.headers.get("host") or request.url.netloc
        self.host_url = str(request.base_url).rstrip("/")
        self.remote_addr = request.client.host if request.client else None
        self.response = SimpleNamespace(headers={})
        # Seconds until the user's API token may make a request.
        self.token_retry_after = 0.0
        # The scope of the request's API token, once `api_token_user` reads it.
        self.token_scope: str | None = None

        try:
            self.rundb = get_rundb(request)
        except DependencyNotInitializedError:
            self.rundb = None
        try:
            self.userdb = get_userdb(request)
        except DependencyNotInitializedError:
            self.userdb = None
        try:
            self.actiondb = get_actiondb(request)
        except DependencyNotInitializedError:
            self.actiondb = None

    @cached_property
    def session_userid(self) -> str | None:
        """Return the active user of the session, if any.

        A session is checked against the user record here because the middleware
        that ends a stale session skips /api. Reads the session without touching
        its contents.
        """
        session = self._request.scope.get("session")
        user = authenticated_user_from_data(session) if session else None
        if (
            user
            and self.userdb is not None
            and self.userdb.is_current_session(session, user)
        ):
            return user
        return None

    @cached_property
    def api_token_user(self) -> str | None:
        """Return the active user of the request's API token, if any.

        Sets `token_scope` to the token's scope. A user past the API token rate
        limit gets None, and `token_retry_after` the seconds until a request is
        free.
        """
        token = bearer_token(self.headers)
        if token is None or self.userdb is None:
            return None
        grant = self.userdb.api_token_grant(token)
        if grant is None:
            return None
        self.token_scope = grant.scope
        self.token_retry_after = api_token_rate_limit.wait(grant.username)
        return None if self.token_retry_after else grant.username


logger = logging.getLogger(__name__)


class ApiTokenRateLimit:
    """Bound the requests each user makes with an API token.

    A token bucket per user: `rate` requests a second on average, `burst` at
    once. The counts live in the process, so each server instance keeps its own.
    A user who reaches the limit is logged at most once a minute.
    """

    _LOG_INTERVAL_S: Final = 60.0

    def __init__(
        self,
        rate: float,
        burst: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start every user with a full burst."""
        self._rate = rate
        self._burst = float(burst)
        self._clock = clock
        self._lock = threading.Lock()
        # username -> (allowance, time of the last request, time of the last log)
        self._users: dict[str, tuple[float, float, float]] = {}

    def wait(self, username: str) -> float:
        """Spend one request of the user, or return the seconds until one is free."""
        with self._lock:
            now = self._clock()
            allowance, last, logged = self._users.get(
                username,
                (self._burst, now, -math.inf),
            )
            allowance = min(self._burst, allowance + (now - last) * self._rate)
            if allowance >= 1:
                self._users[username] = (allowance - 1, now, logged)
                return 0.0
            if now - logged >= self._LOG_INTERVAL_S:
                logger.warning("API token rate limit reached for user: %s", username)
                logged = now
            self._users[username] = (allowance, now, logged)
            return (1 - allowance) / self._rate

    def clear(self) -> None:
        """Forget every user's count."""
        with self._lock:
            self._users.clear()


api_token_rate_limit = ApiTokenRateLimit(API_TOKEN_RATE_PER_SECOND, API_TOKEN_BURST)


def bearer_token(headers: Mapping[str, str]) -> str | None:
    """Return the token an `Authorization: Bearer` header carries, or None.

    The scheme is case-insensitive (RFC 9110, section 11.1). A token in the
    query string is not read.
    """
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


async def read_body(request: Request, limit: int) -> bytes:
    """Return the request body, or answer 413 once it is longer than `limit`.

    The check runs on the declared length and then on each chunk, so a client
    makes the instance hold no more than `limit` bytes.
    """
    refused = HTTPException(
        status_code=413,
        detail={"error": f"{request.url.path}: request body exceeds {limit} bytes"},
    )
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        raise refused
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise refused
        chunks.append(chunk)
    return b"".join(chunks)


async def get_request_shim(
    request: Request,
    matchdict: dict[str, str] | None = None,
    *,
    max_body: int = API_BODY_MAX_BYTES,
) -> ApiRequestShim:
    """Dependency that builds the API request shim, its body at most `max_body`."""
    return ApiRequestShim(
        request,
        raw_body=await read_body(request, max_body),
        matchdict=matchdict,
    )


def commit_session_flags(
    request: Request,
    session: CookieSession,
    response: Response,
    *,
    flags: SessionCommitFlags,
) -> Response:
    """Apply session persistence flags for the middleware."""
    if flags.forget:
        session.invalidate()
        mark_session_force_clear(request)
        return response

    if flags.remember:
        max_age = (
            flags.remember_max_age
            if flags.remember_max_age is not None
            else SESSION_REMEMBER_ME_MAX_AGE_SECONDS
        )
        mark_session_max_age(request, max_age)
        request.scope["session_secure"] = is_https(request)
    return response


def commit_session_response(
    request: Request,
    session: CookieSession,
    shim: _SessionFlags,
    response: Response,
) -> Response:
    """Commit or clear the session cookie based on shim flags."""
    remember_flag = getattr(shim, "remember", False)
    forget_flag = getattr(shim, "forget", False)
    remember_max_age = getattr(shim, "remember_max_age", None)
    if not remember_flag:
        remember_flag = getattr(shim, "_remember", False)
    if not forget_flag:
        forget_flag = getattr(shim, "_forget", False)
    return commit_session_flags(
        request,
        session,
        response,
        flags=SessionCommitFlags(
            remember=bool(remember_flag),
            forget=bool(forget_flag),
            remember_max_age=remember_max_age,
        ),
    )


def _resolve_session_data(session: object) -> dict[str, object] | None:
    if isinstance(session, CookieSession):
        return session.data
    if isinstance(session, dict):
        return cast("dict[str, object]", session)
    data = getattr(session, "data", None)
    if isinstance(data, dict):
        return cast("dict[str, object]", data)
    return None


def _invalidate_session(session: object) -> None:
    if isinstance(session, CookieSession):
        session.invalidate()
        return
    if isinstance(session, dict):
        session.clear()
        return
    invalidate = getattr(session, "invalidate", None)
    if callable(invalidate):
        invalidate()


def _resolve_raw_request(request: object) -> Request | None:
    if isinstance(request, Request):
        return request
    raw_request = getattr(request, "raw_request", None)
    if raw_request is None:
        raw_request = getattr(request, "_request", None)
    return raw_request


def remember(
    request: _SessionUser,
    username: str,
    max_age: int | None = None,
    *,
    password: str | None = None,
) -> list[tuple[str, str]]:
    """Remember a user in the session and mark the cookie for persistence.

    The password stamps the session, which ends when the password changes.
    """
    session_data = _resolve_session_data(request.session)
    if session_data is not None:
        session_data["user"] = username
        if password is None:
            session_data.pop(SESSION_STAMP_KEY, None)
        else:
            session_data[SESSION_STAMP_KEY] = password_stamp(
                username,
                password,
            )
        if max_age is None:
            session_data.pop("remember_max_age", None)
        else:
            session_data["remember_max_age"] = max_age
    request.remember = max_age is not None
    request.remember_max_age = max_age
    raw_request = _resolve_raw_request(request)
    if max_age is not None and raw_request is not None:
        mark_session_max_age(raw_request, max_age)
    return []


def forget(request: _SessionUser) -> list[tuple[str, str]]:
    """Forget the current user and mark the session to clear the cookie."""
    _invalidate_session(request.session)
    request.forget = True
    raw_request = _resolve_raw_request(request)
    if raw_request is not None:
        mark_session_force_clear(raw_request)
    return []


def build_template_context(
    request: Request,
    session: CookieSession,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build the shared template context (includes `request`)."""

    def _pop_flash_list(queue: str | None = None) -> list[str]:
        return session.pop_flash(queue)

    user = authenticated_user(session)
    pending_users_count = 0
    try:
        if user:
            pending_users_count = len(get_userdb(request).get_pending())
    except DependencyNotInitializedError:
        pending_users_count = 0

    base_context: dict[str, object] = {
        "csrf_token": session.get_csrf_token(),
        "current_user": {"username": user} if user else None,
        "flash": {
            "error": _pop_flash_list("error"),
            "warning": _pop_flash_list("warning"),
            "info": _pop_flash_list(),
        },
        "open_graph": default_open_graph(str(request.url)),
        "pending_users_count": pending_users_count,
        "static_url": static_url,
        "theme_color": None,
        "theme": read_ui_cookies(request).get("theme", ""),
        "urls": {
            "home": "/",
            "login": "/login",
            "logout": "/logout",
            "signup": "/signup",
            "user_profile": "/user",
            "tests": "/tests",
            "tests_finished": "/tests/finished",
            "tests_run": "/tests/run",
            "tests_user_prefix": "/tests/user/",
            "tests_machines": "/tests/machines",
            "nn_upload": "/upload",
            "nns": "/nns",
            "contributors": "/contributors",
            "contributors_monthly": "/contributors/monthly",
            "actions": "/actions",
            "user_management": "/user_management",
            "workers_blocked": "/workers/show",
            "sprt_calc": "/sprt_calc",
            "rate_limits": "/rate_limits",
            "api_rate_limit": "/api/rate_limit",
        },
    }

    context: dict[str, object] = {
        "request": request,
        **base_context,
    }
    if extra:
        context.update(extra)
    return context


__all__ = [
    "ApiRequestShim",
    "SessionCommitFlags",
    "build_template_context",
    "commit_session_flags",
    "commit_session_response",
    "csrf_or_403",
    "forget",
    "get_request_shim",
    "remember",
]
