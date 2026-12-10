# ruff: noqa: ANN201, D100, D101, D102
import base64
import gzip
import hashlib
import string
import tempfile
import threading
import unittest
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_support
from bson.objectid import ObjectId
from fastapi import HTTPException
from ui_user_test_case import UiUserTestCase

from fishtest import nets
from fishtest.api import UserApi
from fishtest.constants import API_TOKEN_SCOPES
from fishtest.http.boundary import ApiTokenRateLimit
from fishtest.http.cookie_session import SESSION_COOKIE_NAME
from fishtest.http.settings import (
    ANONYMOUS_RUN_MAX_AGE_DAYS,
    API_TOKEN_DEFAULT_LIFETIME_DAYS,
    API_TOKEN_LIFETIMES_DAYS,
    FAILED_LOGIN_BURST,
)
from fishtest.userdb import API_TOKEN_SHAPE as TOKEN_RE
from fishtest.userdb import is_api_token
from utils import create_indexes, delta_update_users

OLD_RUN_ID = str(
    ObjectId.from_datetime(
        datetime.now(UTC) - timedelta(days=ANONYMOUS_RUN_MAX_AGE_DAYS + 1)
    )
)


def documented_checksum(random_part):
    """Return the checksum the API reference describes."""
    alphabet = string.digits + string.ascii_uppercase + string.ascii_lowercase
    number = zlib.crc32(random_part.encode())
    checksum = ""
    for _ in range(6):
        number, digit = divmod(number, 62)
        checksum = alphabet[digit] + checksum
    return checksum


def setUpModule():
    # The index script opens a client when it is imported.
    unittest.addModuleCleanup(create_indexes.conn.close)


class _TokenTestCase(UiUserTestCase):
    def setUp(self):
        self.client = test_support.make_test_client(
            rundb=self.rundb,
            include_api=True,
            include_views=True,
        )
        self._ensure_user_can_login()
        self.userdb = self.rundb.userdb
        self.userdb.clear_cache()

    def tearDown(self):
        self.userdb.api_tokens.delete_many({})
        self.userdb.clear_cache()

    def bearer(self, token):
        return {"Authorization": f"Bearer {token}"}

    def create_token(self, username=None, scope="read"):
        return self.userdb.create_api_token(
            username or self.username,
            scope,
            API_TOKEN_DEFAULT_LIFETIME_DAYS,
        )

    def stored(self, username=None, scope="read"):
        return self.userdb.get_api_tokens(username or self.username).get(scope)

    def expire_in_database(self, username):
        self.userdb.api_tokens.update_one(
            {"username": username},
            {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}},
        )

    def set_approver(self, username, *, approver):
        # A write to the database, as the user management page makes.
        change = "$addToSet" if approver else "$pull"
        self.userdb.users.update_one(
            {"username": username},
            {change: {"groups": "group:approvers"}},
        )
        self.userdb.clear_cache()
        if approver:
            self.addCleanup(self.set_approver, username, approver=False)

    def approve(self, username):
        self.userdb.users.update_one(
            {"username": username},
            {"$set": {"pending": False}},
        )

    def set_blocked_in_database(self, username, *, blocked):
        # A write that does not go through the app, such as one from a mongo shell.
        self.userdb.users.update_one(
            {"username": username},
            {"$set": {"blocked": blocked}},
        )
        if not blocked:
            # The blocked-user caches would keep the block for up to 2 s and end
            # the session of the next test that logs this user in.
            test_support.forget_blocked_users(self.userdb)


