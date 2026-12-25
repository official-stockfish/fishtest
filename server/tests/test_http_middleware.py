# ruff: noqa: ANN201, ANN206, D100, D101, D102, INP001, PLC0415, PT009
"""Test HTTP middleware ordering and request behavior."""

import unittest
from typing import Any

import test_support


class _RunDbStub:
    def __init__(
        self,
        *,
        userdb: Any | None = None,
        shutdown: bool = False,
        is_primary: bool = True,
    ) -> None:
        self.userdb = userdb
        self.actiondb = None
        self.workerdb = None
        self._shutdown = shutdown
        self._base_url_set = True
        self.base_url = None
        self._is_primary = is_primary

    def is_primary_instance(self) -> bool:
        return self._is_primary


class TestHttpMiddleware(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.FastAPI, cls.TestClient = test_support.require_fastapi()

    def test_shutdown_guard_returns_503(self):
        rundb = _RunDbStub(shutdown=True)
        app = test_support.build_test_app(
            rundb=rundb,
            include_api=False,
            include_views=False,
        )

        @app.get("/ping")
        async def _ping():
            return {"ok": True}

        client = self.TestClient(app)
        response = client.get("/ping")
        self.assertEqual(response.status_code, 503)

    def test_attach_request_state_sets_base_url(self):
        from fastapi import Request

        rundb = _RunDbStub()
        rundb._base_url_set = False
        app = test_support.build_test_app(
            rundb=rundb,
            include_api=False,
            include_views=False,
        )

        @app.get("/state")
        async def _state(request: Request):
            return {
                "has_rundb": request.state.rundb is rundb,
                "has_started_at": hasattr(request.state, "request_started_at"),
                "base_url": rundb.base_url,
            }

        client = self.TestClient(app)
        response = client.get("/state", headers={"host": "example.com"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["has_rundb"])
        self.assertTrue(payload["has_started_at"])
        self.assertEqual(payload["base_url"], "http://example.com")

    def test_reject_non_primary_worker_api(self):
        from fishtest.http.middleware import RejectNonPrimaryWorkerApiMiddleware

        app = self.FastAPI()
        app.add_middleware(RejectNonPrimaryWorkerApiMiddleware)
        app.state.rundb = _RunDbStub(is_primary=False)

        @app.post("/api/request_task")
        async def _request_task():
            return {"ok": True}

        client = self.TestClient(app)
        response = client.post("/api/request_task", json={})
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertIn("error", body)
        self.assertIn("/api/request_task", body["error"])

    def test_a_signed_cookie_that_is_not_a_json_object_starts_an_empty_session(
        self,
    ):
        # The signature says who wrote the cookie, not what it holds. A payload
        # that is not a JSON object is dropped and the request runs without a
        # session; a signed object is loaded, which shows the signing is right.
        import json
        from base64 import b64encode

        from fastapi import Request
        from itsdangerous import TimestampSigner

        from fishtest.http.cookie_session import SESSION_COOKIE_NAME
        from fishtest.http.session_middleware import FishtestSessionMiddleware

        app = self.FastAPI()
        app.add_middleware(FishtestSessionMiddleware, secret_key="test-secret")

        @app.get("/session")
        async def _session(request: Request):
            return request.session

        client = self.TestClient(app)
        signer = TimestampSigner("test-secret")
        for payload, session in (
            ({"user": "someone"}, {"user": "someone"}),
            (["user", "someone"], {}),
            ("someone", {}),
            (7, {}),
            (None, {}),
        ):
            with self.subTest(payload=payload):
                data = b64encode(json.dumps(payload).encode("utf-8"))
                client.cookies.clear()
                client.cookies.set(SESSION_COOKIE_NAME, signer.sign(data).decode())
                response = client.get("/session")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), session)

    def test_head_method_returns_200_with_empty_body(self):
        from fishtest.http.middleware import HeadMethodMiddleware

        app = self.FastAPI()
        app.add_middleware(HeadMethodMiddleware)

        @app.get("/ping")
        async def _ping():
            return {"ok": True}

        client = self.TestClient(app)
        response = client.head("/ping")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")

    def test_head_method_preserves_content_type(self):
        from fastapi.responses import HTMLResponse

        from fishtest.http.middleware import HeadMethodMiddleware

        app = self.FastAPI()
        app.add_middleware(HeadMethodMiddleware)

        @app.get("/page")
        async def _page():
            return HTMLResponse("<html><body>Hello</body></html>")

        client = self.TestClient(app)
        response = client.head("/page")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers.get("content-type", ""))
        self.assertEqual(response.content, b"")

    def test_head_on_post_only_route_returns_405(self):
        from fishtest.http.middleware import HeadMethodMiddleware

        app = self.FastAPI()
        app.add_middleware(HeadMethodMiddleware)

        @app.post("/submit")
        async def _submit():
            return {"ok": True}

        client = self.TestClient(app)
        response = client.head("/submit")
        self.assertEqual(response.status_code, 405)


class TestHttpMiddlewareMongo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.FastAPI, cls.TestClient = test_support.require_fastapi()

        cls.rundb = test_support.get_rundb()

    @classmethod
    def tearDownClass(cls):
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_users_regex="^httpmw",
            close_conn=True,
        )

    def test_a_session_follows_the_state_of_its_user(self):
        from fastapi import Request

        username = "httpmwuser"
        app = test_support.build_test_app(
            rundb=self.rundb,
            include_api=False,
            include_views=False,
        )

        @app.get("/page")
        async def _page(request: Request):
            return {"user": request.session.get("user")}

        client = self.TestClient(app)
        test_support.ensure_active_user(self.rundb.userdb, username)
        for state, user in (
            ({"blocked": True}, None),
            ({"blocked": False}, username),
            ({"pending": True}, None),
            ({"pending": False}, username),
        ):
            with self.subTest(state=state):
                # The write of another instance, which clears no cache of this one.
                self.rundb.userdb.users.update_one(
                    {"username": username},
                    {"$set": state},
                )
                test_support.authenticate_client(client, username=username)

                response = client.get("/page", follow_redirects=False)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"user": user})
                self.assertEqual(
                    "fishtest_session=null" in response.headers["set-cookie"],
                    user is None,
                )
