"""Provide shared test helpers for server-side test modules."""

import atexit
import os
import re
import unittest
from typing import Any

from fishtest.rundb import RunDb


def get_rundb():
    rundb = RunDb(db_name="fishtest_tests")
    atexit.register(rundb.conn.close)
    _index_actions(rundb.db)
    return rundb


_actions_indexed = []


def _index_actions(db: Any) -> None:
    """Give the test events the indexes production's have, once a process.

    The test database keeps the events of every run, so without them an
    event-log query reads the whole collection and, past its 2 s bound,
    answers 503.
    """
    if _actions_indexed:
        return
    from unittest import mock

    from utils import create_indexes

    with mock.patch.object(create_indexes, "db", db):
        create_indexes.create_actions_indexes()
    _actions_indexed.append(True)


def find_run(arg="username", value="TestRunDbUser"):
    rundb = RunDb(db_name="fishtest_tests")
    atexit.register(rundb.conn.close)
    for run in rundb.get_unfinished_runs():
        if run["args"][arg] == value:
            return run
    return None


def cleanup_test_rundb(
    rundb: Any,
    *,
    clear_usernames: list[str] | None = None,
    clear_users_regex: str | None = None,
    clear_user_cache: bool = True,
    clear_pgndb: bool = False,
    clear_runs: bool = False,
    drop_runs: bool = False,
    close_conn: bool = True,
) -> None:
    userdb = getattr(rundb, "userdb", None)
    if userdb is not None:
        if clear_usernames:
            userdb.users.delete_many({"username": {"$in": clear_usernames}})
            userdb.user_cache.delete_many({"username": {"$in": clear_usernames}})
        if clear_users_regex:
            userdb.users.delete_many({"username": {"$regex": clear_users_regex}})
            userdb.user_cache.delete_many({"username": {"$regex": clear_users_regex}})
        if clear_user_cache:
            userdb.clear_cache()

    if clear_pgndb and hasattr(rundb, "pgndb"):
        rundb.pgndb.delete_many({})

    if clear_runs and hasattr(rundb, "runs"):
        rundb.runs.delete_many({})

    if drop_runs and hasattr(rundb, "runs"):
        rundb.runs.drop()

    if close_conn and hasattr(rundb, "conn"):
        rundb.conn.close()


def require_fastapi() -> tuple[Any, Any]:
    """Return (FastAPI, TestClient) or skip the test module."""
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        return FastAPI, TestClient
    except (ModuleNotFoundError, RuntimeError) as exc:  # pragma: no cover
        name = getattr(exc, "name", None)
        raise unittest.SkipTest(
            f"FastAPI test dependencies missing ({name or exc}); skipping FastAPI HTTP tests",
        )


# A cookie signing secret of the shortest length the server takes.
TEST_AUTHENTICATION_SECRET = "test-secret-0123456789abcdef0123"


def build_test_app(*, rundb: Any, include_api: bool, include_views: bool):
    """Create a minimal FastAPI app wired like production (minus lifespan)."""
    os.environ.setdefault("FISHTEST_AUTHENTICATION_SECRET", TEST_AUTHENTICATION_SECRET)

    FastAPI, _TestClient = require_fastapi()

    try:
        from fishtest.http.cookie_session import (
            DEFAULT_SAMESITE,
            SESSION_COOKIE_NAME,
            session_secret_key,
        )
        from fishtest.http.errors import install_error_handlers
        from fishtest.http.middleware import (
            AttachRequestStateMiddleware,
            HeadMethodMiddleware,
            RedirectBlockedUiUsersMiddleware,
            ShutdownGuardMiddleware,
        )
        from fishtest.http.session_middleware import FishtestSessionMiddleware
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise unittest.SkipTest(
            f"Server dependencies missing ({exc.name}); skipping FastAPI HTTP tests",
        )

    app = FastAPI()

    app.state.rundb = rundb
    app.state.userdb = getattr(rundb, "userdb", None)
    app.state.actiondb = getattr(rundb, "actiondb", None)
    app.state.workerdb = getattr(rundb, "workerdb", None)

    install_error_handlers(app)

    app.add_middleware(HeadMethodMiddleware)
    app.add_middleware(ShutdownGuardMiddleware)
    app.add_middleware(AttachRequestStateMiddleware)
    app.add_middleware(RedirectBlockedUiUsersMiddleware)
    app.add_middleware(
        FishtestSessionMiddleware,
        secret_key=session_secret_key,
        session_cookie=SESSION_COOKIE_NAME,
        max_age=None,
        same_site=DEFAULT_SAMESITE,
        https_only=False,
    )

    if include_api:
        try:
            from fishtest.api import router as api_router
        except ModuleNotFoundError as exc:  # pragma: no cover
            raise unittest.SkipTest(
                f"Server dependencies missing ({exc.name}); skipping FastAPI HTTP tests",
            )
        app.include_router(api_router)

    if include_views:
        try:
            from fishtest.views import router as views_router
        except ModuleNotFoundError as exc:  # pragma: no cover
            raise unittest.SkipTest(
                f"Server dependencies missing ({exc.name}); skipping FastAPI HTTP tests",
            )
        app.include_router(views_router)

    return app


