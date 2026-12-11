# ruff: noqa: ANN201, ANN206, B904, D100, D101, D102, E501, EM102, INP001, PLC0415, PT009, S105, TRY003
"""Test auth, session, and shared user-facing smoke routes."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import test_support
from ui_user_test_case import UiUserTestCase
from valgebra import ValidationError

from fishtest.http.settings import (
    FAILED_LOGIN_BURST,
    FAILED_LOGIN_REFILL_S,
    SESSION_REMEMBER_ME_MAX_AGE_SECONDS,
    UI_FORM_BODY_MAX_BYTES,
    UI_STATE_COOKIE_MAX_AGE_SECONDS,
)
from fishtest.userdb import FailedLogins
from fishtest.util import PASSWORD_MAX_LENGTH


class TestUsers(UiUserTestCase):
    username = "TestAuthUser"

    def _assert_no_store_headers(self, response):
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertEqual(response.headers.get("Expires"), "0")

    def _response_cookie(self, response, name):
        for cookie in response.headers.get_list("set-cookie"):
            if cookie.startswith(f"{name}="):
                return cookie
        return ""

    def _check_auth_with_flag(self, field, expected_error, expected_code):
        user = self.rundb.userdb.get_user(self.username)
        original = user.get(field)
        user[field] = True
        self.rundb.userdb.save_user(user)
        try:
            token = self.rundb.userdb.authenticate(self.username, self.password)
            self.assertEqual(token["error"], expected_error)
            self.assertEqual(token["error_code"], expected_code)
        finally:
            user = self.rundb.userdb.get_user(self.username)
            user[field] = original
            self.rundb.userdb.save_user(user)

    def test_login_requires_csrf(self):
        response = self.client.post(
            "/login",
            data={"username": self.username, "password": "wrong-test-password"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("Please login", response.text)

    def test_a_form_longer_than_the_limit_is_refused_unread(self):
        response = self.client.post(
            "/login",
            content=b"username=x&password=" + b"y" * UI_FORM_BODY_MAX_BYTES,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_a_form_that_declares_no_length_is_refused(self):
        def chunks():
            yield b"username=x&password=y"

        response = self.client.post(
            "/login",
            content=chunks(),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 411)

    def test_a_post_with_no_body_is_read(self):
        # Neither Content-Length nor Transfer-Encoding: an empty body.
        request = self.client.build_request("POST", "/logout")
        del request.headers["content-length"]
        response = self.client.send(request, follow_redirects=False)
        self.assertNotIn(response.status_code, (411, 413))

    def test_the_upload_form_may_send_a_net(self):
        response = self.client.post(
            "/upload",
            files={
                "network": ("nn-0123456789ab.nnue", b"n" * 2 * UI_FORM_BODY_MAX_BYTES)
            },
        )
        self.assertNotIn(response.status_code, (411, 413))

    def test_login_invalid_password_renders_flash(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": "wrong-test-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Invalid username or password.", response.text)

    def test_login_pending_then_success_redirects(self):
        user = self.rundb.userdb.get_user(self.username)
        user["pending"] = True
        self.rundb.userdb.save_user(user)

        response = self.client.get("/login")
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": self.password,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("pending approval", response.text)
        self.assertIn("manually approve your new account", response.text)

        user = self.rundb.userdb.get_user(self.username)
        user["pending"] = False
        self.rundb.userdb.save_user(user)

        response = self.client.get("/login")
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": self.password,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("location", {k.lower() for k in response.headers})

    def test_signup_creates_user_and_redirects(self):
        response = self.client.get("/signup")
        self.assertEqual(response.status_code, 200)
        self._assert_no_store_headers(response)
        csrf = test_support.extract_csrf_token(response.text)
        with (
            patch.dict(
                "os.environ",
                {"FISHTEST_CAPTCHA_SECRET": "test-secret"},
                clear=False,
            ),
            patch(
                "fishtest.views.requests.post",
                return_value=type(
                    "_CaptchaResponse",
                    (),
                    {"json": staticmethod(lambda: {"success": True})},
                )(),
            ),
        ):
            response = self.client.post(
                "/signup",
                data={
                    "username": self.signup_username,
                    "password": self.signup_password,
                    "password2": self.signup_password,
                    "email": "signup-test@user.net",
                    "tests_repo": self.tests_repo,
                    "g-recaptcha-response": "captcha-ok",
                    "csrf_token": csrf,
                },
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers.get("location", "").endswith("/login"))
        self._assert_no_store_headers(response)

    def test_signup_canonicalizes_tests_repo(self):
        signup_username = "TestCanonicalSignupUser"
        self.rundb.userdb.users.delete_many({"username": signup_username})
        self.rundb.userdb.clear_cache()
        self.addCleanup(
            self.rundb.userdb.users.delete_many,
            {"username": signup_username},
        )
        self.addCleanup(self.rundb.userdb.clear_cache)

        response = self.client.get("/signup")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        with (
            patch.dict(
                "os.environ",
                {"FISHTEST_CAPTCHA_SECRET": "test-secret"},
                clear=False,
            ),
            patch(
                "fishtest.views.requests.post",
                return_value=type(
                    "_CaptchaResponse",
                    (),
                    {"json": staticmethod(lambda: {"success": True})},
                )(),
            ),
        ):
            response = self.client.post(
                "/signup",
                data={
                    "username": signup_username,
                    "password": self.signup_password,
                    "password2": self.signup_password,
                    "email": "canonical-signup-test@user.net",
                    "tests_repo": self.tests_repo + "/",
                    "g-recaptcha-response": "captcha-ok",
                    "csrf_token": csrf,
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        created_user = self.rundb.userdb.get_user(signup_username)
        self.assertIsNotNone(created_user)
        self.assertEqual(created_user["tests_repo"], self.tests_repo)

    def test_signup_sends_the_captcha_credential(self):
        response = self.client.get("/signup")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "fishtest.captcha-secret").write_text(
                "credential-secret\n", encoding="utf-8"
            )
            with (
                patch.dict(
                    "os.environ",
                    {
                        "CREDENTIALS_DIRECTORY": directory,
                        "FISHTEST_CAPTCHA_SECRET": "variable-secret",
                    },
                    clear=False,
                ),
                patch(
                    "fishtest.views.requests.post",
                    return_value=type(
                        "_CaptchaResponse",
                        (),
                        {"json": staticmethod(lambda: {"success": False})},
                    )(),
                ) as post,
            ):
                response = self.client.post(
                    "/signup",
                    data={
                        "username": "TestCaptchaCredentialUser",
                        "password": self.signup_password,
                        "password2": self.signup_password,
                        "email": "captcha-credential-test@user.net",
                        "tests_repo": self.tests_repo,
                        "g-recaptcha-response": "captcha-ok",
                        "csrf_token": csrf,
                    },
                    follow_redirects=False,
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(post.call_args.kwargs["data"]["secret"], "credential-secret")
        self.assertIsNone(self.rundb.userdb.get_user("TestCaptchaCredentialUser"))

    def test_signup_rejects_too_long_password(self):
        long_password = "A1!a" * 20
        self.assertGreater(len(long_password), PASSWORD_MAX_LENGTH)
        response = self.client.get("/signup")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)
        response = self.client.post(
            "/signup",
            data={
                "username": "TestLongPasswordUser",
                "password": long_password,
                "password2": long_password,
                "email": "long-password-test@user.net",
                "tests_repo": self.tests_repo,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f"Error! Password too long (max {PASSWORD_MAX_LENGTH} characters)",
            response.text,
        )

    def test_login_page_has_csrf_meta(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        self._assert_no_store_headers(response)
        csrf = test_support.extract_csrf_token(response.text)
        self.assertTrue(csrf)

    def test_login_page_defaults_remember_me_checked(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="stay_logged_in" value="0"', response.text)
        self.assertIn('name="stay_logged_in"', response.text)
        self.assertIn('id="staylogged"', response.text)
        self.assertIn(
            'data-remember-me-cookie-name="login_remember_me"',
            response.text,
        )
        self.assertIn(
            f'data-remember-me-cookie-max-age="{UI_STATE_COOKIE_MAX_AGE_SECONDS}"',
            response.text,
        )
        self.assertRegex(
            response.text,
            r'(?s)<input[^>]*id="staylogged"[^>]*checked[^>]*>',
        )

    def test_login_page_remember_me_cookie_can_uncheck_box(self):
        response = self.client.get(
            "/login",
            headers={"cookie": "login_remember_me=0"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotRegex(
            response.text,
            r'(?s)<input[^>]*id="staylogged"[^>]*checked[^>]*>',
        )

    def test_login_default_sets_persistent_cookie(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        self._assert_no_store_headers(response)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": self.password,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self._assert_no_store_headers(response)
        session_cookie = self._response_cookie(response, "fishtest_session")
        remember_cookie = self._response_cookie(response, "login_remember_me")
        self.assertIn("fishtest_session=", session_cookie)
        self.assertIn(
            f"Max-Age={SESSION_REMEMBER_ME_MAX_AGE_SECONDS}",
            session_cookie,
        )
        self.assertIn("login_remember_me=1", remember_cookie)
        self.assertIn(f"max-age={UI_STATE_COOKIE_MAX_AGE_SECONDS}", remember_cookie)

    def test_login_duplicate_remember_fields_keep_persistent_cookie(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            content=urlencode(
                [
                    ("username", self.username),
                    ("password", self.password),
                    ("stay_logged_in", "0"),
                    ("stay_logged_in", "1"),
                    ("csrf_token", csrf),
                ]
            ),
            headers={"content-type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        session_cookie = self._response_cookie(response, "fishtest_session")
        remember_cookie = self._response_cookie(response, "login_remember_me")
        self.assertIn("fishtest_session=", session_cookie)
        self.assertIn(
            f"Max-Age={SESSION_REMEMBER_ME_MAX_AGE_SECONDS}",
            session_cookie,
        )
        self.assertIn("login_remember_me=1", remember_cookie)
        self.assertIn(f"max-age={UI_STATE_COOKIE_MAX_AGE_SECONDS}", remember_cookie)

    def test_login_explicit_non_remember_sets_session_cookie(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": self.password,
                "stay_logged_in": "0",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        session_cookie = self._response_cookie(response, "fishtest_session")
        remember_cookie = self._response_cookie(response, "login_remember_me")
        self.assertIn("fishtest_session=", session_cookie)
        self.assertNotIn("Max-Age=", session_cookie)
        self.assertIn("login_remember_me=0", remember_cookie)
        self.assertIn(f"max-age={UI_STATE_COOKIE_MAX_AGE_SECONDS}", remember_cookie)

    def test_login_invalid_password_keeps_explicit_non_remember_preference(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": "wrong-test-password",
                "stay_logged_in": "0",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Invalid username or password.", response.text)
        remember_cookie = self._response_cookie(response, "login_remember_me")
        self.assertIn("login_remember_me=0", remember_cookie)
        self.assertIn(f"max-age={UI_STATE_COOKIE_MAX_AGE_SECONDS}", remember_cookie)

    def test_signup_page_has_csrf_meta(self):
        response = self.client.get("/signup")
        self.assertEqual(response.status_code, 200)
        self._assert_no_store_headers(response)
        csrf = test_support.extract_csrf_token(response.text)
        self.assertTrue(csrf)

    def test_signup_requires_csrf(self):
        response = self.client.post(
            "/signup",
            data={
                "username": "TestNoCsrfUser",
                "password": "invalid-test-password",
                "password2": "invalid-test-password",
                "email": "no-csrf-test@user.net",
                "tests_repo": self.tests_repo,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("Register", response.text)

    def test_logout_redirects_and_clears_cookie(self):
        response = self.client.get("/login")
        csrf = test_support.extract_csrf_token(response.text)
        response = self.client.post(
            "/login",
            data={
                "username": self.username,
                "password": self.password,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)

        response = self.client.post(
            "/logout",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("location", {k.lower() for k in response.headers})
        self.assertIn("set-cookie", {k.lower() for k in response.headers})

    def test_saving_a_tests_repo_cannot_restore_an_old_password(self):
        # /tests/run runs on another instance, whose cached copy of the user can
        # predate a password change. Saving a repository must not write it back.
        userdb = self.rundb.userdb
        new_password = "Corr3ct-H0rse-Battery-Staple-Zebra!"
        userdb.clear_cache()
        userdb.get_user(self.username)
        userdb.users.update_one(
            {"username": self.username},
            {"$set": {"password": new_password}},
        )
        try:
            userdb.save_tests_repo(self.username, self.tests_repo)
            stored = userdb.users.find_one({"username": self.username})
            self.assertEqual(stored["password"], new_password)
            self.assertEqual(stored["tests_repo"], self.tests_repo)
        finally:
            userdb.users.update_one(
                {"username": self.username},
                {"$set": {"password": self.password}},
            )
            userdb.clear_cache()

    def test_user_profile_post_requires_csrf(self):
        original_user = self.rundb.userdb.get_user(self.username)
        original_email = original_user["email"]
        original_tests_repo = original_user["tests_repo"]

        self._login_user()

        response = self.client.post(
            "/user",
            data={
                "user": self.username,
                "old_password": self.password,
                "email": "updated-auth-user@example.com",
                "tests_repo": original_tests_repo,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)

        updated_user = self.rundb.userdb.get_user(self.username)
        self.assertEqual(updated_user["email"], original_email)
        self.assertEqual(updated_user["tests_repo"], original_tests_repo)

    def test_user_profile_post_canonicalizes_tests_repo(self):
        self._login_user()
        user = self.rundb.userdb.get_user(self.username)

        response = self.client.get("/user")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/user",
            data={
                "user": self.username,
                "old_password": self.password,
                "email": user["email"],
                "tests_repo": self.tests_repo + "/",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        updated_user = self.rundb.userdb.get_user(self.username)
        self.assertEqual(updated_user["tests_repo"], self.tests_repo)

    def test_user_admin_post_requires_csrf(self):
        target_username = self.signup_username
        self.rundb.userdb.users.delete_many({"username": target_username})
        self.rundb.userdb.clear_cache()

        created = self.rundb.userdb.create_user(
            target_username,
            "target-user-password",
            "target-user@example.com",
            self.tests_repo,
        )
        self.assertTrue(created)

        target_user = self.rundb.userdb.get_user(target_username)
        target_user["pending"] = False
        self.rundb.userdb.save_user(target_user)

        original_pending, original_groups = self._set_approver_state()
        try:
            self._login_user()

            response = self.client.post(
                f"/user/{target_username}",
                data={"user": target_username, "blocked": "1"},
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 403)

            updated_target_user = self.rundb.userdb.get_user(target_username)
            self.assertFalse(updated_target_user["blocked"])
        finally:
            self._restore_approver_state(original_pending, original_groups)
            self.rundb.userdb.users.delete_many({"username": target_username})
            self.rundb.userdb.clear_cache()

    def test_notfound_returns_html(self):
        response = self.client.get("/no-such-route")
        self.assertEqual(response.status_code, 404)
        self.assertIn("Oops! Page not found.", response.text)

    def test_list_and_detail_pages_render(self):
        response = self.client.get("/contributors")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Contributors", response.text)

        run_id = self._create_run()
        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(run_id), response.text)

    def test_add_user_group_raises_on_duplicate(self):
        username = "TestGroupUser"
        self.rundb.userdb.create_user(
            username,
            "test-group-password",
            "test-group@example.com",
            "",
        )
        try:
            self.rundb.userdb.add_user_group(username, "approvers")
            self.rundb.userdb.add_user_group(username, "dummy")
            with self.assertRaises(ValidationError):
                self.rundb.userdb.add_user_group(username, "approvers")
        finally:
            self.rundb.userdb.users.delete_one({"username": username})
            self.rundb.userdb.user_cache.delete_one({"username": username})
            self.rundb.userdb.clear_cache()

    def test_authenticate_unknown_user(self):
        token = self.rundb.userdb.authenticate("MissingTestUser", "x")
        self.assertEqual(token["error"], "Invalid username or password.")
        self.assertEqual(token["error_code"], "invalid_credentials")

    def test_authenticate_blocked_user(self):
        self._check_auth_with_flag("blocked", "Your account is blocked.", "blocked")

    def test_authenticate_pending_user(self):
        self._check_auth_with_flag(
            "pending", "Your account is pending approval.", "pending"
        )

    def fail_logins(self, address, count=FAILED_LOGIN_BURST):
        for _ in range(count):
            token = self.rundb.userdb.authenticate(
                self.username, "wrong-test-password", address=address
            )
            self.assertEqual(token["error_code"], "invalid_credentials")

    def test_failed_logins_stop_the_address_not_the_account(self):
        with patch("builtins.print") as printed:
            self.fail_logins("203.0.113.1")
        printed.assert_any_call(
            f"Login throttled: '{self.username}' from 203.0.113.1", flush=True
        )
        token = self.rundb.userdb.authenticate(
            self.username, self.password, address="203.0.113.1"
        )
        self.assertEqual(token["error_code"], "throttled")
        self.assertEqual(token["retry_after"], FAILED_LOGIN_REFILL_S)
        for address in ("203.0.113.2", None):
            with self.subTest(address=address):
                token = self.rundb.userdb.authenticate(
                    self.username, self.password, address=address
                )
                self.assertTrue(token["authenticated"])

    def test_a_correct_password_spends_nothing(self):
        for _ in range(2 * FAILED_LOGIN_BURST):
            token = self.rundb.userdb.authenticate(
                self.username, self.password, address="203.0.113.3"
            )
            self.assertTrue(token["authenticated"])

    def test_an_unknown_user_is_not_counted(self):
        from fishtest.userdb import failed_logins

        for _ in range(FAILED_LOGIN_BURST + 1):
            token = self.rundb.userdb.authenticate(
                "MissingTestUser", "x", address="203.0.113.4"
            )
            self.assertEqual(token["error_code"], "invalid_credentials")
        self.assertEqual(failed_logins.retry_after("MissingTestUser", "203.0.113.4"), 0)

    def test_login_page_names_the_wait(self):
        response = self.client.get("/login")
        csrf = test_support.extract_csrf_token(response.text)
        for _ in range(FAILED_LOGIN_BURST + 1):
            response = self.client.post(
                "/login",
                data={
                    "username": self.username,
                    "password": "wrong-test-password",
                    "csrf_token": csrf,
                },
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Too many failed logins from this address. Try again in 5 minutes.",
            response.text,
        )


class TestFailedLogins(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.logins = FailedLogins(3, 60, max_pairs=4, clock=lambda: self.now)

    def test_a_failure_comes_back_after_the_refill(self):
        for left in (False, False, True):
            self.assertEqual(self.logins.record("u", "a"), left)
        self.assertEqual(self.logins.retry_after("u", "a"), 60)
        self.now = 30.0
        self.assertEqual(self.logins.retry_after("u", "a"), 30)
        self.now = 60.0
        self.assertEqual(self.logins.retry_after("u", "a"), 0)

    def test_each_pair_has_its_own_bucket(self):
        for _ in range(3):
            self.logins.record("u", "a")
        self.assertEqual(self.logins.retry_after("u", "b"), 0)
        self.assertEqual(self.logins.retry_after("v", "a"), 0)

    def test_the_oldest_pair_goes_first(self):
        for _ in range(3):
            self.logins.record("u", "a")
        for address in ("b", "c", "d", "e"):
            self.logins.record("u", address)
        self.assertEqual(self.logins.retry_after("u", "a"), 0)
