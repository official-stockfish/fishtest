"""Test GitHub API helpers and compatibility exports."""

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
import test_support
from valgebra import ValidationError

import fishtest.github_api as gh
from fishtest.schemas import (
    REPORT_LIMIT,
    books_schema,
    github_repo,
    github_repo_input,
)
from fishtest.views import get_master_info, get_sha

# A stored cache that is absent, told apart from one that is present and wrong.
_MISSING = object()


class CreateGitHubApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rundb = test_support.get_rundb()
        cls.actiondb = cls.rundb.actiondb
        gh.init(cls.rundb.kvstore, cls.rundb.actiondb)
        gh.clear_api_cache()
        cls.sf10_sha = gh.get_commit(branch="sf_10")["sha"]
        # cls.tools_sha = gh.get_commit(branch="tools")["sha"]
        # Hard coded because the tools branch may change
        cls.tools_sha = "9a4c7cf4e311f8d9526b79295b80c4d0464c07cf"
        cls.dummy_sha = 40 * "f"
        commits = gh.get_commits()
        assert commits[0]["sha"] == gh.official_master_sha
        cls.official_master_hat_sha = commits[1]["sha"]
        cls.official_master_hathat_sha = commits[2]["sha"]
        cls.saved_official_master_sha = gh.official_master_sha

    def test_get_bench(self):
        self.assertTrue(
            re.match(
                r"[1-9]\d{5,7}|None",
                str(
                    get_master_info(
                        user="official-stockfish",
                        repo="Stockfish",
                    )["bench"]
                ),
            )
        )

    def test_rate_limit(self):
        rate_limit = gh.rate_limit()
        # GH_TOKEN is set to GITHUB_TOKEN during ci.
        if "GH_TOKEN" in os.environ:
            self.assertEqual(rate_limit["limit"], 5000)

    def test_kvstore(self):
        self.assertEqual(
            gh.official_master_sha, self.rundb.kvstore["official_master_sha"]
        )
        self.rundb.update_books()
        self.assertEqual(self.rundb.books, self.rundb.kvstore["books"])
        # No need to manually delete kvstore or books; tearDown will handle restoration

    def test_download(self):
        books = json.loads(
            gh.download_from_github(
                "books.json",
                repo="books",
                method="api",
            ).decode()
        )
        # test passes if no exception is raised
        books_schema.validate(books)
        books1 = json.loads(
            gh.download_from_github(
                "books.json",
                repo="books",
                method="raw",
            ).decode()
        )
        self.assertEqual(books, books1)

    def test_sha(self):
        def key(sha1, sha2):
            return gh.compare_sha.key(gh.compare_sha, (), {"sha1": sha1, "sha2": sha2})

        # hard coded sha since the sf_10 tag is frozen forever
        self.assertEqual(self.sf10_sha, "b4c239b625285307c5871f1104dc3fb80aa6d5d2")

        master_sha = gh.get_commit()["sha"]
        self.assertEqual(master_sha, gh.official_master_sha)

        self.assertNotIn(key(self.sf10_sha, master_sha), gh._lru_cache)
        self.assertNotIn(key(master_sha, self.sf10_sha), gh._lru_cache)

        self.assertTrue(gh.is_ancestor(sha1=self.sf10_sha, sha2=master_sha))
        self.assertFalse(gh.is_ancestor(sha1=master_sha, sha2=self.sf10_sha))

        self.assertIn(key(self.sf10_sha, master_sha), gh._lru_cache)
        self.assertIn(key(master_sha, self.sf10_sha), gh._lru_cache)

        self.assertTrue(gh.is_master(master_sha))
        self.assertTrue(gh.is_master(self.sf10_sha))

    def test_is_master(self):
        def key(sha):
            return gh._is_master.key(gh._is_master, (sha,), {})

        # fake official_master_sha
        gh.official_master_sha = self.official_master_hat_sha
        with self.assertRaises(requests.HTTPError):
            gh.get_merge_base_commit(sha1=self.dummy_sha, sha2=gh.official_master_sha)
        self.assertFalse(gh.is_master(self.dummy_sha))
        # dummy_sha "has been deleted"
        self.assertFalse(gh._lru_cache[key(self.dummy_sha)])

        self.assertTrue(gh.is_master(self.official_master_hathat_sha))
        # once master, forever master
        self.assertTrue(gh._lru_cache[key(self.official_master_hathat_sha)])

        # test passes if no exception is raised
        gh.get_merge_base_commit(sha1=self.tools_sha, sha2=gh.official_master_sha)
        self.assertFalse(gh.is_master(self.tools_sha))
        # tools_sha will never become master
        self.assertFalse(gh._lru_cache[key(self.tools_sha)])

        # note that we faked gh.official_master_sha above
        self.assertFalse(gh.is_master(self.saved_official_master_sha))
        # this one may still become "master"
        self.assertNotIn(key(self.saved_official_master_sha), gh._lru_cache)

    def tearDown(self):
        if hasattr(self.rundb, "books"):
            del self.rundb.books
        self.rundb.kvstore.pop("books", None)
        gh.clear_api_cache()
        gh.official_master_sha = self.saved_official_master_sha

    @classmethod
    def tearDownClass(cls):
        cls.rundb.db.kvstore.drop()


