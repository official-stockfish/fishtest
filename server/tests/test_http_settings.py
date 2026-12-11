"""Test HTTP settings parsing and derived runtime flags."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fishtest.http import settings
from fishtest.http.settings import (
    AUTHENTICATION_SECRET,
    CAPTCHA_SECRET,
    GH_TOKEN,
    HTMX_INPUT_CHANGED_DELAY_MS,
    SECRETS,
    TASK_SEMAPHORE_SIZE,
    THREADPOOL_TOKENS,
    UI_STATE_COOKIE_MAX_AGE_SECONDS,
    AppSettings,
    default_static_dir,
    env_int,
    secret_value,
)

DEFAULT_ENV_VALUE = 17
INVALID_ENV_VALUE = "not-an-int"
CUSTOM_STATIC_DIR = "/tmp/fishtest-static"
CUSTOM_OPENAPI_URL = "/openapi.json"


class SettingsContractTests(unittest.TestCase):
    def test_env_int_uses_default_for_blank_or_invalid_values(self):
        with mock.patch.dict("os.environ", {"FISHTEST_SAMPLE_INT": ""}, clear=False):
            self.assertEqual(
                env_int("FISHTEST_SAMPLE_INT", default=DEFAULT_ENV_VALUE),
                DEFAULT_ENV_VALUE,
            )

        with mock.patch.dict(
            "os.environ",
            {"FISHTEST_SAMPLE_INT": INVALID_ENV_VALUE},
            clear=False,
        ):
            self.assertEqual(
                env_int("FISHTEST_SAMPLE_INT", default=DEFAULT_ENV_VALUE),
                DEFAULT_ENV_VALUE,
            )

    def test_default_static_dir_uses_env_override(self):
        with mock.patch.dict(
            "os.environ",
            {"FISHTEST_STATIC_DIR": CUSTOM_STATIC_DIR},
            clear=False,
        ):
            self.assertEqual(default_static_dir(), Path(CUSTOM_STATIC_DIR))

    def test_default_static_dir_defaults_to_package_static_directory(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            static_dir = default_static_dir()

        self.assertEqual(static_dir.name, "static")
        self.assertEqual(static_dir.parent.name, "fishtest")

    def test_app_settings_from_env_reads_openapi_url(self):
        with mock.patch.dict(
            "os.environ",
            {
                "FISHTEST_PORT": "8001",
                "FISHTEST_PRIMARY_PORT": "8000",
                "OPENAPI_URL": CUSTOM_OPENAPI_URL,
            },
            clear=True,
        ):
            settings = AppSettings.from_env()

        self.assertEqual(settings.port, 8001)
        self.assertEqual(settings.primary_port, 8000)
        self.assertFalse(settings.is_primary_instance)
        self.assertEqual(settings.openapi_url, CUSTOM_OPENAPI_URL)

    def test_runtime_limits_keep_headroom_for_http_work(self):
        self.assertGreater(THREADPOOL_TOKENS, TASK_SEMAPHORE_SIZE)
        self.assertGreater(HTMX_INPUT_CHANGED_DELAY_MS, 0)
        self.assertEqual(
            UI_STATE_COOKIE_MAX_AGE_SECONDS,
            60 * 60 * 24 * 400,
        )


class SecretValueTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        settings._credential.cache_clear()
        self.addCleanup(settings._credential.cache_clear)

    def _value(self, environ):
        with mock.patch.dict("os.environ", environ, clear=True):
            return secret_value(CAPTCHA_SECRET)

    def _write_credential(self, content):
        (self.directory / CAPTCHA_SECRET.credential).write_text(
            content, encoding="utf-8"
        )

    def test_credential_takes_precedence_over_variable(self):
        self._write_credential("from-credential\n")
        value = self._value(
            {
                "CREDENTIALS_DIRECTORY": str(self.directory),
                CAPTCHA_SECRET.variable: "from-variable",
            }
        )
        self.assertEqual(value, "from-credential")

    def test_absent_credential_falls_back_to_variable(self):
        value = self._value(
            {
                "CREDENTIALS_DIRECTORY": str(self.directory),
                CAPTCHA_SECRET.variable: " from-variable ",
            }
        )
        self.assertEqual(value, "from-variable")

    def test_empty_credential_falls_back_to_variable(self):
        self._write_credential("\n")
        value = self._value(
            {
                "CREDENTIALS_DIRECTORY": str(self.directory),
                CAPTCHA_SECRET.variable: "from-variable",
            }
        )
        self.assertEqual(value, "from-variable")

    def test_variable_without_credentials_directory(self):
        self.assertEqual(
            self._value({CAPTCHA_SECRET.variable: "from-variable"}),
            "from-variable",
        )

    def test_no_credential_and_no_variable_is_empty(self):
        self.assertEqual(
            self._value({"CREDENTIALS_DIRECTORY": str(self.directory)}),
            "",
        )

    def test_credentials_share_the_unit_import_prefix(self):
        # The unit imports the optional credentials with one glob, fishtest.*.
        self.assertEqual(
            set(SECRETS), {AUTHENTICATION_SECRET, CAPTCHA_SECRET, GH_TOKEN}
        )
        names = [secret.credential for secret in SECRETS]
        self.assertEqual(len(set(names)), len(names))
        for name in names:
            self.assertTrue(name.startswith("fishtest."), name)
