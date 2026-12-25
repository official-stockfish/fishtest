"""Test shared browser-readable UI cookie helpers."""

import re
import unittest
from pathlib import Path
from types import SimpleNamespace

from starlette.requests import Request

from fishtest.http.ui_cookies import (
    append_ui_cookie,
    build_ui_cookie_header,
    read_cookie_bool,
    read_cookie_text,
    read_cookie_toggle_state,
    read_ui_cookies,
)

FISHTEST_DIR = Path(__file__).resolve().parents[1] / "fishtest"


def http_request(scheme="http", **headers):
    return Request(
        {
            "type": "http",
            "scheme": scheme,
            "headers": [
                (name.replace("_", "-").encode(), value.encode())
                for name, value in headers.items()
            ],
        },
    )


def cookie_writer(raw_request):
    return SimpleNamespace(cookies={}, response_headerlist=[], raw_request=raw_request)


class UiCookieHelperTests(unittest.TestCase):
    def test_build_ui_cookie_header_uses_shared_attrs_and_encoding(self):
        header = build_ui_cookie_header(
            "machines_q",
            "linux worker/1",
            max_age_seconds=10,
            secure=False,
        )

        self.assertEqual(
            header,
            "machines_q=linux%20worker%2F1; path=/; max-age=10; SameSite=Lax",
        )

    def test_https_writes_and_reads_the_host_only_name_alone(self):
        sent = "__Host-theme=dark; theme=light; __Host-master_only="
        for scheme, headers, https in (
            ("https", {}, True),
            ("http", {}, False),
            ("http", {"x_forwarded_proto": "https"}, True),
            ("https", {"x_forwarded_proto": "http"}, False),
        ):
            with self.subTest(scheme=scheme, headers=headers):
                request = http_request(scheme, cookie=sent, **headers)
                writer = cookie_writer(request)

                append_ui_cookie(writer, "theme", "dark", max_age_seconds=10)

                header = "theme=dark; path=/; max-age=10; SameSite=Lax"
                if https:
                    header = f"__Host-{header}; Secure"
                self.assertEqual(writer.response_headerlist, [("Set-Cookie", header)])
                cookies = read_ui_cookies(request)
                if https:
                    self.assertEqual(cookies, {"theme": "dark", "master_only": ""})
                else:
                    self.assertEqual(cookies["theme"], "light")
                    self.assertNotIn("master_only", cookies)

    def test_only_the_shared_script_touches_cookies(self):
        files = [
            *(FISHTEST_DIR / "static" / "js").glob("*.js"),
            *(FISHTEST_DIR / "templates").glob("*.j2"),
        ]
        sources = {path.name: path.read_text("utf-8") for path in files}
        users = [
            name
            for name, source in sources.items()
            if re.search(r"document\.cookie|cookieStore", source)
        ]
        writes = re.findall(r"document\.cookie = (.*);", sources["application.js"])

        self.assertEqual(users, ["application.js"])
        self.assertEqual(len(writes), 2)
        for write in writes:
            self.assertTrue(write.startswith("`${uiCookiePrefix}${name}="), write)
            self.assertTrue(write.endswith("; ${uiCookieAttributes}`"), write)

    def test_append_ui_cookie_preserves_duplicate_set_cookie_headers(self):
        request = cookie_writer(http_request())

        append_ui_cookie(request, "theme", "dark", max_age_seconds=10)
        append_ui_cookie(request, "theme", "light", max_age_seconds=10)

        self.assertEqual(len(request.response_headerlist), 2)
        self.assertEqual(request.response_headerlist[0][0], "Set-Cookie")
        self.assertEqual(request.response_headerlist[1][0], "Set-Cookie")
        self.assertIn("theme=dark", request.response_headerlist[0][1])
        self.assertIn("theme=light", request.response_headerlist[1][1])

    def test_read_cookie_text_decodes_percent_escaped_values(self):
        self.assertEqual(
            read_cookie_text({"machines_q": "linux%20worker%2F1"}, "machines_q"),
            "linux worker/1",
        )

    def test_read_cookie_bool_uses_truthy_values_and_default(self):
        self.assertTrue(read_cookie_bool({"master_only": "yes"}, "master_only"))
        self.assertFalse(read_cookie_bool({"master_only": "off"}, "master_only"))
        self.assertTrue(read_cookie_bool({}, "master_only", default=True))

    def test_read_cookie_toggle_state_only_accepts_show_or_hide(self):
        self.assertEqual(
            read_cookie_toggle_state({"tasks_state": "Hide"}, "tasks_state"),
            "Hide",
        )
        self.assertEqual(
            read_cookie_toggle_state({"tasks_state": "hidden"}, "tasks_state"),
            "Show",
        )