class RepoSchemaValidationTests(unittest.TestCase):
    def test_github_repo_input_accepts_trailing_slash(self):
        github_repo_input.validate("https://github.com/official-stockfish/Stockfish/")

    def test_github_repo_rejects_trailing_slash(self):
        with self.assertRaises(ValidationError):
            github_repo.validate("https://github.com/official-stockfish/Stockfish/")


class MasterInfoRobustnessTests(unittest.TestCase):
    def test_get_master_info_returns_stable_shape_on_exception(self):
        with mock.patch(
            "fishtest.views.gh.get_commits",
            side_effect=requests.exceptions.ConnectionError("boom"),
        ):
            info = get_master_info(ignore_rate_limit=True)
        self.assertIsInstance(info, dict)
        self.assertIn("bench", info)
        self.assertIn("message", info)
        self.assertIn("date", info)
        self.assertIsNone(info["bench"])

    def test_get_master_info_handles_unexpected_payload_shapes(self):
        for payload in ({"message": "API rate limit exceeded"}, [], None):
            with mock.patch("fishtest.views.gh.get_commits", return_value=payload):
                info = get_master_info(ignore_rate_limit=True)
            self.assertIsInstance(info, dict)
            self.assertIn("bench", info)
            self.assertIn("message", info)
            self.assertIn("date", info)

    def test_get_master_info_ignores_malformed_entries_in_commit_list(self):
        payload = [
            {
                "commit": {
                    "message": "Title without bench",
                    "committer": {"date": "2026-02-24T12:00:00Z"},
                }
            },
            {},  # malformed entry should be ignored
            {
                "commit": {
                    "message": "Some text\nBench 1234567",
                    "committer": {"date": "2026-02-24T12:05:00Z"},
                }
            },
        ]
        with mock.patch("fishtest.views.gh.get_commits", return_value=payload):
            info = get_master_info(ignore_rate_limit=True)

        self.assertEqual(info["bench"], "1234567")


class GetShaRobustnessTests(unittest.TestCase):
    def test_get_sha_handles_non_dict_payload(self):
        with mock.patch(
            "fishtest.views.gh.get_commit",
            return_value=None,
        ):
            sha, message = get_sha("master", "https://github.com/user/Stockfish")

        self.assertEqual(sha, "")
        self.assertEqual(message, "")

    def test_get_sha_handles_missing_or_invalid_sha(self):
        with mock.patch(
            "fishtest.views.gh.get_commit",
            return_value={"commit": {"message": "hello"}},
        ):
            sha, message = get_sha("master", "https://github.com/user/Stockfish")

        self.assertEqual(sha, "")
        self.assertEqual(message, "")

    def test_get_sha_handles_missing_commit_message(self):
        with mock.patch(
            "fishtest.views.gh.get_commit",
            return_value={"sha": "a" * 40, "commit": {}},
        ):
            sha, message = get_sha("master", "https://github.com/user/Stockfish")

        self.assertEqual(sha, "a" * 40)
        self.assertEqual(message, "")

    def test_get_sha_handles_non_string_message(self):
        with mock.patch(
            "fishtest.views.gh.get_commit",
            return_value={"sha": "b" * 40, "commit": {"message": None}},
        ):
            sha, message = get_sha("master", "https://github.com/user/Stockfish")

        self.assertEqual(sha, "b" * 40)
        self.assertEqual(message, "")