class TestApiTokenStore(_TokenTestCase):
    username = "TestTokenStoreUser"

    def test_token_identifies_its_user(self):
        token = self.create_token()
        self.assertRegex(token, TOKEN_RE)
        self.assertEqual(self.userdb.api_token_grant(token), (self.username, "read"))

    def test_only_the_hash_is_stored(self):
        token = self.create_token()
        record = self.stored(self.username)
        self.assertNotIn(token, str(record))
        self.assertEqual(
            set(record),
            {"_id", "token_hash", "username", "scope", "created_at", "expires_at"},
        )

    def test_each_scope_has_a_token_of_its_own(self):
        reader = self.create_token()
        writer = self.create_token(scope="write")
        self.assertEqual(self.userdb.api_token_grant(writer), (self.username, "write"))
        new_reader = self.create_token()
        self.assertIsNone(self.userdb.api_token_grant(reader))
        self.assertEqual(
            self.userdb.api_token_grant(new_reader), (self.username, "read")
        )
        self.assertEqual(self.userdb.api_token_grant(writer), (self.username, "write"))
        self.assertEqual(
            set(self.userdb.get_api_tokens(self.username)), {"read", "write"}
        )

    def test_revoking_a_scope_keeps_the_other(self):
        reader = self.create_token()
        writer = self.create_token(scope="write")
        with patch("builtins.print") as printed:
            self.assertTrue(self.userdb.revoke_api_token(self.username, scope="read"))
        self.assertIsNone(self.userdb.api_token_grant(reader))
        self.assertEqual(self.userdb.api_token_grant(writer), (self.username, "write"))
        printed.assert_called_once_with(
            f"API token revoked for user: {self.username}, scope: read", flush=True
        )

    def test_a_scope_outside_the_set_stores_nothing(self):
        for scope in ("Admin", "READ", "read write"):
            with self.subTest(scope=scope):
                self.assertIsNone(self.create_token(scope=scope))
        self.assertEqual(self.userdb.get_api_tokens(self.username), {})

    def test_only_an_approver_holds_an_admin_token(self):
        self.assertIsNone(self.create_token(scope="admin"))
        self.set_approver(self.username, approver=True)
        token = self.create_token(scope="admin")
        self.assertEqual(self.userdb.api_token_grant(token), (self.username, "admin"))

    def test_an_admin_token_ends_when_its_user_leaves_the_approvers(self):
        self.set_approver(self.username, approver=True)
        admin = self.create_token(scope="admin")
        reader = self.create_token()
        self.set_approver(self.username, approver=False)
        with patch("builtins.print") as printed:
            self.assertIsNone(self.userdb.api_token_grant(admin))
        self.assertIsNone(self.stored(scope="admin"))
        self.assertEqual(self.userdb.api_token_grant(reader), (self.username, "read"))
        printed.assert_called_once_with(
            f"API token revoked for user: {self.username}, scope: admin", flush=True
        )

    def test_new_token_replaces_the_old_one(self):
        old = self.create_token()
        new = self.create_token()
        self.assertIsNone(self.userdb.api_token_grant(old))
        self.assertEqual(self.userdb.api_token_grant(new), (self.username, "read"))
        self.assertEqual(
            self.userdb.api_tokens.count_documents({"username": self.username}),
            1,
        )

    def test_revoked_token_is_refused(self):
        token = self.create_token()
        self.userdb.revoke_api_token(self.username)
        self.assertIsNone(self.userdb.api_token_grant(token))

    def test_blocked_or_pending_user_is_refused(self):
        token = self.create_token()
        for field in ("blocked", "pending"):
            with self.subTest(field=field):
                user = self.userdb.get_user(self.username)
                user[field] = True
                self.userdb.save_user(user)
                self.assertIsNone(self.userdb.api_token_grant(token))
                user[field] = False
                self.userdb.save_user(user)

    def test_block_reaches_every_instance_at_once(self):
        # Another instance holds a cached user record for up to 120 s.
        token = self.create_token()
        self.userdb.get_user(self.username)
        self.userdb.users.update_one(
            {"username": self.username},
            {"$set": {"blocked": True}},
        )
        try:
            self.assertIsNone(self.userdb.api_token_grant(token))
        finally:
            self.userdb.users.update_one(
                {"username": self.username},
                {"$set": {"blocked": False}},
            )

    def test_removed_user_loses_the_token(self):
        username = f"{self.username}Removed"
        self.userdb.create_user(
            username,
            "test-token-password",
            "token-removed@example.com",
            self.tests_repo,
        )
        self.approve(username)
        token = self.create_token(username)
        self.userdb.remove_user(self.userdb.get_user(username), self.username)
        self.assertIsNone(self.stored(username))
        self.assertIsNone(self.userdb.api_token_grant(token))

    def test_block_outside_the_app_removes_the_token_at_its_next_use(self):
        token = self.create_token()
        self.set_blocked_in_database(self.username, blocked=True)
        try:
            self.assertIsNone(self.userdb.api_token_grant(token))
            self.assertIsNone(self.stored(self.username))
        finally:
            self.set_blocked_in_database(self.username, blocked=False)
        self.assertIsNone(self.userdb.api_token_grant(token))

    def test_blocked_user_cannot_create_a_token(self):
        self.set_blocked_in_database(self.username, blocked=True)
        try:
            self.assertIsNone(self.create_token())
            self.assertIsNone(self.stored(self.username))
        finally:
            self.set_blocked_in_database(self.username, blocked=False)

    def test_token_stops_working_when_it_expires(self):
        token = self.create_token()
        self.assertEqual(self.userdb.api_token_grant(token), (self.username, "read"))
        self.expire_in_database(self.username)
        self.assertIsNone(self.userdb.api_token_grant(token))

    def test_first_use_is_recorded(self):
        token = self.create_token()
        self.assertNotIn("last_used_at", self.stored(self.username))
        self.userdb.api_token_grant(token)
        last_used = self.stored(self.username)["last_used_at"]
        self.assertLess(datetime.now(UTC) - last_used, timedelta(minutes=1))

    def test_last_use_is_written_at_most_once_an_hour(self):
        token = self.create_token()
        for age, rewritten in (
            (timedelta(minutes=59), False),
            (timedelta(hours=2), True),
        ):
            with self.subTest(age=age):
                stored = datetime.now(UTC).replace(microsecond=0) - age
                self.userdb.api_tokens.update_one(
                    {"username": self.username},
                    {"$set": {"last_used_at": stored}},
                )
                self.userdb.api_token_grant(token)
                last_used = self.stored(self.username)["last_used_at"]
                self.assertEqual(last_used != stored, rewritten)

    def test_refused_token_records_no_use(self):
        token = self.create_token()
        self.set_blocked_in_database(self.username, blocked=True)
        try:
            self.userdb.api_token_grant(token)
        finally:
            self.set_blocked_in_database(self.username, blocked=False)
        self.create_token()
        self.assertNotIn("last_used_at", self.stored(self.username))

    def test_each_lifetime_sets_the_expiry(self):
        for days in API_TOKEN_LIFETIMES_DAYS:
            with self.subTest(days=days):
                self.userdb.create_api_token(self.username, "read", days)
                record = self.stored(self.username)
                self.assertEqual(
                    record["expires_at"] - record["created_at"],
                    timedelta(days=days),
                )

    def test_expired_tokens_are_deleted_by_an_index(self):
        try:
            with patch.object(create_indexes, "db", self.userdb.db):
                create_indexes.create_api_tokens_indexes()
            indexes = self.userdb.api_tokens.index_information()
        finally:
            self.userdb.api_tokens.drop_indexes()
        ttl = [index for index in indexes.values() if "expireAfterSeconds" in index]
        self.assertEqual(len(ttl), 1)
        self.assertEqual(ttl[0]["key"], [("expires_at", 1)])
        self.assertEqual(ttl[0]["expireAfterSeconds"], 0)
        unique = [index["key"] for index in indexes.values() if index.get("unique")]
        self.assertIn([("username", 1), ("scope", 1)], unique)

    def test_revoke_removes_every_row_of_a_user(self):
        # Without the unique index, concurrent creates can leave two.
        self.create_token()
        record = self.stored(self.username)
        record.pop("_id")
        record["token_hash"] = "0" * 64
        self.userdb.api_tokens.insert_one(record)
        self.assertTrue(self.userdb.revoke_api_token(self.username))
        self.assertIsNone(self.stored(self.username))
        self.assertFalse(self.userdb.revoke_api_token(self.username))

    def test_create_and_revoke_are_logged_without_the_token(self):
        with patch("builtins.print") as printed:
            token = self.create_token()
            self.userdb.revoke_api_token(self.username)
        lines = [str(call.args[0]) for call in printed.call_args_list]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIn(self.username, line)
            self.assertNotIn(token, line)

    def test_idle_user_cleanup_removes_the_token(self):
        # The script deletes users directly, and the name can be registered again.
        username = f"{self.username}Idle"
        self.userdb.create_user(
            username,
            "test-token-password",
            "token-idle@example.com",
            self.tests_repo,
        )
        self.userdb.users.update_one(
            {"username": username},
            {
                "$set": {
                    "registration_time": datetime.now(UTC) - timedelta(days=30),
                },
            },
        )
        self.approve(username)
        token = self.create_token(username)
        delta_update_users.cleanup_users(self.rundb)
        self.assertIsNone(self.userdb.users.find_one({"username": username}))
        self.assertIsNone(self.stored(username))
        self.assertIsNone(self.userdb.api_token_grant(token))

    def test_token_has_the_documented_format(self):
        token = self.create_token()
        self.assertRegex(token, r"^fst_[0-9A-Za-z]{49}$")
        self.assertEqual(token[47:], documented_checksum(token[4:47]))

    def test_one_changed_character_fails_the_checksum(self):
        token = self.create_token()
        for position in range(4, len(token)):
            changed = "1" if token[position] == "0" else "0"
            with self.subTest(position=position):
                self.assertFalse(
                    is_api_token(token[:position] + changed + token[position + 1 :]),
                )

    def test_junk_and_a_failed_checksum_read_nothing(self):
        token = self.create_token()
        failed_checksum = token[:-1] + ("1" if token[-1] == "0" else "0")
        junk = (
            "",
            "abc",
            "fst_short",
            f"xxx_{'a' * 49}",
            f"fst_{'a' * 50}",
            f"fst_{'a-' * 21}a",
            failed_checksum,
        )
        with patch.object(self.userdb, "api_tokens") as api_tokens:
            for value in junk:
                with self.subTest(token=value):
                    self.assertIsNone(self.userdb.api_token_grant(value))
            api_tokens.find_one.assert_not_called()


