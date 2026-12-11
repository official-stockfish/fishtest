"""Parse runtime settings for the FastAPI server.

Centralize environment parsing, shared UI constants, and derived runtime flags.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path

# Threadpool and scheduling-throttle constants.
#
# THREADPOOL_TOKENS: AnyIO threadpool size (tokens) for all blocking work.
# TASK_SEMAPHORE_SIZE: Max concurrent /api/request_task calls admitted.
# Invariant: TASK_SEMAPHORE_SIZE << THREADPOOL_TOKENS to avoid starving
# /api/beat and /api/update_task during reconnection bursts.
# Details: docs/threading-model.md (section: "Task scheduling throttle").
# MCP_CALLS_MAX: Max concurrent MCP tool calls an instance serves, each holding
# one token while it reads MongoDB.
# Invariant: MCP_CALLS_MAX << THREADPOOL_TOKENS, so tool calls cannot starve
# the pages and API routes the same instance serves.
# Details: docs/threading-model.md (section: "MCP tool-call cap").

THREADPOOL_TOKENS: int = 200
TASK_SEMAPHORE_SIZE: int = 5
MCP_CALLS_MAX: int = 8

# htmx polling intervals (seconds), used via Jinja2 global `poll`.
POLL_MACHINES_HOMEPAGE_S: int = 60
POLL_TESTS_RUN_TABLES_S: int = 20
POLL_TESTS_VIEW_DETAIL_S: int = 15
POLL_TESTS_STATS_S: int = 15
POLL_TASKS_DETAIL_S: int = 60
POLL_LIVE_ELO_S: int = 10
POLL_RATE_LIMITS_GITHUB_S: int = 10
POLL_RATE_LIMITS_SERVER_S: int = 60
POLL_PENDING_USERS_NAV_S: int = 10

# htmx UI timing defaults.
# Keep this generic so multiple pages can share one debounce baseline.
HTMX_INPUT_CHANGED_DELAY_MS: int = 350

# Shared cookie and session policy for the UI and HTTP boundary.
# Keep session cookie values below the practical 4 KB browser limit, leaving
# room for the cookie name and attributes.
SESSION_COOKIE_VALUE_MAX_BYTES: int = 3800
SESSION_REMEMBER_ME_MAX_AGE_SECONDS: int = 60 * 60 * 24 * 400
UI_STATE_COOKIE_MAX_AGE_SECONDS: int = 60 * 60 * 24 * 400

# Runs created longer ago than this are login-only.
# Details: docs/ui-reference.md (section: "Anonymous access").
ANONYMOUS_RUN_MAX_AGE_DAYS: int = 30

# Anonymous requests for a default list page share one read for this long.
# Details: docs/ui-reference.md (section: "Anonymous access").
ANONYMOUS_LIST_TTL_S: int = 5

# The lifetimes a user chooses from when creating an API token.
# Details: docs/api-reference.md (section: "API tokens").
API_TOKEN_LIFETIMES_DAYS: tuple[int, ...] = (30, 90, 365)
API_TOKEN_DEFAULT_LIFETIME_DAYS: int = 90

# Requests that need a login and carry a user's API token, per server instance:
# the average rate a second and the burst.
# Details: docs/api-reference.md (section: "API tokens").
API_TOKEN_RATE_PER_SECOND: float = 2.0
API_TOKEN_BURST: int = 20

# The longest body an API request may send, and a PGN upload's: a task's games,
# gzipped and base64-encoded. A longer body answers 413 before the rest is read.
# Details: docs/api-reference.md (section: "Request body").
API_BODY_MAX_BYTES: int = 1024 * 1024
API_PGN_BODY_MAX_BYTES: int = 16 * 1024 * 1024

# Failed password checks of one account from one client address, per server
# instance: the burst, and the seconds each takes to come back. Past the burst a
# login or worker request is refused before its password is compared.
# Details: docs/ui-reference.md (section: "Login flow").
FAILED_LOGIN_BURST: int = 20
FAILED_LOGIN_REFILL_S: int = 300

# Template and UI view defaults.
WORKERS_PAGE_SIZE: int = 25
WORKERS_MAX_ALL: int = 5000
USER_MANAGEMENT_PAGE_SIZE: int = 25
USER_MANAGEMENT_MAX_ALL: int = 5000
TASKS_PAGE_SIZE: int = 25
TASKS_MAX_ALL: int = 5000
NNS_PAGE_SIZE: int = 25
NNS_MAX_ALL: int = 5000
ACTIONS_PAGE_SIZE: int = 25
CONTRIBUTORS_PAGE_SIZE: int = 100
CONTRIBUTORS_MAX_ALL: int = 5000
MACHINES_PAGE_SIZE: int = 500
FINISHED_FILTER_MAX_COUNT_AUTH: int = 10000
FINISHED_FILTER_MAX_COUNT_ANON: int = 1000

# Request/form limits for legacy sync UI handlers.
UI_HTTP_TIMEOUT_SECONDS: float = 15.0
UI_FORM_MAX_FILES: int = 2
UI_FORM_MAX_FIELDS: int = 200
# The largest form field held in memory; an uploaded file goes to disk instead.
UI_FORM_MAX_PART_SIZE_BYTES: int = 1024 * 1024
# The longest body a page form may send, and the net upload's: the net, below
# NETWORK_SIZE_MAX, and the form around it. A longer body answers 413, and a
# chunked one, of no declared length, 411, before the form is read.
UI_FORM_BODY_MAX_BYTES: int = 1024 * 1024
UI_UPLOAD_BODY_MAX_BYTES: int = 201 * 1000 * 1000


def env_int(name: str, *, default: int) -> int:
    """Parse an environment variable as an integer, with a fallback default."""
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def default_static_dir() -> Path:
    """Return the default static directory path for `/static` mounting."""
    env_value = os.environ.get("FISHTEST_STATIC_DIR", "").strip()
    if env_value:
        return Path(env_value).expanduser()

    # Package-relative resolution works for both source checkouts and wheels.
    return Path(__file__).resolve().parents[1] / "static"


@dataclass(frozen=True, slots=True)
class Secret:
    """Name a secret's systemd credential and its environment variable."""

    credential: str
    variable: str


