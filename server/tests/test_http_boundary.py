# ruff: noqa: ANN201, ANN206, D100, D101, D102, E501, INP001, PLC0415, PT009
"""Test HTTP boundary shims, template context, and fragment behavior."""

import re
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, cast
from unittest.mock import patch

import test_support
from fastapi import Request
from starlette.responses import Response

from fishtest.http.settings import (
    FINISHED_FILTER_MAX_COUNT_ANON,
    FINISHED_FILTER_MAX_COUNT_AUTH,
    HTMX_INPUT_CHANGED_DELAY_MS,
)
from fishtest.run_cache import Prio


class TestHttpBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Skips cleanly if FastAPI/TestClient (and its deps like httpx) aren't available.
        _FastAPI, TestClient = test_support.require_fastapi()

        cls.rundb = test_support.get_rundb()
        cls.TestClient = TestClient

    @classmethod
    def tearDownClass(cls):
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_pgndb=True,
            clear_runs=True,
            drop_runs=True,
        )

    def _build_app(self, *, include_views: bool = False):
        return test_support.build_test_app(
            rundb=self.rundb,
            include_api=False,
            include_views=include_views,
        )

    def _set_authenticated_session_cookie(self, client, *, username: str) -> None:
        test_support.authenticate_client(client, username=username)

    def _create_live_elo_run(self, *, sprt_state: str = "") -> str:
        run_id = self.rundb.new_run(
            "master",
            "new-branch",
            800,
            "10+0.1",
            "10+0.1",
            "book.pgn",
            "10",
            1,
            "",
            "",
            info="live elo test",
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="base",
            msg_new="new",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a1.nnue"],
            tests_repo="https://github.com/official-stockfish/Stockfish",
            auto_purge=False,
            username="TestBoundaryRunUser",
            start_time=datetime.now(UTC),
            sprt={
                "alpha": 0.05,
                "beta": 0.05,
                "elo0": -2.0,
                "elo1": 2.0,
                "elo_model": "normalized",
                "state": "",
                "llr": 0.0,
                "batch_size": 1,
                "lower_bound": -2.9444389791664403,
                "upper_bound": 2.9444389791664403,
                "lost_samples": 0,
            },
        )
        run = self.rundb.get_run(run_id)
        run["approved"] = True
        run["args"]["sprt"]["state"] = sprt_state
        run["results"] = {
            "wins": 12,
            "losses": 10,
            "draws": 18,
            "crashes": 0,
            "time_losses": 0,
            "pentanomial": [2, 3, 5, 4, 1],
        }
        run["finished"] = True
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return str(run_id)

    def _create_tests_elo_run(
        self,
        *,
        approved: bool = False,
        workers: int = 0,
        finished: bool = False,
        failed: bool = False,
        username: str = "TestBoundaryRunUser",
        info: str = "tests elo boundary test",
    ) -> str:
        run_id = self.rundb.new_run(
            "master",
            "new-branch",
            400,
            "10+0.01",
            "10+0.01",
            "book.pgn",
            "10",
            1,
            "",
            "",
            info=info,
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="base",
            msg_new="new",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a1.nnue"],
            tests_repo="https://github.com/official-stockfish/Stockfish",
            auto_purge=False,
            username=username,
            start_time=datetime.now(UTC),
        )
        run = self.rundb.get_run(run_id)
        run["approved"] = approved
        run["workers"] = workers
        run["finished"] = finished
        run["failed"] = failed
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return str(run_id)

    def test_request_shim_parity(self):
        from fishtest.http.boundary import ApiRequestShim
        from fishtest.http.cookie_session import CookieSession
        from fishtest.views import _RequestShim

        app = self._build_app()

        @app.get("/shim")
        async def _shim_probe(request: Request):
            session = CookieSession(data={})
            context = {
                "rundb": self.rundb,
                "userdb": self.rundb.userdb,
                "actiondb": self.rundb.actiondb,
                "workerdb": self.rundb.workerdb,
            }
            ui_shim = _RequestShim(request, session, None, {}, context=context)
            api_shim = ApiRequestShim(request)
            return {
                "api": {
                    "headers": dict(api_shim.headers),
                    "params": dict(api_shim.params),
                    "cookies": dict(api_shim.cookies),
                    "url": str(api_shim.url),
                    "host": api_shim.host,
                    "host_url": api_shim.host_url,
                    "remote_addr": api_shim.remote_addr,
                },
                "ui": {
                    "headers": dict(ui_shim.headers),
                    "params": dict(ui_shim.params),
                    "cookies": dict(ui_shim.cookies),
                    "url": str(ui_shim.url),
                    "host": ui_shim.host,
                    "host_url": ui_shim.host_url,
                    "remote_addr": ui_shim.remote_addr,
                },
            }

        client = self.TestClient(app)
        client.cookies.set("demo", "cookie")
        response = client.get(
            "/shim",
            params={"a": "1", "b": "2"},
            headers={"x-test-header": "hello"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        self.assertEqual(data["api"]["headers"].get("x-test-header"), "hello")
        self.assertEqual(data["ui"]["headers"].get("x-test-header"), "hello")
        self.assertEqual(data["api"]["params"], data["ui"]["params"])
        self.assertEqual(data["api"]["cookies"], data["ui"]["cookies"])
        self.assertEqual(data["api"]["url"], data["ui"]["url"])
        self.assertEqual(data["api"]["host"], data["ui"]["host"])
        self.assertEqual(data["api"]["host_url"], data["ui"]["host_url"])
        self.assertEqual(data["api"]["remote_addr"], data["ui"]["remote_addr"])
        self.assertTrue(data["api"]["remote_addr"])

    def test_dispatch_view_204_has_no_body(self):
        from fishtest.views import _dispatch_view

        app = self._build_app()

        def _returns_204(shim):
            shim.response_status = 204
            return {"unused": True}

        @app.get("/dispatch-204")
        async def _dispatch_204_probe(request: Request):
            return await _dispatch_view(
                _returns_204,
                {"renderer": "login.html.j2"},
                request,
                {},
            )

        client = self.TestClient(app)
        response = client.get("/dispatch-204")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")

    def test_dispatch_view_get_sets_vary_hx_request(self):
        from fishtest.views import _dispatch_view

        app = self._build_app()

        def _returns_context(_shim):
            return {"title": "probe"}

        @app.get("/dispatch-vary")
        async def _dispatch_vary_probe(request: Request):
            return await _dispatch_view(
                _returns_context,
                {"renderer": "login.html.j2"},
                request,
                {},
            )

        client = self.TestClient(app)
        response = client.get("/dispatch-vary")
        self.assertEqual(response.status_code, 200)
        vary = response.headers.get("vary", "")
        self.assertIn("HX-Request", vary)
        self.assertIn("HX-Request-Type", vary)

    def test_dispatch_view_direct_response_sets_vary_hx_request(self):
        from fishtest.views import _dispatch_view

        app = self._build_app()

        def _returns_response(_shim):
            return Response("ok", media_type="text/plain")

        @app.get("/dispatch-direct-vary")
        async def _dispatch_direct_vary_probe(request: Request):
            return await _dispatch_view(
                _returns_response,
                {"renderer": "login.html.j2"},
                request,
                {},
            )

        client = self.TestClient(app)
        response = client.get("/dispatch-direct-vary")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "ok")
        vary = response.headers.get("vary", "")
        self.assertIn("HX-Request", vary)
        self.assertIn("HX-Request-Type", vary)

    def test_is_hx_request_rejects_full_page_requests(self):
        from fishtest.views import _is_hx_request

        req_partial = SimpleNamespace(
            headers={"HX-Request": "true", "HX-Request-Type": "partial"}
        )
        req_full = SimpleNamespace(
            headers={"HX-Request": "true", "HX-Request-Type": "full"}
        )
        # A back navigation carries no HX-Request.
        req_history_restore = SimpleNamespace(
            headers={"HX-History-Restore-Request": "true"}
        )
        req_navigation = SimpleNamespace(
            headers={"HX-Request": "true", "Sec-Fetch-Mode": "navigate"}
        )
        # A request that states no scope is a fragment request.
        req_untyped = SimpleNamespace(headers={"HX-Request": "true"})

        self.assertTrue(_is_hx_request(req_partial))
        self.assertFalse(_is_hx_request(req_full))
        self.assertFalse(_is_hx_request(req_history_restore))
        self.assertFalse(_is_hx_request(req_navigation))
        self.assertTrue(_is_hx_request(req_untyped))

    def test_oob_attributes_are_never_nested_inside_a_template(self):
        # htmx does not find out-of-band elements inside <template> content.
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"
        template_block_re = re.compile(
            r"<template(?P<attrs>[^>]*)>(?P<body>.*?)</template>",
            flags=re.IGNORECASE | re.DOTALL,
        )

        jinja_comment_re = re.compile(r"\{#.*?#\}", flags=re.DOTALL)

        violations = []
        for template_file in templates_dir.rglob("*.j2"):
            text = jinja_comment_re.sub("", template_file.read_text(encoding="utf-8"))
            for match in template_block_re.finditer(text):
                if "hx-swap-oob" in match.group("body"):
                    violations.append(
                        f"{template_file.relative_to(templates_dir)}: "
                        f"hx-swap-oob nested inside <template>"
                    )
                if "hx-swap-oob" in match.group("attrs") and "id=" not in match.group(
                    "attrs"
                ):
                    violations.append(
                        f"{template_file.relative_to(templates_dir)}: "
                        f"<template hx-swap-oob> without an id"
                    )

        self.assertEqual(violations, [], "\n".join(sorted(set(violations))))

    def test_poll_conditions_are_attached_to_the_every_token(self):
        # htmx reads a [condition] off the leading trigger token only.
        # Details: docs/templates.md (rule 17, "Polling trigger policy").
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"
        trigger_re = re.compile(r'hx-trigger="(?P<value>[^"]*)"', flags=re.DOTALL)
        # "every", then anything that is not a bracket, then an opening bracket.
        detached_re = re.compile(r"every\s+[^,\[]*\[")

        polled = 0
        violations = []
        for template_file in sorted(templates_dir.rglob("*.j2")):
            text = template_file.read_text(encoding="utf-8")
            for match in trigger_re.finditer(text):
                value = match.group("value")
                if "every" not in value:
                    continue
                polled += 1
                if detached_re.search(value):
                    violations.append(
                        f"{template_file.relative_to(templates_dir)}: "
                        f"condition detached from the every token: {value}"
                    )

        self.assertEqual(violations, [], "\n".join(sorted(set(violations))))
        # Fail rather than pass by scanning nothing.
        self.assertGreaterEqual(polled, 8)

    def test_every_poller_carries_a_visibility_condition(self):
        # Every poll in the app is meant to stop while the tab is hidden.
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"
        trigger_re = re.compile(r'hx-trigger="(?P<value>[^"]*)"', flags=re.DOTALL)

        missing = []
        for template_file in sorted(templates_dir.rglob("*.j2")):
            text = template_file.read_text(encoding="utf-8")
            for match in trigger_re.finditer(text):
                value = match.group("value")
                if "every" not in value:
                    continue
                if "every[document.visibilityState" not in value:
                    missing.append(
                        f"{template_file.relative_to(templates_dir)}: {value}"
                    )

        self.assertEqual(missing, [], "\n".join(sorted(set(missing))))

    def test_error_response_policy_rides_the_body_element(self):
        # noSwap and hx-status cannot both name a status code.
        # Details: docs/references.md (section: "Response swapping").
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get("/nns")
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            '<meta name="htmx-config" content=\'{"defaultSettleDelay": 0}\'>',
            response.text,
        )
        for code in ("4xx", "5xx"):
            with self.subTest(code=code):
                self.assertIn(
                    f'hx-status:{code}:inherited="swap:none push:false"',
                    response.text,
                )

        head = response.text.split("</head>")[0]
        self.assertLess(head.index("htmx-config"), head.index("htmx.min.js"))

    def test_timer_refreshed_panels_morph(self):
        # innerHTML would drop keyboard focus out of the panel on every tick.
        # Details: docs/architecture.md (section: "Swapping and morphing").
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"

        for name, target in (
            ("tests.html.j2", 'id="machines"'),
            ("tests_view.html.j2", 'id="tasks-content"'),
        ):
            with self.subTest(template=name):
                source = (templates_dir / name).read_text(encoding="utf-8")
                start = source.index(target)
                element = source[start : source.index(">", start)]
                self.assertIn('hx-swap="innerMorph"', element)

    def test_template_post_forms_include_explicit_csrf_token(self):
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"
        form_re = re.compile(
            r"<form[^>]*method\s*=\s*['\"]?post['\"]?[^>]*>(.*?)</form>",
            flags=re.IGNORECASE | re.DOTALL,
        )

        violations = []
        for template_file in templates_dir.rglob("*.j2"):
            text = template_file.read_text(encoding="utf-8")
            for match in form_re.finditer(text):
                body = match.group(1)
                if 'name="csrf_token"' not in body and "name='csrf_token'" not in body:
                    violations.append(str(template_file.relative_to(templates_dir)))

        self.assertEqual(
            violations,
            [],
            f"POST forms missing explicit csrf_token hidden input: {sorted(set(violations))}",
        )

    def test_tests_run_test_type_toggle_is_not_nested_in_label(self):
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"
        template_path = templates_dir / "tests_run.html.j2"
        text = template_path.read_text(encoding="utf-8")

        nested_toggle_re = re.compile(
            r"<label\b[^>]*>.*?<button[^>]*class=\"[^\"]*test-type-toggle",
            flags=re.IGNORECASE | re.DOTALL,
        )

        self.assertNotRegex(text, nested_toggle_re)
        self.assertIn(
            'aria-controls="test-type-vltc test-type-vltc-smp test-type-pt test-type-pt-smp"',
            text,
        )

    def test_tests_finished_full_page_vs_fragment(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        full_response = client.get("/tests/finished?page=4&success_only=1")
        self.assertEqual(full_response.status_code, 200)
        self.assertIn("<!doctype html>", full_response.text.lower())
        self.assertIn('id="tests-finished-content"', full_response.text)

        fragment_response = client.get(
            "/tests/finished?page=4&success_only=1",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )
        self.assertEqual(fragment_response.status_code, 200)
        self.assertNotIn("<!doctype html>", fragment_response.text.lower())
        self.assertNotIn('id="tests-finished-filters"', fragment_response.text)
        self.assertIn('id="tests-finished-filter-tabs"', fragment_response.text)
        self.assertIn('hx-swap-oob="outerHTML"', fragment_response.text)
        self.assertIn("Showing", fragment_response.text)

        navigate_response = client.get(
            "/tests/finished?page=4&success_only=1",
            headers={"HX-Request": "true", "HX-Request-Type": "full"},
        )
        self.assertEqual(navigate_response.status_code, 200)
        self.assertIn("<!doctype html>", navigate_response.text.lower())

    def test_history_restore_request_gets_a_full_page(self):
        # A back navigation refetches the pushed URL and must get a whole page,
        # with or without an HX-Request header alongside.
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        for headers in (
            {"HX-History-Restore-Request": "true"},
            {
                "HX-Request": "true",
                "HX-Request-Type": "full",
                "HX-History-Restore-Request": "true",
            },
        ):
            with self.subTest(headers=headers):
                response = client.get(
                    "/tests/finished?page=4&success_only=1", headers=headers
                )

                self.assertEqual(response.status_code, 200)
                self.assertIn("<!doctype html>", response.text.lower())
                self.assertIn('id="tests-finished-content"', response.text)

    def test_tests_finished_search_mode_full_page_vs_fragment(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        full_response = client.get(
            "/tests/finished?mode=search&user=Fin&text=branch&max_count=1000"
        )
        self.assertEqual(full_response.status_code, 200)
        self.assertIn("<!doctype html>", full_response.text.lower())
        self.assertIn('id="tests-finished-content"', full_response.text)

        fragment_response = client.get(
            "/tests/finished?mode=search&user=Fin&text=branch&max_count=1000",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )
        self.assertEqual(fragment_response.status_code, 200)
        self.assertNotIn("<!doctype html>", fragment_response.text.lower())
        self.assertNotIn('id="tests-finished-filters"', fragment_response.text)
        self.assertNotIn('id="tests-finished-filter-tabs"', fragment_response.text)
        self.assertIn("Showing", fragment_response.text)

    def test_tests_finished_search_mode_uses_stable_results_target(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        response = client.get(
            "/tests/finished?mode=search&user=Fin&text=branch&max_count=1000"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="tests-search-form"', response.text)
        self.assertIn('hx-target="#tests-finished-content"', response.text)
        self.assertIn('id="tests-finished-content"', response.text)
        self.assertNotIn('hx-include="#tests-search-form"', response.text)

    def test_tests_finished_search_mode_uses_htmx_search_without_status_tabs(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        response = client.get(
            "/tests/finished?mode=search&user=Fin&text=branch&max_count=1000"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="tests-search-form"', response.text)
        self.assertIn('role="search"', response.text)
        self.assertIn('name="mode" value="search"', response.text)
        self.assertRegex(response.text, 'name="user"[^>]*value="Fin"')
        self.assertRegex(response.text, r'name="text"[^>]*value="branch"')
        self.assertIn(
            f'name="max_count" value="{FINISHED_FILTER_MAX_COUNT_ANON}"',
            response.text,
        )
        self.assertIn('name="sort" value="time"', response.text)
        self.assertIn('name="order" value="desc"', response.text)
        self.assertIn(
            f'hx-trigger="submit, input changed delay:{HTMX_INPUT_CHANGED_DELAY_MS}ms from:#tests_search_user, '
            f"search from:#tests_search_user, input changed delay:{HTMX_INPUT_CHANGED_DELAY_MS}ms "
            'from:#tests_search_text, search from:#tests_search_text"',
            response.text,
        )
        self.assertIn("Free text search information", response.text)
        self.assertIn("MongoDB <i>$text</i> search", response.text)
        self.assertIn('target="_blank"', response.text)
        self.assertIn('rel="noopener noreferrer"', response.text)
        self.assertIn(
            "Requests default to",
            response.text,
        )
        self.assertNotIn(">Green<", response.text)
        self.assertNotIn(">Yellow<", response.text)
        self.assertNotIn(">LTC<", response.text)

    def test_tests_finished_search_mode_username_and_text_filters(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        usernames = [
            "FinishedFilterAlpha",
            "FinishedFilterBeta",
            "DifferentFinisher",
        ]
        self.rundb.userdb.users.delete_many({"username": {"$in": usernames}})
        self.rundb.userdb.clear_cache()
        for username in usernames:
            self.rundb.userdb.create_user(
                username,
                "test-boundary-password",
                f"{username}@example.com",
                "",
            )
        self.rundb.runs.create_index(
            [("args.info", "text")],
            name="finished_runs_text",
            default_language="none",
            partialFilterExpression={"finished": True, "deleted": False},
        )

        try:
            alpha_run_id = self._create_tests_elo_run(
                approved=True,
                finished=True,
                username="FinishedFilterAlpha",
                info="finished filter alpha hit",
            )
            beta_run_id = self._create_tests_elo_run(
                approved=True,
                finished=True,
                username="FinishedFilterBeta",
                info="finished filter beta hit",
            )
            self._create_tests_elo_run(
                approved=True,
                finished=True,
                username="DifferentFinisher",
                info="finished filter other row",
            )

            substring_response = client.get(
                "/tests/finished?mode=search&user=FilterAl",
                headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            )
            self.assertEqual(substring_response.status_code, 200)
            self.assertIn(alpha_run_id, substring_response.text)
            self.assertNotIn(beta_run_id, substring_response.text)
            self.assertIn("finished filter alpha hit", substring_response.text)
            self.assertNotIn("finished filter other row", substring_response.text)
            self.assertIn(
                "Showing 1 of 1 matching finished test on page 1 of 1.",
                substring_response.text,
            )

            text_response = client.get(
                "/tests/finished?mode=search&text=%22beta+hit%22",
                headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            )
            self.assertEqual(text_response.status_code, 200)
            self.assertIn(beta_run_id, text_response.text)
            self.assertNotIn(alpha_run_id, text_response.text)
            self.assertIn("finished filter beta hit", text_response.text)
            self.assertNotIn("finished filter other row", text_response.text)
        finally:
            self.rundb.userdb.users.delete_many({"username": {"$in": usernames}})
            self.rundb.userdb.clear_cache()

    def test_tests_finished_search_page_opens_and_typed_search_goes_to_login(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get("/tests/finished?mode=search", follow_redirects=False)
        self.assertEqual(response.status_code, 200)

        response = client.get(
            "/tests/finished?mode=search&text=abc",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["location"].startswith("/login?next="))

    def test_tests_finished_navigation_mode_drops_stale_max_count_from_url(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        response = client.get(
            "/tests/finished?success_only=1&max_count=1000",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers.get("location"),
            "http://testserver/tests/finished?sort=time&order=desc&success_only=1",
        )

    def test_tests_finished_redirects_old_filter_urls_to_search_mode(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        response = client.get(
            "/tests/finished?success_only=1&user=filter&text=branch",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers.get("location"),
            "http://testserver/tests/finished?mode=search&sort=time&order=desc&user=filter&text=branch",
        )

    def test_tests_finished_search_mode_filtered_authenticated_request_uses_default_cap(
        self,
    ):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="filtercapuser")

        response = client.get("/tests/finished?mode=search&user=filter")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'name="max_count" value="{FINISHED_FILTER_MAX_COUNT_AUTH}"',
            response.text,
        )

    def test_tests_finished_unfiltered_authenticated_request_uses_default_cap(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="nocapuser")

        response = client.get("/tests/finished")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('name="max_count"', response.text)

    def test_tests_finished_search_mode_strips_status_tabs_from_url(
        self,
    ):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        response = client.get(
            "/tests/finished?mode=search&yellow_only=1&user=filter",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers.get("location"),
            "http://testserver/tests/finished?mode=search&sort=time&order=desc&user=filter",
        )

    def test_removed_tests_elo_batch_returns_404(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get("/tests/elo_batch")

        self.assertEqual(response.status_code, 404)

    def test_removed_tests_elo_route_returns_404_for_existing_run(self):
        run_id = self._create_tests_elo_run(approved=True, workers=1)
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get(f"/tests/elo/{run_id}?expected=active")

        self.assertEqual(response.status_code, 404)

    def test_tests_homepage_live_run_tables_redirects_non_hx_to_canonical_page(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get("/tests?live=run_tables", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_homepage_live_run_tables_returns_valid_hx_response(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        response = client.get(
            "/tests?live=run_tables",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )

        self.assertNotEqual(response.status_code, 400)
        self.assertEqual(response.status_code, 200)

    def test_tests_user_live_run_tables_redirects_non_hx_to_canonical_page(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        username = "httpboundarytestsuser"
        self.rundb.userdb.users.delete_many({"username": username})
        self.rundb.userdb.clear_cache()
        self.rundb.userdb.create_user(
            username,
            "test-boundary-password",
            f"{username}@example.com",
            "",
        )

        try:
            response = client.get(
                f"/tests/user/{username}?success_only=1&live=run_tables",
                follow_redirects=False,
            )

            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                response.headers.get("location"),
                f"/tests/user/{username}?success_only=1",
            )
        finally:
            self.rundb.userdb.users.delete_many({"username": username})
            self.rundb.userdb.clear_cache()

    def test_tests_user_live_run_tables_omits_homepage_only_oob(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        username = "httpboundarytestsuserhx"
        self.rundb.userdb.users.delete_many({"username": username})
        self.rundb.userdb.clear_cache()
        self.rundb.userdb.create_user(
            username,
            "test-boundary-password",
            f"{username}@example.com",
            "",
        )

        try:
            response = client.get(
                f"/tests/user/{username}?live=run_tables",
                headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            )

            self.assertEqual(response.status_code, 200)
            self.assertIn("No tests pending approval", response.text)
            self.assertIn("No paused tests", response.text)
            self.assertIn("No failed tests on this page", response.text)
            self.assertIn("No active tests", response.text)
            self.assertIn("colspan=20>No tests pending approval</td>", response.text)
            self.assertNotIn('id="workers-count"', response.text)
            self.assertNotIn('id="homepage-stats"', response.text)
        finally:
            self.rundb.userdb.users.delete_many({"username": username})
            self.rundb.userdb.clear_cache()

    def test_tests_user_live_run_tables_queries_finished_runs_once(self):
        import fishtest.views as views_module

        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        username = "httpboundarytestsuseronce"
        self.rundb.userdb.users.delete_many({"username": username})
        self.rundb.userdb.clear_cache()
        self.rundb.userdb.create_user(
            username,
            "test-boundary-password",
            f"{username}@example.com",
            "",
        )

        try:
            with patch.object(
                views_module,
                "get_paginated_finished_runs",
                wraps=views_module.get_paginated_finished_runs,
            ) as finished_runs_mock:
                response = client.get(
                    f"/tests/user/{username}?live=run_tables",
                    headers={"HX-Request": "true", "HX-Request-Type": "partial"},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(finished_runs_mock.call_count, 1)
        finally:
            self.rundb.userdb.users.delete_many({"username": username})
            self.rundb.userdb.clear_cache()

    def test_tests_user_live_run_tables_prefers_route_username(self):
        import fishtest.views as views_module

        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        self._set_authenticated_session_cookie(client, username="BoundaryUser")

        route_username = "httpboundarytestsuserroute"
        query_username = "httpboundarytestsuserquery"
        aggregate_result = ({"pending": [], "active": []}, 0.0, 0, 0, 0, 0)
        finished_context = {
            "failed_runs": [],
            "finished_runs": [],
            "num_finished_runs": 0,
        }

        self.rundb.userdb.users.delete_many({"username": route_username})
        self.rundb.userdb.clear_cache()
        self.rundb.userdb.create_user(
            route_username,
            "test-boundary-password",
            f"{route_username}@example.com",
            "",
        )

        try:
            with (
                patch.object(
                    self.rundb,
                    "aggregate_unfinished_runs",
                    return_value=aggregate_result,
                ) as aggregate_mock,
                patch.object(
                    views_module,
                    "get_paginated_finished_runs",
                    return_value=finished_context,
                ) as finished_runs_mock,
            ):
                response = client.get(
                    f"/tests/user/{route_username}?username={query_username}&live=run_tables",
                    headers={"HX-Request": "true", "HX-Request-Type": "partial"},
                )

            self.assertEqual(response.status_code, 200)
            aggregate_mock.assert_called_once_with(username=route_username)
            finished_runs_mock.assert_called_once()
            self.assertEqual(
                finished_runs_mock.call_args.kwargs.get("username"),
                route_username,
            )
        finally:
            self.rundb.userdb.users.delete_many({"username": route_username})
            self.rundb.userdb.clear_cache()

    def test_live_elo_page_finished_sprt_has_data_and_no_poller(self):
        run_id = self._create_live_elo_run(sprt_state="accepted")
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get(f"/tests/live_elo/{run_id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="gauge-data"', response.text)
        self.assertIn('data-sprt-state="accepted"', response.text)
        self.assertIn("live_elo.js", response.text)
        self.assertIn('id="ELO_chart_div"', response.text)
        self.assertIn('role="button"', response.text)
        self.assertIn('tabindex="0"', response.text)
        self.assertIn('data-elo-mode-default="fixed"', response.text)
        self.assertIn('data-elo-mode-cookie-max-age="', response.text)
        # Terminal SPRT runs must stop polling.
        self.assertNotIn("/tests/live_elo_update/", response.text)

    def test_live_elo_update_terminal_sprt_removes_poller(self):
        run_id = self._create_live_elo_run(sprt_state="rejected")
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get(f"/tests/live_elo_update/{run_id}")

        # A terminal SPRT state deletes the poll driver.
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="live-elo-data"', response.text)
        self.assertIn('hx-swap-oob="innerHTML"', response.text)
        self.assertIn(
            '<div id="live-elo-poller" hx-swap-oob="delete"></div>',
            response.text,
        )

    def test_live_elo_update_running_sprt_keeps_poller(self):
        run_id = self._create_live_elo_run(sprt_state="")
        app = self._build_app(include_views=True)
        client = self.TestClient(app)

        response = client.get(f"/tests/live_elo_update/{run_id}")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("live-elo-poller", response.text)

    def test_template_context_includes_helpers(self):
        from fishtest.http import jinja
        from fishtest.http.boundary import build_template_context
        from fishtest.http.cookie_session import CookieSession

        app = self._build_app()

        @app.get("/context")
        async def _context_probe(request: Request):
            session = CookieSession(data={"user": "TestUser"})
            session.flash("hello")
            context = build_template_context(request, session)
            self.assertTrue(hasattr(context["request"], "scope"))
            current_user = context.get("current_user")
            self.assertIsInstance(current_user, dict)
            typed_current_user = cast("dict[str, object]", current_user)
            username = typed_current_user.get("username")
            self.assertIsInstance(username, str)

            static_url = context.get("static_url")
            self.assertTrue(callable(static_url))
            typed_static_url = cast("Callable[[str], str]", static_url)

            flash = context.get("flash")
            self.assertIsInstance(flash, dict)
            typed_flash = cast("dict[str, object]", flash)
            return {
                "csrf": context["csrf_token"],
                "user": username,
                "flash": typed_flash,
                "static_url": typed_static_url("fishtest:static/css/site.css"),
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            static_dir = Path(tmpdir) / "static"
            target = static_dir / "css" / "site.css"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("body{}", encoding="utf-8")

            original_dir = jinja._STATIC_DIR
            jinja._STATIC_DIR = static_dir
            jinja._static_file_token.cache_clear()
            try:
                client = self.TestClient(app)
                response = client.get("/context")
            finally:
                jinja._STATIC_DIR = original_dir
                jinja._static_file_token.cache_clear()

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["csrf"])
        self.assertEqual(data["user"], "TestUser")
        self.assertEqual(data["flash"]["info"], ["hello"])
        self.assertTrue(data["static_url"].startswith("/static/css/site.css"))
        self.assertIn("?x=", data["static_url"])

    def test_session_remember_commit_cookie(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/remember")
        async def _remember_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester", max_age=60)
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        client = self.TestClient(app)
        response = client.get("/remember")
        self.assertEqual(response.status_code, 200)
        cookie = response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", cookie)
        self.assertIn("Max-Age=60", cookie)
        self.assertIn("Expires=", cookie)

    def test_session_forget_commit_cookie(self):
        from fishtest.http.boundary import commit_session_response, forget
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/forget")
        async def _forget_probe(request: Request):
            session = load_session(request)
            session.data["user"] = "Tester"
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            forget(shim)
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        client = self.TestClient(app)
        response = client.get("/forget")
        self.assertEqual(response.status_code, 200)
        cookie = response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", cookie)
        cookie_lower = cookie.lower()
        self.assertIn("max-age=0", cookie_lower)
        self.assertIn("expires=", cookie_lower)

    def test_session_remember_max_age_persists_across_requests(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        # A session lasts only while it matches an active user and password.
        password = test_support.ensure_active_user(self.rundb.userdb, "Tester")
        app = self._build_app()

        @app.get("/remember-persist")
        async def _remember_persist_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester", max_age=60, password=password)
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        @app.get("/touch")
        async def _touch_probe(request: Request):
            _ = load_session(request)
            return Response("ok")

        client = self.TestClient(app)
        remember_response = client.get("/remember-persist")
        self.assertEqual(remember_response.status_code, 200)
        remember_cookie = remember_response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", remember_cookie)
        self.assertIn("Max-Age=60", remember_cookie)

        touch_response = client.get("/touch")
        self.assertEqual(touch_response.status_code, 200)
        touch_cookie = touch_response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", touch_cookie)
        self.assertIn("Max-Age=60", touch_cookie)

    def test_session_non_remember_cookie_stays_session_scoped(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/remember-session")
        async def _remember_session_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester")
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        @app.get("/touch")
        async def _touch_probe(request: Request):
            _ = load_session(request)
            return Response("ok")

        client = self.TestClient(app)
        remember_response = client.get("/remember-session")
        self.assertEqual(remember_response.status_code, 200)
        remember_cookie = remember_response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", remember_cookie)
        self.assertNotIn("Max-Age=", remember_cookie)

        touch_response = client.get("/touch")
        self.assertEqual(touch_response.status_code, 200)
        touch_cookie = touch_response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", touch_cookie)
        self.assertNotIn("Max-Age=", touch_cookie)

    def test_session_cookie_not_set_when_session_untouched(self):
        app = self._build_app()

        @app.get("/noop")
        async def _noop_probe():
            return Response("ok")

        client = self.TestClient(app)
        response = client.get("/noop")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.headers.get("set-cookie"))

    def test_session_remember_then_non_remember_drops_max_age(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/login-remember")
        async def _login_remember_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester", max_age=60)
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        @app.get("/login-session")
        async def _login_session_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester")
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        client = self.TestClient(app)
        remember_response = client.get("/login-remember")
        self.assertEqual(remember_response.status_code, 200)
        remember_cookie = remember_response.headers.get("set-cookie", "")
        self.assertIn("Max-Age=60", remember_cookie)

        session_response = client.get("/login-session")
        self.assertEqual(session_response.status_code, 200)
        session_cookie = session_response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", session_cookie)
        self.assertNotIn("Max-Age=", session_cookie)

    def test_session_remember_marks_secure_for_https(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/remember-https")
        async def _remember_https_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester", max_age=60)
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        client = self.TestClient(app)
        response = client.get("/remember-https", headers={"x-forwarded-proto": "https"})
        self.assertEqual(response.status_code, 200)
        cookie = response.headers.get("set-cookie", "").lower()
        attrs = [part.strip() for part in cookie.split(";")[1:]]
        self.assertIn("secure", attrs)

    def test_session_remember_max_age_survives_size_limit_shrink(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        # A session lasts only while it matches an active user and password.
        password = test_support.ensure_active_user(self.rundb.userdb, "Tester")
        app = self._build_app()

        @app.get("/remember-large")
        async def _remember_large_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester", max_age=60, password=password)
            session.data["blob"] = "x" * 20000
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        @app.get("/inspect")
        async def _inspect_probe(request: Request):
            session = load_session(request)
            data = session.data
            return {
                "has_blob": "blob" in data,
                "remember_max_age": data.get("remember_max_age"),
            }

        client = self.TestClient(app)
        remember_response = client.get("/remember-large")
        self.assertEqual(remember_response.status_code, 200)
        remember_cookie = remember_response.headers.get("set-cookie", "")
        self.assertIn("Max-Age=60", remember_cookie)

        inspect_response = client.get("/inspect")
        self.assertEqual(inspect_response.status_code, 200)
        inspect_cookie = inspect_response.headers.get("set-cookie", "")
        self.assertIn("Max-Age=60", inspect_cookie)
        inspect_body = inspect_response.json()
        self.assertFalse(inspect_body["has_blob"])
        self.assertEqual(inspect_body["remember_max_age"], 60)

    def test_session_invalid_remember_marker_is_ignored(self):
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/invalid-marker")
        async def _invalid_marker_probe(request: Request):
            session = load_session(request)
            session.data["user"] = "Tester"
            session.data["remember_max_age"] = "invalid"
            return Response("ok")

        client = self.TestClient(app)
        response = client.get("/invalid-marker")
        self.assertEqual(response.status_code, 200)
        cookie = response.headers.get("set-cookie", "")
        self.assertIn("fishtest_session=", cookie)
        self.assertNotIn("Max-Age=", cookie)

    def test_session_remember_zero_max_age_is_emitted(self):
        from fishtest.http.boundary import commit_session_response, remember
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/remember-zero")
        async def _remember_zero_probe(request: Request):
            session = load_session(request)
            shim = SimpleNamespace(session=session, _remember=False, _forget=False)
            remember(shim, "Tester", max_age=0)
            response = Response("ok")
            commit_session_response(request, session, shim, response)
            return response

        client = self.TestClient(app)
        response = client.get("/remember-zero")
        self.assertEqual(response.status_code, 200)
        cookie = response.headers.get("set-cookie", "")
        self.assertIn("Max-Age=0", cookie)
        self.assertIn("Expires=", cookie)

    def test_session_forget_flags_force_cookie_clear(self):
        from fishtest.http.boundary import SessionCommitFlags, commit_session_flags
        from fishtest.http.cookie_session import load_session

        app = self._build_app()

        @app.get("/forget-flags")
        async def _forget_flags_probe(request: Request):
            session = load_session(request)
            session.data["user"] = "Tester"
            response = Response("ok")
            commit_session_flags(
                request,
                session,
                response,
                flags=SessionCommitFlags(remember=False, forget=True),
            )
            return response

        client = self.TestClient(app)
        response = client.get("/forget-flags")
        self.assertEqual(response.status_code, 200)
        cookie = response.headers.get("set-cookie", "").lower()
        self.assertIn("fishtest_session=null", cookie)

    def test_template_context_pending_users_count(self):
        from fishtest.http.boundary import build_template_context
        from fishtest.http.cookie_session import CookieSession

        username = "httpboundarypending"
        self.rundb.userdb.users.delete_many({"username": username})
        self.rundb.userdb.clear_cache()
        self.rundb.userdb.create_user(
            username,
            "test-boundary-password",
            f"{username}@example.com",
            "",
        )

        app = self._build_app()

        @app.get("/pending-count")
        async def _pending_count_probe(request: Request):
            session = CookieSession(data=dict(request.query_params))
            context = build_template_context(request, session)
            return {"pending_users_count": context["pending_users_count"]}

        try:
            client = self.TestClient(app)
            response = client.get("/pending-count", params={"user": username})
            self.assertEqual(response.status_code, 200)
            self.assertGreaterEqual(response.json()["pending_users_count"], 1)
            # Only a logged-in user is shown the count, so an anonymous page reads none.
            response = client.get("/pending-count")
            self.assertEqual(response.json()["pending_users_count"], 0)
        finally:
            self.rundb.userdb.users.delete_many({"username": username})
            self.rundb.userdb.clear_cache()

    def test_ui_home_redirect_status(self):
        app = self._build_app(include_views=True)
        client = self.TestClient(app)
        response = client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers.get("location", "").endswith("/tests"))
        self.assertEqual(
            response.headers.get("Cache-Control"),
            "no-cache, private",
        )

    def test_sortable_tables_have_scope_col_on_th(self):
        """Every sort_header macro must emit <th scope="col" ...>."""
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"

        sortable_templates = [
            "contributors_content_fragment.html.j2",
            "actions_content_fragment.html.j2",
            "machines_fragment.html.j2",
            "tasks_content_fragment.html.j2",
            "workers_content_fragment.html.j2",
            "user_management_content_fragment.html.j2",
            "nns_content_fragment.html.j2",
        ]

        macro_th_re = re.compile(
            r"{%\s*macro\s+sort_header\b.*?{%-?\s*endmacro\s*%}",
            flags=re.DOTALL,
        )
        violations = []
        for name in sortable_templates:
            text = (templates_dir / name).read_text(encoding="utf-8")
            m = macro_th_re.search(text)
            if m is None:
                violations.append(f"{name}: no sort_header macro found")
                continue
            body = m.group(0)
            if 'scope="col"' not in body:
                violations.append(f'{name}: sort_header <th> missing scope="col"')

        self.assertEqual(
            violations, [], f"Sortable tables missing scope='col': {violations}"
        )

    def test_sortable_tables_have_visually_hidden_caption(self):
        """Every sortable table must have <caption class="visually-hidden">."""
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"

        sortable_table_ids = {
            "contributors_content_fragment.html.j2": "contributors_table",
            "actions_content_fragment.html.j2": "actions_table",
            "machines_fragment.html.j2": "machines_table",
            "tasks_content_fragment.html.j2": "tasks_table",
            "workers_content_fragment.html.j2": "workers_table",
            "user_management_content_fragment.html.j2": "user_management_table",
            "nns_content_fragment.html.j2": "nns_table",
        }

        caption_re = re.compile(r'<caption\s+class="visually-hidden">')
        violations = []
        for name, table_id in sortable_table_ids.items():
            text = (templates_dir / name).read_text(encoding="utf-8")
            table_start = text.find(f'id="{table_id}"')
            if table_start == -1:
                violations.append(f"{name}: table #{table_id} not found")
                continue
            # Check within 200 chars after the <table> tag
            snippet = text[table_start : table_start + 200]
            if not caption_re.search(snippet):
                violations.append(
                    f"{name}: #{table_id} missing visually-hidden caption"
                )

        self.assertEqual(
            violations, [], f"Sortable tables missing caption: {violations}"
        )

    def test_sortable_tables_have_sticky_top_on_thead(self):
        """Every sortable table <thead> must have class="sticky-top"."""
        templates_dir = Path(__file__).resolve().parents[1] / "fishtest" / "templates"

        sortable_table_ids = {
            "contributors_content_fragment.html.j2": "contributors_table",
            "actions_content_fragment.html.j2": "actions_table",
            "machines_fragment.html.j2": "machines_table",
            "tasks_content_fragment.html.j2": "tasks_table",
            "workers_content_fragment.html.j2": "workers_table",
            "user_management_content_fragment.html.j2": "user_management_table",
            "nns_content_fragment.html.j2": "nns_table",
        }

        violations = []
        for name, table_id in sortable_table_ids.items():
            text = (templates_dir / name).read_text(encoding="utf-8")
            table_start = text.find(f'id="{table_id}"')
            if table_start == -1:
                violations.append(f"{name}: table #{table_id} not found")
                continue
            # Find <thead> after the table tag
            thead_start = text.find("<thead", table_start)
            if thead_start == -1:
                violations.append(f"{name}: #{table_id} has no <thead>")
                continue
            thead_tag = text[thead_start : text.find(">", thead_start) + 1]
            if "sticky-top" not in thead_tag:
                violations.append(f"{name}: #{table_id} <thead> missing sticky-top")

        self.assertEqual(
            violations, [], f"Sortable tables missing sticky-top: {violations}"
        )


if __name__ == "__main__":
    unittest.main()
