"""Test shared HTTP helper contracts and defensive utility behavior."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_support
from starlette.responses import Response

from fishtest.api import WORKER_API_PATHS
from fishtest.app import _require_secrets, _require_single_worker_on_primary
from fishtest.http import cookie_session, jinja
from fishtest.http import settings as http_settings
from fishtest.http.errors import _WORKER_API_PATHS
from fishtest.http.middleware import _get_blocked_cached
from fishtest.http.settings import AUTHENTICATION_SECRET, GH_TOKEN, AppSettings
from fishtest.http.template_helpers import build_tasks_rows, tests_run_setup
from fishtest.http.ui_pipeline import apply_http_cache


class TemplateRequestStaticUrlTests(unittest.TestCase):
    def test_static_url_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            static_dir = Path(tmpdir) / "static"
            static_dir.mkdir(parents=True, exist_ok=True)

            outside = Path(tmpdir) / "secret.txt"
            outside.write_text("nope", encoding="utf-8")

            original_dir = jinja._STATIC_DIR
            jinja._STATIC_DIR = static_dir
            jinja._static_file_token.cache_clear()
            try:
                url = jinja.static_url("fishtest:static/../secret.txt")
                self.assertTrue(url.startswith("/static/"))
                self.assertNotIn("?x=", url)
            finally:
                jinja._STATIC_DIR = original_dir
                jinja._static_file_token.cache_clear()


class MetaExtractionTests(unittest.TestCase):
    def test_extract_meta_content_accepts_content_before_property(self):
        html = '<meta content="description" property="og:description">'

        self.assertEqual(
            test_support.extract_meta_content(
                html,
                property_name="og:description",
            ),
            "description",
        )

    def test_extract_meta_content_accepts_content_before_name(self):
        html = '<meta content="#ffcc00" name="theme-color">'

        self.assertEqual(
            test_support.extract_meta_content(
                html,
                meta_name="theme-color",
            ),
            "#ffcc00",
        )

    def test_static_url_token_is_urlsafe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            static_dir = Path(tmpdir) / "static"
            static_dir.mkdir(parents=True, exist_ok=True)
            target = static_dir / "css" / "site.css"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("body{}", encoding="utf-8")

            original_dir = jinja._STATIC_DIR
            jinja._STATIC_DIR = static_dir
            jinja._static_file_token.cache_clear()
            try:
                url = jinja.static_url("fishtest:static/css/site.css")
                self.assertIn("?x=", url)
                token = url.split("?x=", 1)[1]
                self.assertRegex(token, r"^[A-Za-z0-9_-]+$")
                self.assertNotIn("=", token)
            finally:
                jinja._STATIC_DIR = original_dir
                jinja._static_file_token.cache_clear()

    def test_static_token_cache_eviction(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            static_dir = Path(tmpdir) / "static"
            static_dir.mkdir(parents=True, exist_ok=True)
            (static_dir / "a.txt").write_text("a", encoding="utf-8")
            (static_dir / "b.txt").write_text("b", encoding="utf-8")

            original_dir = jinja._STATIC_DIR
            jinja._STATIC_DIR = static_dir
            jinja._static_file_token.cache_clear()
            try:
                jinja._static_file_token("a.txt")
                jinja._static_file_token("b.txt")
                cache_info = jinja._static_file_token.cache_info()
                currsize = cache_info.currsize
                maxsize = cache_info.maxsize
                self.assertIsNotNone(maxsize)
                assert maxsize is not None
                self.assertLessEqual(
                    currsize,
                    maxsize,
                )
            finally:
                jinja._STATIC_DIR = original_dir
                jinja._static_file_token.cache_clear()


class CookieSessionTests(unittest.TestCase):
    def test_secret_missing_requires_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                cookie_session._secret_key()

    def test_secret_from_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "fishtest.authentication-secret").write_text(
                test_support.TEST_AUTHENTICATION_SECRET + "\n", encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ,
                {"CREDENTIALS_DIRECTORY": directory},
                clear=True,
            ):
                self.assertEqual(
                    cookie_session._secret_key(),
                    test_support.TEST_AUTHENTICATION_SECRET,
                )

    def test_insecure_dev_fallback(self):
        with mock.patch.dict(
            os.environ,
            {cookie_session.INSECURE_DEV_ENV: "1"},
            clear=True,
        ):
            self.assertEqual(cookie_session._secret_key(), "insecure-dev-secret")

    def test_short_secret_requires_opt_in(self):
        short = test_support.TEST_AUTHENTICATION_SECRET[:-1]
        with mock.patch.dict(
            os.environ,
            {"FISHTEST_AUTHENTICATION_SECRET": short},
            clear=True,
        ):
            with self.assertRaises(cookie_session.MissingAuthenticationSecretError):
                cookie_session._secret_key()

    def test_insecure_dev_takes_a_short_secret(self):
        with mock.patch.dict(
            os.environ,
            {
                "FISHTEST_AUTHENTICATION_SECRET": "1",
                cookie_session.INSECURE_DEV_ENV: "1",
            },
            clear=True,
        ):
            self.assertEqual(cookie_session._secret_key(), "1")

    def test_session_middleware_trims_flashes(self):
        with mock.patch.dict(
            os.environ,
            {"FISHTEST_AUTHENTICATION_SECRET": test_support.TEST_AUTHENTICATION_SECRET},
            clear=True,
        ):
            _FastAPI, TestClient = test_support.require_fastapi()
            app = _FastAPI()

            from fishtest.http.cookie_session import load_session
            from fishtest.http.session_middleware import FishtestSessionMiddleware
            from fishtest.http.settings import SESSION_COOKIE_VALUE_MAX_BYTES

            app.add_middleware(
                FishtestSessionMiddleware,
                secret_key=cookie_session.session_secret_key,
                session_cookie=cookie_session.SESSION_COOKIE_NAME,
                max_age=None,
                same_site=cookie_session.DEFAULT_SAMESITE,
                https_only=False,
            )

            from fastapi import Request

            @app.get("/flash")
            async def _flash(request: Request):
                session = load_session(request)
                for i in range(1000):
                    session.flash(f"msg-{i}")
                return Response("ok")

            client = TestClient(app)
            response = client.get("/flash")
            self.assertEqual(response.status_code, 200)
            set_cookie = response.headers.get("set-cookie")
            self.assertIsNotNone(set_cookie)
            cookie_value = set_cookie.split("fishtest_session=", 1)[1].split(
                ";",
                1,
            )[0]
            self.assertLessEqual(
                len(cookie_value.encode("utf-8")),
                SESSION_COOKIE_VALUE_MAX_BYTES,
            )


class SettingsTests(unittest.TestCase):
    def test_primary_when_port_unknown(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = AppSettings.from_env()
        self.assertTrue(settings.is_primary_instance)

    def test_primary_when_primary_port_unknown(self):
        with mock.patch.dict(os.environ, {"FISHTEST_PORT": "8000"}, clear=True):
            settings = AppSettings.from_env()
        self.assertTrue(settings.is_primary_instance)

    def test_primary_when_ports_match(self):
        with mock.patch.dict(
            os.environ,
            {"FISHTEST_PORT": "8000", "FISHTEST_PRIMARY_PORT": "8000"},
            clear=True,
        ):
            settings = AppSettings.from_env()
        self.assertTrue(settings.is_primary_instance)

    def test_secondary_when_ports_differ(self):
        with mock.patch.dict(
            os.environ,
            {"FISHTEST_PORT": "8001", "FISHTEST_PRIMARY_PORT": "8000"},
            clear=True,
        ):
            settings = AppSettings.from_env()
        self.assertFalse(settings.is_primary_instance)


class TestsRunSetupRobustnessTests(unittest.TestCase):
    def test_does_not_crash_when_master_info_missing(self):
        pt_info = {"pt_version": "PT", "pt_branch": "master", "pt_bench": "123456"}
        setup = tests_run_setup(
            args={}, master_info=None, pt_info=pt_info, test_book="b.epd"
        )
        self.assertEqual(setup["base_branch"], "master")
        self.assertIsNone(setup["latest_bench"])

    def test_does_not_crash_when_master_info_bench_none(self):
        pt_info = {"pt_version": "PT", "pt_branch": "master", "pt_bench": "123456"}
        setup = tests_run_setup(
            args={},
            master_info={"bench": None},
            pt_info=pt_info,
            test_book="b.epd",
        )
        self.assertEqual(setup["base_branch"], "master")
        self.assertIsNone(setup["latest_bench"])

    def test_does_not_crash_when_pt_info_missing(self):
        setup = tests_run_setup(
            args={"base_signature": "789012"},
            master_info={"bench": "123456"},
            pt_info=None,
            test_book="b.epd",
        )
        self.assertEqual(setup["pt_version"], "")
        self.assertEqual(setup["pt_branch"], "")
        self.assertEqual(setup["pt_signature"], "")
        self.assertEqual(setup["latest_bench"], "789012")


class RequireSecretsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        http_settings._credential.cache_clear()
        self.addCleanup(http_settings._credential.cache_clear)

    def _require(self, environ):
        environ = {"CREDENTIALS_DIRECTORY": str(self.directory), **environ}
        with mock.patch.dict(os.environ, environ, clear=True):
            _require_secrets()

    def test_blank_signing_credential_stops_the_start(self):
        (self.directory / AUTHENTICATION_SECRET.credential).write_text(
            " \n", encoding="utf-8"
        )
        with self.assertRaises(cookie_session.MissingAuthenticationSecretError):
            self._require({})

    def test_undecodable_credential_stops_the_start(self):
        (self.directory / GH_TOKEN.credential).write_bytes(b"\xff\xfe")
        with self.assertRaises(UnicodeDecodeError):
            self._require(
                {
                    AUTHENTICATION_SECRET.variable: test_support.TEST_AUTHENTICATION_SECRET
                }
            )

    def test_short_signing_credential_stops_the_start(self):
        # The credential holds one, so the variable is not read.
        (self.directory / AUTHENTICATION_SECRET.credential).write_text(
            "1\n", encoding="utf-8"
        )
        with self.assertRaises(cookie_session.MissingAuthenticationSecretError):
            self._require(
                {
                    AUTHENTICATION_SECRET.variable: test_support.TEST_AUTHENTICATION_SECRET
                }
            )

    def test_signing_credential_alone_starts(self):
        (self.directory / AUTHENTICATION_SECRET.credential).write_text(
            test_support.TEST_AUTHENTICATION_SECRET + "\n", encoding="utf-8"
        )
        self._require({})


class RuntimeInvariantTests(unittest.TestCase):
    def test_primary_requires_single_worker_uvicorn(self):
        settings = AppSettings(port=8000, primary_port=8000, is_primary_instance=True)
        with mock.patch.dict(os.environ, {"UVICORN_WORKERS": "2"}, clear=True):
            with self.assertRaises(RuntimeError):
                _require_single_worker_on_primary(settings)

    def test_primary_requires_single_worker_web_concurrency(self):
        settings = AppSettings(port=8000, primary_port=8000, is_primary_instance=True)
        with mock.patch.dict(os.environ, {"WEB_CONCURRENCY": "2"}, clear=True):
            with self.assertRaises(RuntimeError):
                _require_single_worker_on_primary(settings)

    def test_secondary_ignores_worker_settings(self):
        settings = AppSettings(port=8001, primary_port=8000, is_primary_instance=False)
        with mock.patch.dict(os.environ, {"UVICORN_WORKERS": "4"}, clear=True):
            _require_single_worker_on_primary(settings)


class ErrorHandlerWorkerPathsTests(unittest.TestCase):
    def test_worker_paths_source_of_truth(self):
        self.assertEqual(set(WORKER_API_PATHS), set(_WORKER_API_PATHS))


class BlockedUserCacheTests(unittest.TestCase):
    @staticmethod
    def _restore_blocked_cache(cache_obj, timestamp, value):
        cache_obj.timestamp = timestamp
        cache_obj.value = value

    def test_blocked_cache_uses_ttl(self):
        from fishtest.http.middleware import _blocked_cache

        original_timestamp = _blocked_cache.timestamp
        original_value = _blocked_cache.value
        self.addCleanup(
            self._restore_blocked_cache,
            _blocked_cache,
            original_timestamp,
            original_value,
        )

        _blocked_cache.timestamp = None
        _blocked_cache.value = None

        class FakeUserDb:
            def __init__(self):
                self.calls = 0

            def get_blocked(self):
                self.calls += 1
                return [{"username": "u", "blocked": True}]

        userdb = FakeUserDb()

        with mock.patch("time.monotonic", side_effect=[1.0, 1.5, 5.0]):
            first = _get_blocked_cached(userdb)
            second = _get_blocked_cached(userdb)
            third = _get_blocked_cached(userdb)

        self.assertEqual(first, second)
        self.assertEqual(first, third)
        self.assertEqual(userdb.calls, 2)


class HttpCacheHeaderTests(unittest.TestCase):
    def test_sets_header_when_missing_and_numeric(self):
        response = Response()
        result = apply_http_cache(response, {"http_cache": 60})
        self.assertIs(result, response)
        self.assertEqual(response.headers.get("Cache-Control"), "private, max-age=60")

    def test_preserves_existing_cache_control(self):
        response = Response(headers={"Cache-Control": "no-store"})
        apply_http_cache(response, {"http_cache": 60})
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    def test_ignores_non_int_coercible_value(self):
        response = Response()
        apply_http_cache(response, {"http_cache": "not-a-number"})
        self.assertIsNone(response.headers.get("Cache-Control"))


class TasksPgnLinkVisibilityTests(unittest.TestCase):
    RUN = {
        "_id": "60d1395c40925195e7a6c324",
        "args": {"spsa": {}},
        "results": {},
        "tasks": [
            {
                "num_games": 100,
                "stats": {"wins": 1, "losses": 2, "draws": 97},
                "worker_info": {
                    "username": "alice",
                    "concurrency": 4,
                    "unique_key": "abcd1234-ef56",
                },
            },
        ],
    }

    def _rows(self, *, is_authenticated):
        rows, _, _ = build_tasks_rows(
            self.RUN,
            show_task=-1,
            chi2={},
            is_approver=False,
            is_authenticated=is_authenticated,
        )
        return rows

    def test_authenticated_user_gets_the_pgn_url(self):
        rows = self._rows(is_authenticated=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["pgn_url"],
            "/api/pgn/60d1395c40925195e7a6c324-0.pgn",
        )

    def test_anonymous_user_gets_no_pgn_url(self):
        rows = self._rows(is_authenticated=False)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pgn_url"], "")

    def _render(self, rows):
        template = jinja.default_environment().get_template(
            "tasks_rows_fragment.html.j2",
        )
        return template.render(
            tasks=rows, show_pentanomial=False, show_residual=False, approver=False
        )

    def test_rendered_fragment_hides_the_anchor_from_anonymous_users(self):
        anon = self._render(self._rows(is_authenticated=False))
        self.assertNotIn("/api/pgn/", anon)
        self.assertIn("task0", anon)

    def test_rendered_fragment_keeps_the_anchor_for_authenticated_users(self):
        auth = self._render(self._rows(is_authenticated=True))
        self.assertIn('href="/api/pgn/60d1395c40925195e7a6c324-0.pgn"', auth)


if __name__ == "__main__":
    unittest.main()