class RepoCanonicalizationTests(unittest.TestCase):
    repo_url = "https://github.com/official-stockfish/Stockfish"

    def tearDown(self):
        gh.clear_api_cache()

    def test_canonicalize_repo_url_strips_trailing_slash(self):
        self.assertEqual(
            gh.canonicalize_repo_url(self.repo_url + "/"),
            self.repo_url,
        )
        self.assertEqual(gh.canonicalize_repo_url(self.repo_url), self.repo_url)
        self.assertEqual(gh.canonicalize_repo_url(""), "")
        self.assertIsNone(gh.canonicalize_repo_url(None))

    def test_normalize_repo_returns_slash_free_url(self):
        response = mock.Mock()
        response.url = self.repo_url + "/"

        with mock.patch("fishtest.github_api.call", return_value=response) as call:
            normalized = gh.normalize_repo(self.repo_url + "/")

        self.assertEqual(normalized, self.repo_url)
        call.assert_called_once_with(
            self.repo_url,
            _method="HEAD",
            timeout=gh.TIMEOUT,
            allow_redirects=True,
            _ignore_rate_limit=True,
        )
        response.raise_for_status.assert_called_once_with()

    def test_normalize_repo_cache_key_canonicalizes_trailing_slash(self):
        response = mock.Mock()
        response.url = self.repo_url

        with mock.patch("fishtest.github_api.call", return_value=response) as call:
            normalized_with_slash = gh.normalize_repo(self.repo_url + "/")
            normalized_without_slash = gh.normalize_repo(self.repo_url)

        self.assertEqual(normalized_with_slash, self.repo_url)
        self.assertEqual(normalized_without_slash, self.repo_url)
        self.assertEqual(call.call_count, 1)

        key_with_slash = gh.normalize_repo.key(
            gh.normalize_repo,
            (self.repo_url + "/",),
            {},
        )
        key_without_slash = gh.normalize_repo.key(
            gh.normalize_repo,
            (self.repo_url,),
            {},
        )
        self.assertEqual(key_with_slash, key_without_slash)


class ApiCacheRestoreTests(unittest.TestCase):
    """The stored cache is restored through its schema, not a chain of probes."""

    def _restore(self, stored):
        kvstore = {"github_api_cache": stored} if stored is not _MISSING else {}
        old_kvstore, old_initialized = gh._kvstore, gh._api_initialized
        try:
            gh.clear_api_cache()
            gh.init(kvstore, None, refresh_master_sha=False)
            return dict(gh._lru_cache.items())
        finally:
            gh.clear_api_cache()
            gh._kvstore, gh._api_initialized = old_kvstore, old_initialized

    def test_a_well_formed_cache_is_restored(self):
        stored = {
            "version": gh.GITHUB_API_VERSION,
            "lru_cache": [[["normalize_repo", "https://github.com/a/b"], "value"]],
        }
        self.assertEqual(
            self._restore(stored),
            {("normalize_repo", "https://github.com/a/b"): "value"},
        )

    def test_a_cache_the_schema_refuses_leaves_an_empty_cache(self):
        version = gh.GITHUB_API_VERSION
        for stored in (
            _MISSING,
            "not a document",
            {"version": version},
            {"version": version, "lru_cache": "not a list"},
            {"version": version, "lru_cache": [["only-one-element"]]},
            {"version": version, "lru_cache": [["not-a-key-sequence", "v"]]},
            {"version": version + 1, "lru_cache": []},  # a different version
        ):
            self.assertEqual(self._restore(stored), {}, repr(stored))

    def test_a_refused_cache_reports_its_first_failures(self):
        # The cache holds any number of entries, so the printed report lists
        # the full report's first failures, not one line per broken entry.
        stored = {
            "version": gh.GITHUB_API_VERSION,
            "lru_cache": [["not-a-key-sequence", "v"]] * 1000,
        }
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(self._restore(stored), {})
        self.assertIn(f"(stopped at limit={REPORT_LIMIT}):", printed.getvalue())

    def test_the_restored_cache_survives_a_save_round_trip(self):
        kvstore = {}
        old_kvstore, old_initialized = gh._kvstore, gh._api_initialized
        try:
            gh._kvstore, gh._api_initialized = kvstore, True
            gh.clear_api_cache()
            gh._lru_cache[("normalize_repo", "https://github.com/a/b")] = "value"
            gh.save()
        finally:
            gh._kvstore, gh._api_initialized = old_kvstore, old_initialized
        self.assertEqual(
            self._restore(kvstore["github_api_cache"]),
            {("normalize_repo", "https://github.com/a/b"): "value"},
        )


