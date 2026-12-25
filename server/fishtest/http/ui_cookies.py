"""Shared helpers for non-auth UI cookies.

These helpers keep the browser-readable cookie contract in one place while
preserving the existing raw ``Set-Cookie`` append behavior used by the UI.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableSequence
from typing import TYPE_CHECKING, Any, Final, Protocol, cast
from urllib.parse import quote, unquote

from fishtest.http.session_middleware import _is_https_scope

if TYPE_CHECKING:
    from starlette.requests import Request

ACTIVE_RUN_FILTERS_COOKIE_NAME: Final[str] = "active_run_filters"
ACTIVE_RUN_FILTERS_PANEL_COOKIE_NAME: Final[str] = "active_run_filters_panel"
CONTRIBUTORS_FINDME_COOKIE_NAME: Final[str] = "contributors_findme"
LIVE_ELO_MODE_COOKIE_NAME: Final[str] = "live_elo_mode"
LOGIN_REMEMBER_ME_COOKIE_NAME: Final[str] = "login_remember_me"
MACHINES_MY_WORKERS_COOKIE_NAME: Final[str] = "machines_my_workers"
MACHINES_ORDER_COOKIE_NAME: Final[str] = "machines_order"
MACHINES_PAGE_COOKIE_NAME: Final[str] = "machines_page"
MACHINES_QUERY_COOKIE_NAME: Final[str] = "machines_q"
MACHINES_SORT_COOKIE_NAME: Final[str] = "machines_sort"
MACHINES_STATE_COOKIE_NAME: Final[str] = "machines_state"
MASTER_ONLY_COOKIE_NAME: Final[str] = "master_only"
SPSA_PERCENTAGE_COOKIE_NAME: Final[str] = "spsa_percentage"
TASKS_ORDER_COOKIE_NAME: Final[str] = "tasks_order"
TASKS_QUERY_COOKIE_NAME: Final[str] = "tasks_q"
TASKS_SORT_COOKIE_NAME: Final[str] = "tasks_sort"
TASKS_STATE_COOKIE_NAME: Final[str] = "tasks_state"
TASKS_VIEW_COOKIE_NAME: Final[str] = "tasks_view"
THEME_COOKIE_NAME: Final[str] = "theme"

# Starts the names on HTTPS. A browser takes such a cookie from this host only.
HOST_ONLY_COOKIE_PREFIX: Final[str] = "__Host-"
UI_COOKIE_PATH: Final[str] = "/"
UI_COOKIE_SAMESITE: Final[str] = "Lax"

_COOKIE_TRUE_VALUES = frozenset({"1", "true", "on", "yes"})
_TOGGLE_COOKIE_VALUES = frozenset({"Hide", "Show"})


class _CookieReader(Protocol):
    @property
    def cookies(self) -> Mapping[str, Any]: ...


class _CookieWriter(_CookieReader, Protocol):
    @property
    def raw_request(self) -> Request: ...

    @property
    def response_headerlist(self) -> MutableSequence[tuple[str, str]]: ...


def _cookie_source(source: _CookieReader | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(source, Mapping):
        return cast("Mapping[str, Any]", source)
    return source.cookies


def read_ui_cookies(request: Request) -> dict[str, str]:
    """Return the cookies of the request's scheme by their unprefixed names."""
    prefix = HOST_ONLY_COOKIE_PREFIX if _is_https_scope(request.scope) else ""
    return {
        name.removeprefix(prefix): value
        for name, value in request.cookies.items()
        if name.startswith(prefix)
    }


def build_ui_cookie_header(
    name: str,
    value: str,
    *,
    max_age_seconds: int,
    secure: bool,
) -> str:
    """Return the raw Set-Cookie value for a browser-readable UI cookie."""
    encoded_value = quote(str(value), safe="")
    header = (
        f"{name}={encoded_value}; path={UI_COOKIE_PATH}; "
        f"max-age={max_age_seconds}; SameSite={UI_COOKIE_SAMESITE}"
    )
    return f"{HOST_ONLY_COOKIE_PREFIX}{header}; Secure" if secure else header


def append_ui_cookie(
    request: _CookieWriter,
    name: str,
    value: str,
    *,
    max_age_seconds: int,
) -> None:
    """Append a UI cookie header without collapsing duplicate Set-Cookie lines."""
    # Preserve duplicate Set-Cookie headers so UI-state cookies can coexist
    # with the signed session cookie on the same response.
    request.response_headerlist.append(
        (
            "Set-Cookie",
            build_ui_cookie_header(
                name,
                value,
                max_age_seconds=max_age_seconds,
                secure=_is_https_scope(request.raw_request.scope),
            ),
        ),
    )


def read_cookie_text(
    source: _CookieReader | Mapping[str, Any],
    name: str,
    default: str = "",
) -> str:
    """Read and URL-decode a cookie value as normalized text."""
    raw_value = _cookie_source(source).get(name, default)
    return unquote(str(raw_value)).strip()


def read_cookie_bool(
    source: _CookieReader | Mapping[str, Any],
    name: str,
    *,
    default: bool = False,
) -> bool:
    """Interpret a browser-readable cookie as a conventional truthy flag."""
    raw_value = read_cookie_text(source, name)
    if not raw_value:
        return default
    return raw_value.lower() in _COOKIE_TRUE_VALUES


def read_cookie_toggle_state(
    source: _CookieReader | Mapping[str, Any],
    name: str,
    *,
    default: str = "Show",
) -> str:
    """Return a validated Show or Hide toggle cookie value."""
    raw_value = read_cookie_text(source, name)
    return raw_value if raw_value in _TOGGLE_COOKIE_VALUES else default