# Details: docs/deployment.md (section: "Secrets").
AUTHENTICATION_SECRET = Secret(
    "fishtest.authentication-secret",
    "FISHTEST_AUTHENTICATION_SECRET",
)
CAPTCHA_SECRET = Secret("fishtest.captcha-secret", "FISHTEST_CAPTCHA_SECRET")
GH_TOKEN = Secret("fishtest.gh-token", "GH_TOKEN")
SECRETS = (AUTHENTICATION_SECRET, CAPTCHA_SECRET, GH_TOKEN)


def secret_value(secret: Secret) -> str:
    """Return a secret from its systemd credential, else from its variable.

    systemd writes each credential of the unit to a file in the directory that
    ``CREDENTIALS_DIRECTORY`` names. An absent or empty credential falls back to
    the variable. Return an empty string when neither holds a value.
    """
    directory = os.environ.get("CREDENTIALS_DIRECTORY", "")
    if directory:
        value = _credential(directory, secret.credential)
        if value:
            return value
    return os.environ.get(secret.variable, "").strip()


@cache
def _credential(directory: str, name: str) -> str:
    # A unit's credentials are fixed when it starts, so one read serves the
    # process: password_stamp() asks for the signing secret on each request.
    try:
        return (Path(directory) / name).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


@dataclass(frozen=True, slots=True)
class AppSettings:
    """Derived runtime settings for the FastAPI server process."""

    port: int
    primary_port: int
    is_primary_instance: bool
    openapi_url: str | None = None
    mcp_path: str | None = None
    public_url: str | None = None

    @classmethod
    def from_env(cls) -> AppSettings:
        """Build settings from environment variables."""
        port = env_int("FISHTEST_PORT", default=-1)
        primary_port = env_int("FISHTEST_PRIMARY_PORT", default=-1)

        # Legacy behavior: if the port number cannot be determined,
        # assume the instance is primary for backward compatibility.
        if port < 0 or primary_port < 0:
            is_primary_instance = True
        else:
            is_primary_instance = port == primary_port

        # OpenAPI docs are disabled in production by default.
        # Set OPENAPI_URL=/openapi.json in development to re-enable
        # /docs, /redoc, and /openapi.json.
        openapi_url_raw = os.environ.get("OPENAPI_URL", "").strip()
        openapi_url: str | None = openapi_url_raw or None

        # The MCP endpoint is off unless MCP_PATH names its path, such as /mcp.
        mcp_path_raw = os.environ.get("MCP_PATH", "").strip()
        mcp_path: str | None = mcp_path_raw or None

        # The public URL, such as https://tests.stockfishchess.org; unset in a
        # development instance served on a local address.
        public_url_raw = os.environ.get("FISHTEST_URL", "").strip()
        public_url: str | None = public_url_raw.rstrip("/") or None

        return cls(
            port=port,
            primary_port=primary_port,
            is_primary_instance=is_primary_instance,
            openapi_url=openapi_url,
            mcp_path=mcp_path,
            public_url=public_url,
        )