class TestApiTokenRequests(_TokenTestCase):
    username = "TestTokenRequestUser"

    def test_token_opens_the_login_only_json(self):
        headers = self.bearer(self.create_token())
        run_id = self._create_run()
        # 404: past the gate, and the run has no such task or the id no such run.
        for path in (f"/api/get_run/{OLD_RUN_ID}", f"/api/get_elo/{OLD_RUN_ID}"):
            with self.subTest(path=path):
                response = self.client.get(path, headers=headers)
                self.assertEqual(response.status_code, 404)
        response = self.client.get(f"/api/get_task/{run_id}/0", headers=headers)
        self.assertEqual(response.status_code, 404)
        response = self.client.post("/api/actions", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)

    def test_write_and_admin_tokens_also_read(self):
        self.set_approver(self.username, approver=True)
        for scope in ("write", "admin"):
            with self.subTest(scope=scope):
                headers = self.bearer(self.create_token(scope=scope))
                # 404: past the gate, and the database holds no such run.
                response = self.client.get(
                    f"/api/get_run/{OLD_RUN_ID}", headers=headers
                )
                self.assertEqual(response.status_code, 404)
                response = self.client.post("/api/actions", json={}, headers=headers)
                self.assertEqual(response.status_code, 200)

    def limit(self, *, burst):
        # A clock that stands still, so no allowance comes back.
        return patch(
            "fishtest.http.boundary.api_token_rate_limit",
            ApiTokenRateLimit(1.0, burst, clock=lambda: 0.0),
        )

    def test_token_past_its_burst_is_answered_429(self):
        headers = self.bearer(self.create_token())
        path = f"/api/get_run/{OLD_RUN_ID}"
        with self.limit(burst=2):
            statuses = [self.client.get(path, headers=headers) for _ in range(3)]
        self.assertEqual([r.status_code for r in statuses], [404, 404, 429])
        refused = statuses[-1]
        self.assertEqual(refused.headers["retry-after"], "1")
        self.assertEqual(refused.headers["cache-control"], "no-store")
        self.assertIn("Too many requests", refused.json()["error"])

    def test_limit_counts_each_user_apart(self):
        headers = self.bearer(self.create_token())
        other = f"{self.username}Other"
        test_support.ensure_active_user(self.userdb, other)
        self.addCleanup(self.userdb.users.delete_one, {"username": other})
        other_headers = self.bearer(self.create_token(other))
        path = f"/api/get_run/{OLD_RUN_ID}"
        with self.limit(burst=1):
            self.assertEqual(self.client.get(path, headers=headers).status_code, 404)
            self.assertEqual(self.client.get(path, headers=headers).status_code, 429)
            response = self.client.get(path, headers=other_headers)
            self.assertEqual(response.status_code, 404)

    def test_limit_counts_only_requests_that_need_a_login(self):
        headers = self.bearer(self.create_token())
        run_id = self._create_run()
        with self.limit(burst=1):
            for _ in range(3):
                response = self.client.get(f"/api/get_run/{run_id}", headers=headers)
                self.assertEqual(response.status_code, 200)
            response = self.client.get(f"/api/get_run/{OLD_RUN_ID}", headers=headers)
            self.assertEqual(response.status_code, 404)

    def test_a_session_spends_the_users_limit(self):
        self._login_user()
        with self.limit(burst=1):
            response = self.client.get(f"/api/get_run/{OLD_RUN_ID}")
            self.assertEqual(response.status_code, 404)
            response = self.client.get(f"/api/get_run/{OLD_RUN_ID}")
            self.assertEqual(response.status_code, 429)
            self.assertIn("retry-after", response.headers)
            self.assertEqual(response.headers["cache-control"], "no-store")
            # A request that needs no login spends nothing.
            response = self.client.get("/api/active_runs")
            self.assertEqual(response.status_code, 200)

    def test_scheme_is_case_insensitive(self):
        token = self.create_token()
        response = self.client.post(
            "/api/actions",
            json={},
            headers={"Authorization": f"bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)

    def test_anything_else_is_anonymous(self):
        token = self.create_token()
        unknown = f"fst_{'a' * 43}{documented_checksum('a' * 43)}"
        for headers in (
            {},
            self.bearer(unknown),
            self.bearer("junk"),
            {"Authorization": f"Basic {token}"},
            {"Authorization": token},
        ):
            with self.subTest(headers=headers):
                response = self.client.get(
                    f"/api/get_run/{OLD_RUN_ID}",
                    headers=headers,
                )
                self.assertEqual(response.status_code, 401)

    def test_query_string_is_not_a_credential(self):
        token = self.create_token()
        for name in ("token", "access_token", "api_token"):
            with self.subTest(name=name):
                response = self.client.get(
                    f"/api/get_run/{OLD_RUN_ID}?{name}={token}",
                )
                self.assertEqual(response.status_code, 401)

    def test_bad_token_keeps_public_data(self):
        response = self.client.get(
            f"/api/get_run/{self._create_run()}",
            headers=self.bearer("junk"),
        )
        self.assertEqual(response.status_code, 200)

    def test_public_requests_look_up_no_token(self):
        token = self.create_token()
        run_id = self._create_run()
        with patch.object(
            self.userdb,
            "api_token_grant",
            side_effect=AssertionError,
        ):
            response = self.client.get(
                f"/api/get_run/{run_id}",
                headers=self.bearer(token),
            )
            self.assertEqual(response.status_code, 200)
            response = self.client.post(
                "/api/actions",
                json={"run_id": run_id},
                headers=self.bearer(token),
            )
            self.assertEqual(response.status_code, 200)

    def test_token_does_not_open_pages(self):
        headers = self.bearer(self.create_token())
        response = self.client.get(
            "/tests/machines?q=abc",
            headers=headers,
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["location"].startswith("/login?next="))

    def test_token_does_not_work_for_a_worker_call(self):
        # Worker calls authenticate with the password in the body.
        headers = self.bearer(self.create_token())
        body = {
            "worker_info": {"username": self.username},
            "password": "wrong",
        }
        response = self.client.post(
            "/api/request_version",
            json=body,
            headers=headers,
        )
        self.assertEqual(response.status_code, 401)
        body["password"] = self.password
        response = self.client.post("/api/request_version", json=body)
        self.assertEqual(response.status_code, 200)


class TestApiTokenRevocationByHolder(_TokenTestCase):
    username = "TestTokenHolderUser"

    def revoke(self, body):
        return self.client.post("/api/revoke_token", content=body)

    def revoke_token(self, token):
        return self.client.post("/api/revoke_token", json={"token": token})

    def test_holder_ends_the_token_without_a_login(self):
        token = self.create_token()
        response = self.revoke_token(token)
        self.assertEqual((response.status_code, response.json()), (200, {}))
        self.assertIsNone(self.userdb.api_token_grant(token))
        response = self.client.get(
            f"/api/get_run/{OLD_RUN_ID}",
            headers=self.bearer(token),
        )
        self.assertEqual(response.status_code, 401)

    def test_unknown_token_gets_the_same_answer(self):
        token = self.create_token()
        self.revoke_token(token)
        response = self.revoke_token(token)
        self.assertEqual((response.status_code, response.json()), (200, {}))

    def test_junk_gets_the_same_answer_and_reads_nothing(self):
        token = self.create_token()
        failed_checksum = token[:-1] + ("1" if token[-1] == "0" else "0")
        with patch.object(self.userdb, "api_tokens") as api_tokens:
            for value in ("junk", failed_checksum):
                with self.subTest(token=value):
                    response = self.revoke_token(value)
                    self.assertEqual((response.status_code, response.json()), (200, {}))
            api_tokens.find_one_and_delete.assert_not_called()

    def test_only_the_presented_token_ends(self):
        other = f"{self.username}Other"
        test_support.ensure_active_user(self.userdb, other)
        self.addCleanup(self.userdb.users.delete_one, {"username": other})
        other_token = self.create_token(other)
        self.revoke_token(self.create_token())
        self.assertEqual(self.userdb.api_token_grant(other_token), (other, "read"))

    def test_revocation_is_logged_with_the_owner_and_without_the_token(self):
        token = self.create_token()
        with patch("builtins.print") as printed:
            self.revoke_token(token)
        line = printed.call_args.args[0]
        self.assertIn(self.username, line)
        self.assertNotIn(token, line)

    def test_body_that_is_not_one_token_is_refused(self):
        for body in (
            b"not json",
            b"[]",
            b"{}",
            b'{"token": 1}',
            b'{"token": "fst_x", "user": "x"}',
        ):
            with self.subTest(body=body):
                self.assertEqual(self.revoke(body).status_code, 400)

    def test_long_body_is_refused(self):
        response = self.revoke(b'{"token": "' + b"a" * 1024 + b'"}')
        self.assertEqual(response.status_code, 413)


class TestApiTokenNetUpload(_TokenTestCase):
    username = "TestTokenNetUser"

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.nets_dir = Path(directory.name)
        patcher = patch.object(nets, "NETS_DIR", self.nets_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.rundb.nndb.delete_many({})
        self.rundb.actiondb.actions.delete_many({"username": self.username})
        super().tearDown()

    def net(self, content=b"a net"):
        return f"nn-{hashlib.sha256(content).hexdigest()[:12]}.nnue", content

    def upload(self, name, content, headers):
        return self.client.post(
            f"/api/upload_net/{name}",
            content=content,
            headers={"Content-Type": "application/octet-stream", **headers},
        )

    def test_write_token_uploads_a_net(self):
        name, content = self.net()
        token = self.create_token(scope="write")
        response = self.upload(name, content, self.bearer(token))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {"name": name})
        self.assertEqual(response.headers["cache-control"], "no-store")
        stored = self.nets_dir / f"{name}.gz"
        self.assertEqual(gzip.decompress(stored.read_bytes()), content)
        self.assertEqual(self.rundb.get_nn(name)["user"], self.username)

    def test_admin_token_uploads_a_net(self):
        self.set_approver(self.username, approver=True)
        name, content = self.net()
        token = self.create_token(scope="admin")
        response = self.upload(name, content, self.bearer(token))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.rundb.get_nn(name)["user"], self.username)

    def test_an_upload_past_the_instances_slots_is_refused_unread(self):
        name, content = self.net()
        token = self.create_token(scope="write")
        with patch.object(nets, "_upload_slots", threading.BoundedSemaphore(1)):
            nets._upload_slots.acquire()
            response = self.upload(name, content, self.bearer(token))
        self.assertEqual(response.status_code, 503)
        self.assertIn("storing other nets", response.json()["error"])
        self.assertIsNone(self.rundb.get_nn(name))

    def test_read_token_uploads_nothing(self):
        name, content = self.net()
        response = self.upload(name, content, self.bearer(self.create_token()))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.headers["www-authenticate"],
            'Bearer error="insufficient_scope", scope="write"',
        )
        self.assertIsNone(self.rundb.get_nn(name))
        self.assertEqual(list(self.nets_dir.iterdir()), [])

    def test_session_uploads_nothing(self):
        self._login_user()
        name, content = self.net()
        response = self.upload(name, content, {})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertIsNone(self.rundb.get_nn(name))

    def test_refused_token_uploads_nothing(self):
        name, content = self.net()
        for value in ("junk", "fst_" + "A" * 49):
            with self.subTest(token=value):
                response = self.upload(name, content, self.bearer(value))
                self.assertEqual(response.status_code, 401)
                self.assertEqual(
                    response.headers["www-authenticate"],
                    'Bearer error="invalid_token"',
                )
        self.assertIsNone(self.rundb.get_nn(name))

    def test_a_refused_net_answers_its_status(self):
        headers = self.bearer(self.create_token(scope="write"))
        name, content = self.net()
        response = self.upload("nn-0123456789ab.nnue", content, headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Wrong SHA256 hash", response.json()["error"])
        self.assertEqual(self.upload(name, content, headers).status_code, 201)
        response = self.upload(name, content, headers)
        self.assertEqual(response.status_code, 409)
        self.assertIn("already exists", response.json()["error"])

    def test_a_net_at_the_size_limit_is_refused_unread(self):
        headers = self.bearer(self.create_token(scope="write"))
        name, content = self.net(b"x" * 8)
        with patch("fishtest.api.NETWORK_SIZE_MAX", len(content)):
            response = self.upload(name, content, headers)
        self.assertEqual(response.status_code, 413)
        self.assertIsNone(self.rundb.get_nn(name))
        self.assertEqual(list(self.nets_dir.iterdir()), [])

    def test_an_upload_spends_the_rate_limit(self):
        headers = self.bearer(self.create_token(scope="write"))
        name, content = self.net()
        with patch(
            "fishtest.http.boundary.api_token_rate_limit",
            ApiTokenRateLimit(1.0, 1, clock=lambda: 0.0),
        ):
            self.assertEqual(self.upload(name, content, headers).status_code, 201)
            other, other_content = self.net(b"another net")
            response = self.upload(other, other_content, headers)
        self.assertEqual(response.status_code, 429)
        self.assertIsNone(self.rundb.get_nn(other))


class TestMcpTokenCheck(_TokenTestCase):
    """The MCP route serves the same tokens /api accepts, and no others."""

    username = "TestTokenMcpUser"

    def setUp(self):
        super().setUp()
        from starlette.applications import Starlette
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        from fishtest.mcp.transport import RequireApiToken

        async def served(scope, receive, send):
            await PlainTextResponse("served")(scope, receive, send)

        _FastAPI, TestClient = test_support.require_fastapi()
        route = Route(
            "/mcp",
            endpoint=RequireApiToken(served, self.token_user),
            methods=["POST"],
        )
        self.mcp = TestClient(Starlette(routes=[route]))

    def token_user(self, token):
        grant = self.userdb.api_token_grant(token)
        return grant.username if grant else None

    def post(self, token):
        return self.mcp.post("/mcp", headers=self.bearer(token))

    def test_a_valid_token_is_served(self):
        token = self.create_token()
        response = self.post(token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "served")

    def test_a_token_of_any_scope_is_served(self):
        self.set_approver(self.username, approver=True)
        for scope in API_TOKEN_SCOPES:
            with self.subTest(scope=scope):
                response = self.post(self.create_token(scope=scope))
                self.assertEqual(response.status_code, 200)

    def test_refusal_names_the_page_that_creates_a_token(self):
        response = self.post("junk")
        self.assertEqual(response.status_code, 401)
        self.assertIn("/user", response.text)

    def test_user_past_the_limit_is_answered_429_on_both_routes(self):
        token = self.create_token()
        with patch(
            "fishtest.http.boundary.api_token_rate_limit",
            ApiTokenRateLimit(1.0, 1, clock=lambda: 0.0),
        ):
            self.assertEqual(self.post(token).status_code, 200)
            refused = self.post(token)
            response = self.client.get(
                f"/api/get_run/{OLD_RUN_ID}",
                headers=self.bearer(token),
            )
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.headers["retry-after"], "1")
        self.assertEqual(refused.headers["cache-control"], "no-store")
        self.assertEqual(response.status_code, 429)

    def test_a_token_that_ended_is_refused(self):
        token = self.create_token()
        self.expire_in_database(self.username)
        self.assertEqual(self.post(token).status_code, 401)
        token = self.create_token()
        self.userdb.revoke_api_token(self.username)
        response = self.post(token)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.headers["www-authenticate"], 'Bearer error="invalid_token"'
        )

    def test_the_token_of_a_blocked_or_pending_user_is_refused(self):
        for field in ("blocked", "pending"):
            with self.subTest(field=field):
                token = self.create_token()
                self.userdb.users.update_one(
                    {"username": self.username}, {"$set": {field: True}}
                )
                try:
                    self.assertEqual(self.post(token).status_code, 401)
                finally:
                    self.userdb.users.update_one(
                        {"username": self.username}, {"$set": {field: False}}
                    )

    def test_the_token_of_a_removed_user_is_refused(self):
        username = f"{self.username}Removed"
        self.userdb.create_user(
            username,
            "test-token-password",
            "token-mcp-removed@example.com",
            self.tests_repo,
        )
        self.approve(username)
        token = self.create_token(username)
        self.userdb.remove_user(self.userdb.get_user(username), self.username)
        self.assertEqual(self.post(token).status_code, 401)