def clear_anonymous_lists() -> None:
    """Forget the anonymous list snapshots, as their expiry does."""
    from fishtest.views import (
        _anonymous_contributors_list,
        _anonymous_contributors_rows,
        _anonymous_nns_list,
        _anonymous_nns_rows,
        _anonymous_unfinished_runs,
    )
    from fishtest.views_actions import _anonymous_actions, _anonymous_actions_page
    from fishtest.views_finished import _anonymous_finished_runs
    from fishtest.views_machines import _anonymous_machine_rows

    _anonymous_actions.cache_clear()
    _anonymous_actions_page.cache_clear()
    _anonymous_contributors_list.cache_clear()
    _anonymous_contributors_rows.cache_clear()
    _anonymous_finished_runs.cache_clear()
    _anonymous_machine_rows.cache_clear()
    _anonymous_nns_list.cache_clear()
    _anonymous_nns_rows.cache_clear()
    _anonymous_unfinished_runs.cache_clear()


def make_test_client(*, rundb: Any, include_api: bool, include_views: bool):
    """Create a starlette TestClient for the HTTP routers."""
    _FastAPI, TestClient = require_fastapi()
    app = build_test_app(
        rundb=rundb,
        include_api=include_api,
        include_views=include_views,
    )
    if include_views:
        clear_anonymous_lists()
    if include_api:
        from fishtest.http.boundary import api_token_rate_limit

        api_token_rate_limit.clear()
    from fishtest.userdb import failed_logins

    failed_logins.clear()
    # A block a test wrote to the database stays cached for up to 2 s; each
    # client starts from the database, so no test inherits another's block.
    forget_blocked_users(rundb.userdb)
    return TestClient(app)


def set_session(client: Any, session: dict[str, object]) -> None:
    """Give a test client a signed session with exactly this content."""
    from itsdangerous import TimestampSigner

    from fishtest.http.cookie_session import (
        SESSION_COOKIE_NAME,
        session_secret_key,
    )
    from fishtest.http.session_middleware import _encode_cookie_value

    signer = TimestampSigner(session_secret_key())
    # Drop the cookie a login set, so the request carries this session alone.
    client.cookies.delete(SESSION_COOKIE_NAME)
    client.cookies.set(SESSION_COOKIE_NAME, _encode_cookie_value(session, signer))


def ensure_active_user(userdb: Any, username: str) -> str:
    """Create the user if needed, and return the password of the active user."""
    if userdb.users.find_one({"username": username}) is None:
        userdb.create_user(
            username,
            "test-session-password",
            f"{username.lower()}@example.com",
            "",
        )
        userdb.users.update_one({"username": username}, {"$set": {"pending": False}})
        userdb.clear_cache()
    return userdb.users.find_one({"username": username})["password"]


def forget_blocked_users(userdb: Any) -> None:
    """Drop the cached lists of blocked users, as their expiry does."""
    from fishtest.http import middleware

    userdb.get_blocked.cache_clear()
    middleware._blocked_cache.timestamp = None


def authenticate_client(client: Any, *, username: str) -> None:
    """Log a test client in as an active user, skipping the login form.

    A session needs a user record, so a user that does not exist is created.
    """
    from fishtest.http.cookie_session import (
        SESSION_STAMP_KEY,
        password_stamp,
    )

    password = ensure_active_user(client.app.state.userdb, username)
    set_session(
        client,
        {
            "user": username,
            SESSION_STAMP_KEY: password_stamp(username, password),
        },
    )


_CSRF_META_RE = re.compile(
    r"<meta\s+name=\"csrf-token\"\s+content=\"([^\"]+)\"",
    re.IGNORECASE,
)


def extract_csrf_token(html: str) -> str:
    match = _CSRF_META_RE.search(html)
    if not match:
        raise AssertionError("Could not find csrf-token meta tag")
    return match.group(1)


def extract_meta_content(
    html: str,
    *,
    property_name: str | None = None,
    meta_name: str | None = None,
) -> str:
    if (property_name is None) == (meta_name is None):
        raise ValueError("Provide exactly one of property_name or meta_name")

    attr_name = "property" if property_name is not None else "name"
    attr_value = property_name if property_name is not None else meta_name
    assert attr_value is not None

    pattern = re.compile(
        rf"<meta\b(?=[^>]*\b{attr_name}=\"{re.escape(attr_value)}\")(?=[^>]*\bcontent=\"([^\"]*)\")[^>]*>",
        re.IGNORECASE,
    )
    match = pattern.search(html)
    if not match:
        raise AssertionError(f"Could not find meta tag for {attr_name}={attr_value}")
    return match.group(1)