class GitHubApiRetryTests(unittest.TestCase):
    def _run_call_with_side_effect(self, side_effect):
        old_initialized = gh._api_initialized
        try:
            gh._api_initialized = True
            with (
                mock.patch(
                    "fishtest.github_api.requests.request",
                    side_effect=side_effect,
                ) as req,
                mock.patch("fishtest.github_api.time.sleep") as _sleep,
            ):
                r = gh.call("https://api.github.com/rate_limit", timeout=0.01)
            return r, req.call_count
        finally:
            gh._api_initialized = old_initialized

    def test_call_retries_once_on_connection_error_for_get(self):
        ok_response = requests.Response()
        ok_response.status_code = 200
        ok_response._content = b"ok"
        ok_response.headers = {
            # Avoid mutating module-level rate-limit globals in this test.
            "X-RateLimit-Resource": "test",
        }

        r, call_count = self._run_call_with_side_effect(
            [requests.exceptions.ConnectionError("drop"), ok_response]
        )

        self.assertEqual(r.status_code, 200)
        self.assertEqual(call_count, 2)

    def test_call_retries_once_on_transient_5xx_for_get(self):
        bad_response = requests.Response()
        bad_response.status_code = 502
        bad_response._content = b"bad gateway"
        bad_response.headers = {
            "X-RateLimit-Resource": "test",
        }

        ok_response = requests.Response()
        ok_response.status_code = 200
        ok_response._content = b"ok"
        ok_response.headers = {
            "X-RateLimit-Resource": "test",
        }

        r, call_count = self._run_call_with_side_effect([bad_response, ok_response])

        self.assertEqual(r.status_code, 200)
        self.assertEqual(call_count, 2)


class GitHubApiTokenTests(unittest.TestCase):
    def _authorization(self, environ):
        response = requests.Response()
        response.status_code = 200
        response.headers = {"X-RateLimit-Resource": "test"}
        old_initialized = gh._api_initialized
        try:
            gh._api_initialized = True
            with (
                mock.patch.dict(os.environ, environ, clear=True),
                mock.patch(
                    "fishtest.github_api.requests.request",
                    return_value=response,
                ) as req,
            ):
                gh.call("https://api.github.com/rate_limit", timeout=0.01)
        finally:
            gh._api_initialized = old_initialized
        return req.call_args.kwargs["headers"].get("Authorization")

    def test_call_sends_the_token_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "fishtest.gh-token").write_text(
                "credential-token\n", encoding="utf-8"
            )
            authorization = self._authorization(
                {"CREDENTIALS_DIRECTORY": directory, "GH_TOKEN": "variable-token"}
            )
        self.assertEqual(authorization, "Bearer credential-token")

    def test_call_sends_the_token_variable(self):
        self.assertEqual(
            self._authorization({"GH_TOKEN": "variable-token"}),
            "Bearer variable-token",
        )

    def test_call_sends_no_empty_token(self):
        self.assertIsNone(self._authorization({"GH_TOKEN": ""}))


if __name__ == "__main__":
    unittest.main()