class TestApiTokenProfilePage(_TokenTestCase):
    username = "TestTokenPageUser"

    def setUp(self):
        super().setUp()
        self._login_user()

    def client_without_session(self, path, headers):
        anonymous = test_support.make_test_client(
            rundb=self.rundb,
            include_api=True,
            include_views=True,
        )
        return anonymous.get(path, headers=headers).status_code

    def post_form(
        self,
        action,
        *,
        password=None,
        path="/user",
        lifetime=str(API_TOKEN_DEFAULT_LIFETIME_DAYS),
        scope="read",
    ):
        page = self.client.get(path)
        self.assertEqual(page.status_code, 200)
        data = {
            "csrf_token": test_support.extract_csrf_token(page.text),
            "api_token": action,
            "api_token_password": self.password if password is None else password,
            "api_token_scope": scope,
        }
        if lifetime is not None:
            data["api_token_lifetime"] = lifetime
        return self.client.post(path, data=data, follow_redirects=False)

    def test_page_starts_without_a_token(self):
        response = self.client.get("/user")
        self.assertIn('id="api_token_form"', response.text)
        self.assertIn("No token.", response.text)
        self.assertIn("Create token", response.text)
        self.assertNotIn('value="revoke"', response.text)

    def test_new_token_is_shown_once_and_works(self):
        response = self.post_form("create")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        token = TOKEN_RE.search(response.text).group(0)
        self.assertEqual(self.userdb.api_token_grant(token), (self.username, "read"))

        response = self.client.get("/user")
        self.assertNotIn(token, response.text)
        self.assertNotIn('id="new-api-token"', response.text)
        self.assertIn("Created: ", response.text)
        self.assertIn("Expires: ", response.text)
        self.assertIn('value="revoke"', response.text)

    def test_form_offers_admin_only_to_an_approver(self):
        text = self.client.get("/user").text
        self.assertIn('<option value="read">read</option>', text)
        self.assertIn('<option value="write">write</option>', text)
        self.assertNotIn('value="admin"', text)
        self.assertNotIn("<code>admin</code>", text)
        self.set_approver(self.username, approver=True)
        text = self.client.get("/user").text
        self.assertIn('<option value="admin">admin</option>', text)
        self.assertIn("An <code>admin</code> token also makes", text)

    def test_admin_token_from_the_form(self):
        response = self.post_form("create", scope="admin")
        self.assertIn("Only an approver holds an admin token", response.text)
        self.assertEqual(self.userdb.get_api_tokens(self.username), {})
        self.set_approver(self.username, approver=True)
        response = self.post_form("create", scope="admin")
        self.assertIn("Copy this <code>admin</code> token now.", response.text)
        token = TOKEN_RE.search(response.text).group(0)
        self.assertEqual(self.userdb.api_token_grant(token), (self.username, "admin"))

    def test_each_scope_gets_its_own_token_from_the_form(self):
        reader = TOKEN_RE.search(self.post_form("create").text).group(0)
        response = self.post_form("create", scope="write")
        writer = TOKEN_RE.search(response.text).group(0)
        self.assertIn("Copy this <code>write</code> token now.", response.text)
        self.assertEqual(self.userdb.api_token_grant(reader), (self.username, "read"))
        self.assertEqual(self.userdb.api_token_grant(writer), (self.username, "write"))
        self.assertEqual(response.text.count("Not used yet."), 2)

    def test_revoke_ends_only_the_chosen_scope(self):
        reader = self.create_token()
        writer = self.create_token(scope="write")
        response = self.post_form("revoke", scope="write")
        self.assertIn("API token revoked: write", response.text)
        self.assertIsNone(self.userdb.api_token_grant(writer))
        self.assertEqual(self.userdb.api_token_grant(reader), (self.username, "read"))

    def test_scope_outside_the_choices_creates_nothing(self):
        for scope in ("Admin", "", "read write"):
            with self.subTest(scope=scope):
                response = self.post_form("create", scope=scope)
                self.assertIn("Choose a token scope", response.text)
                self.assertEqual(self.userdb.get_api_tokens(self.username), {})

    def test_new_token_stays_out_of_the_session_cookie(self):
        response = self.post_form("create")
        token = TOKEN_RE.search(response.text).group(0)
        payload = self.client.cookies[SESSION_COOKIE_NAME].split(".", 1)[0]
        session = base64.b64decode(payload).decode()
        self.assertIn(self.username, session)
        self.assertNotIn(token, session)

    def test_wrong_password_changes_nothing(self):
        token = self.create_token()
        for action in ("create", "revoke"):
            with self.subTest(action=action):
                response = self.post_form(action, password="wrong")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Invalid password!", response.text)
                self.assertIsNone(TOKEN_RE.search(response.text))
                self.assertEqual(
                    self.userdb.api_token_grant(token), (self.username, "read")
                )

    def test_wrong_passwords_count_as_failed_logins(self):
        with patch("builtins.print"):
            for _ in range(FAILED_LOGIN_BURST):
                response = self.post_form("create", password="wrong")
                self.assertIn("Invalid password!", response.text)
            response = self.post_form("create")
        self.assertIn("Too many failed logins from this address.", response.text)
        self.assertIsNone(TOKEN_RE.search(response.text))
        self.assertEqual(self.userdb.get_api_tokens(self.username), {})

    def test_revoke_removes_the_token(self):
        token = self.create_token()
        response = self.post_form("revoke")
        self.assertEqual(response.status_code, 200)
        self.assertIn("API token revoked", response.text)
        self.assertIn("No token.", response.text)
        self.assertIsNone(self.userdb.api_token_grant(token))

    def test_unknown_action_changes_nothing(self):
        response = self.post_form("rotate")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.stored(self.username))

    def test_post_requires_csrf(self):
        response = self.client.post(
            "/user",
            data={"api_token": "create", "api_token_password": self.password},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.stored(self.username))

    def test_page_shows_the_last_use(self):
        token = self.create_token()
        self.assertIn("Not used yet.", self.client.get("/user").text)
        self.userdb.api_token_grant(token)
        text = self.client.get("/user").text
        self.assertIn("Last used: ", text)
        self.assertNotIn("Not used yet.", text)

    def test_expired_token_is_named_on_the_page(self):
        self.create_token()
        self.expire_in_database(self.username)
        self.assertIn("Expired: ", self.client.get("/user").text)

    def test_form_offers_each_lifetime_with_the_default_selected(self):
        text = self.client.get("/user").text
        for days in API_TOKEN_LIFETIMES_DAYS:
            with self.subTest(days=days):
                selected = (
                    " selected" if days == API_TOKEN_DEFAULT_LIFETIME_DAYS else ""
                )
                self.assertIn(f'<option value="{days}"{selected}>', text)

    def test_chosen_lifetime_sets_the_expiry(self):
        days = API_TOKEN_LIFETIMES_DAYS[0]
        self.post_form("create", lifetime=str(days))
        record = self.stored(self.username)
        self.assertEqual(
            record["expires_at"] - record["created_at"],
            timedelta(days=days),
        )

    def test_lifetime_outside_the_choices_creates_nothing(self):
        for lifetime in (None, "", "7", "abc", f"{API_TOKEN_DEFAULT_LIFETIME_DAYS}.0"):
            with self.subTest(lifetime=lifetime):
                response = self.post_form("create", lifetime=lifetime)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Choose a token lifetime", response.text)
                self.assertIsNone(TOKEN_RE.search(response.text))
                self.assertIsNone(self.stored(self.username))

    def test_anonymous_post_is_sent_to_login(self):
        self.client.cookies.clear()
        page = self.client.get("/login")
        response = self.client.post(
            "/user",
            data={
                "csrf_token": test_support.extract_csrf_token(page.text),
                "api_token": "create",
                "api_token_password": self.password,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["location"].startswith("/login?next="))
        self.assertIsNone(self.stored(self.username))

    def test_password_change_revokes_the_token(self):
        # Whoever knew the old password could have made the token.
        token = self.create_token()
        page = self.client.get("/user")
        new_password = "Corr3ct-H0rse-Battery-Staple-Zebra!"
        response = self.client.post(
            "/user",
            data={
                "csrf_token": test_support.extract_csrf_token(page.text),
                "user": self.username,
                "action": "password_update",
                "old_password": self.password,
                "password": new_password,
                "password2": new_password,
                "email": "",
                "tests_repo": self.tests_repo,
            },
            follow_redirects=False,
        )
        try:
            self.assertEqual(response.status_code, 302)
            self.assertIsNone(self.userdb.api_token_grant(token))
        finally:
            user = self.userdb.get_user(self.username)
            user["password"] = self.password
            self.userdb.save_user(user)

    def post_block(self, path, username, blocked):
        page = self.client.get(path)
        return self.client.post(
            path,
            data={
                "csrf_token": test_support.extract_csrf_token(page.text),
                "user": username,
                "blocked": blocked,
            },
            follow_redirects=False,
        )

    def test_block_revokes_the_token_for_good(self):
        other = f"{self.username}Blocked"
        self.userdb.create_user(
            other,
            "test-token-password",
            "token-blocked@example.com",
            self.tests_repo,
        )
        self.approve(other)
        token = self.create_token(other)
        headers = self.bearer(token)
        path = f"/api/get_run/{OLD_RUN_ID}"
        self.assertEqual(self.client_without_session(path, headers), 404)
        original_pending, original_groups = self._set_approver_state()
        try:
            user_path = f"/user/{other}"
            self.post_block(user_path, other, "1")
            self.assertTrue(self.userdb.users.find_one({"username": other})["blocked"])
            self.assertIsNone(self.stored(other))
            self.assertEqual(self.client_without_session(path, headers), 401)

            self.post_block(user_path, other, "0")
            self.assertFalse(self.userdb.users.find_one({"username": other})["blocked"])
            self.assertIsNone(self.stored(other))
            self.assertEqual(self.client_without_session(path, headers), 401)
        finally:
            self._restore_approver_state(original_pending, original_groups)
            self.userdb.users.delete_many({"username": other})

    def test_unblock_removes_a_token_that_a_block_outside_the_app_left(self):
        other = f"{self.username}Shell"
        self.userdb.create_user(
            other,
            "test-token-password",
            "token-shell@example.com",
            self.tests_repo,
        )
        self.approve(other)
        token = self.create_token(other)
        self.set_blocked_in_database(other, blocked=True)
        original_pending, original_groups = self._set_approver_state()
        try:
            self.post_block(f"/user/{other}", other, "0")
            self.assertFalse(self.userdb.users.find_one({"username": other})["blocked"])
            self.assertIsNone(self.userdb.api_token_grant(token))
        finally:
            self._restore_approver_state(original_pending, original_groups)
            self.userdb.users.delete_many({"username": other})

    def test_session_of_a_blocked_user_gets_no_token_from_the_form(self):
        # The middleware that ends the session caches its list for a moment, so a
        # request can still reach the form after the block.
        page = self.client.get("/user")
        self.set_blocked_in_database(self.username, blocked=True)
        try:
            self.client.post(
                "/user",
                data={
                    "csrf_token": test_support.extract_csrf_token(page.text),
                    "api_token": "create",
                    "api_token_password": self.password,
                },
                follow_redirects=False,
            )
            self.assertIsNone(self.stored(self.username))
        finally:
            self.set_blocked_in_database(self.username, blocked=False)

    def other_user_with_a_token(self):
        other = f"{self.username}Other"
        test_support.ensure_active_user(self.userdb, other)
        self.addCleanup(self.userdb.users.delete_many, {"username": other})
        return other, self.create_token(other)

    def as_approver(self):
        original_pending, original_groups = self._set_approver_state()
        self.addCleanup(
            self._restore_approver_state,
            original_pending,
            original_groups,
        )

    def post_revoke(self, path):
        page = self.client.get(path)
        return self.client.post(
            path,
            data={
                "csrf_token": test_support.extract_csrf_token(page.text),
                "api_token": "revoke",
            },
            follow_redirects=False,
        )

    def test_approver_sees_another_users_token_and_no_create_form(self):
        other, token = self.other_user_with_a_token()
        self.as_approver()
        text = self.client.get(f"/user/{other}").text
        self.assertIn("Created: ", text)
        self.assertIn("Not used yet.", text)
        self.assertIn('id="api_token_revoke_form"', text)
        self.assertNotIn('id="api_token_form"', text)
        self.assertNotIn(token, text)
        self.assertNotIn(self.stored(other)["token_hash"], text)

    def test_approver_revokes_every_token_of_another_user(self):
        other, token = self.other_user_with_a_token()
        writer = self.create_token(other, "write")
        self.as_approver()
        with patch("builtins.print") as printed:
            response = self.post_revoke(f"/user/{other}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("API tokens revoked", response.text)
        self.assertIn("No token.", response.text)
        self.assertIsNone(self.userdb.api_token_grant(token))
        self.assertIsNone(self.userdb.api_token_grant(writer))
        lines = [str(call.args[0]) for call in printed.call_args_list]
        self.assertIn(
            f"API token revoked for user: {other}, by: {self.username}", lines
        )

    def test_approver_page_without_a_token_offers_no_revoke(self):
        other = f"{self.username}Other"
        test_support.ensure_active_user(self.userdb, other)
        self.addCleanup(self.userdb.users.delete_many, {"username": other})
        self.as_approver()
        text = self.client.get(f"/user/{other}").text
        self.assertIn("No token.", text)
        self.assertNotIn('id="api_token_revoke_form"', text)

    def test_only_an_approver_revokes_another_users_token(self):
        other, token = self.other_user_with_a_token()
        page = self.client.get("/user")
        self.client.post(
            f"/user/{other}",
            data={
                "csrf_token": test_support.extract_csrf_token(page.text),
                "api_token": "revoke",
            },
            follow_redirects=False,
        )
        self.assertEqual(self.userdb.api_token_grant(token), (other, "read"))

    def test_approver_cannot_issue_a_token_for_another_user(self):
        other = f"{self.username}Other"
        self.userdb.create_user(
            other,
            "test-token-password",
            "token-other@example.com",
            self.tests_repo,
        )
        original_pending, original_groups = self._set_approver_state()
        try:
            path = f"/user/{other}"
            self.assertNotIn('id="api_token_form"', self.client.get(path).text)
            self.post_form("create", path=path)
            self.assertIsNone(self.stored(other))
        finally:
            self._restore_approver_state(original_pending, original_groups)
            self.userdb.users.delete_many({"username": other})


class TestApiTokenScopeOrder(unittest.TestCase):
    """A scope allows every scope before it in `API_TOKEN_SCOPES`, and no other."""

    def require(self, held, needed):
        request = SimpleNamespace(
            api_token_user="user00",
            token_scope=held,
            token_retry_after=None,
            url="http://testserver/api/example",
            response=SimpleNamespace(headers={}),
        )
        return UserApi(request).require_api_token(needed)

    def test_the_scopes_are_read_write_admin(self):
        self.assertEqual(API_TOKEN_SCOPES, ("read", "write", "admin"))

    def test_a_scope_allows_itself_and_every_scope_before_it(self):
        for rank, held in enumerate(API_TOKEN_SCOPES):
            for needed in API_TOKEN_SCOPES[: rank + 1]:
                with self.subTest(held=held, needed=needed):
                    self.assertEqual(self.require(held, needed), "user00")

    def test_a_scope_is_refused_every_scope_after_it(self):
        for rank, held in enumerate(API_TOKEN_SCOPES):
            for needed in API_TOKEN_SCOPES[rank + 1 :]:
                with (
                    self.subTest(held=held, needed=needed),
                    self.assertRaises(HTTPException) as refused,
                ):
                    self.require(held, needed)
                self.assertEqual(refused.exception.status_code, 403)
                self.assertEqual(
                    refused.exception.headers["www-authenticate"],
                    f'Bearer error="insufficient_scope", scope="{needed}"',
                )


class TestApiTokenRateLimit(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.limit = ApiTokenRateLimit(2.0, 3, clock=lambda: self.now)

    def spend(self, username, count):
        return [self.limit.wait(username) for _ in range(count)]

    def test_burst_then_a_wait_at_the_rate(self):
        self.assertEqual(self.spend("a", 3), [0.0, 0.0, 0.0])
        self.assertAlmostEqual(self.limit.wait("a"), 0.5)

    def test_allowance_comes_back_at_the_rate(self):
        self.spend("a", 3)
        self.now = 0.5
        self.assertEqual(self.limit.wait("a"), 0.0)
        self.assertGreater(self.limit.wait("a"), 0.0)

    def test_allowance_never_exceeds_the_burst(self):
        self.spend("a", 1)
        self.now = 3600.0
        self.assertEqual(self.spend("a", 3), [0.0, 0.0, 0.0])
        self.assertGreater(self.limit.wait("a"), 0.0)

    def test_users_are_counted_apart(self):
        self.spend("a", 3)
        self.assertGreater(self.limit.wait("a"), 0.0)
        self.assertEqual(self.limit.wait("b"), 0.0)

    def test_limited_user_is_logged_once_a_minute(self):
        with self.assertLogs("fishtest.http.boundary", "WARNING") as logs:
            self.spend("a", 6)
            self.now = 59.0
            self.spend("a", 200)
            self.assertEqual(len(logs.output), 1)
            self.now = 60.0
            self.spend("a", 200)
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(logs.output[-1].endswith("for user: a"))

    def test_clear_restores_every_burst(self):
        self.spend("a", 3)
        self.limit.clear()
        self.assertEqual(self.spend("a", 3), [0.0, 0.0, 0.0])


if __name__ == "__main__":
    unittest.main()
