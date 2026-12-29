# ruff: noqa: ANN201, ANN206, B904, D100, D101, D102, E501, EM101, EM102, INP001, PLC0415, PT009, S105, S106, TRY003
"""Test the public API route contracts."""

import base64
import copy
import gzip
import io
import json
import sys
import unittest
import unittest.mock
from datetime import UTC, datetime

import test_support

from fishtest.http.boundary import api_token_rate_limit
from fishtest.http.settings import (
    API_BODY_MAX_BYTES,
    API_PGN_BODY_MAX_BYTES,
    FAILED_LOGIN_BURST,
    FAILED_LOGIN_REFILL_S,
)
from fishtest.run_cache import Prio
from fishtest.schemas import REPORT_LIMIT
from fishtest.userdb import failed_logins

try:
    from fishtest.api import ACTIONS_BODY_MAX, WORKER_VERSION
    from fishtest.schemas import (
        ACTION_MESSAGE_SIZE,
        ACTION_QUERY_LIST_MAX,
        ANONYMOUS_ACTIONS_RUN_IDS_MAX,
    )
    from fishtest.util import worker_name
except ModuleNotFoundError:  # pragma: no cover
    ACTIONS_BODY_MAX = None  # type: ignore[assignment]
    WORKER_VERSION = None  # type: ignore[assignment]
    ACTION_MESSAGE_SIZE = None  # type: ignore[assignment]
    ACTION_QUERY_LIST_MAX = None  # type: ignore[assignment]
    ANONYMOUS_ACTIONS_RUN_IDS_MAX = None  # type: ignore[assignment]
    worker_name = None  # type: ignore[assignment]


class TestHttpApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Skips cleanly if FastAPI/TestClient (and its deps like httpx) aren't available.
        test_support.require_fastapi()

        if WORKER_VERSION is None:  # pragma: no cover
            raise unittest.SkipTest(
                "Server HTTP dependencies missing (fishtest.api); skipping FastAPI HTTP tests",
            )

        cls.rundb = test_support.get_rundb()

        cls.username = "TestWorkerUser"
        cls.password = "test-worker-password"
        cls.unique_key = "amaya-5a28-4b7d-b27b-d78d97ecf11a"

        # Create the API user (worker).
        cls.rundb.userdb.create_user(
            cls.username,
            cls.password,
            "test-worker@example.com",
            "https://github.com/official-stockfish/Stockfish",
        )
        user = cls.rundb.userdb.get_user(cls.username)
        user["pending"] = False
        user["machine_limit"] = 50
        cls.rundb.userdb.save_user(user)

        cls.rundb.userdb.user_cache.insert_one(
            {"username": cls.username, "cpu_hours": 0},
        )

        cls.client = test_support.make_test_client(
            rundb=cls.rundb,
            include_api=True,
            include_views=False,
        )
        # A filter other than the ones notifications.js sends needs a login.
        cls.login_client = test_support.make_test_client(
            rundb=cls.rundb,
            include_api=True,
            include_views=False,
        )
        test_support.authenticate_client(cls.login_client, username=cls.username)

        cls.worker_info = {
            "uname": "Linux",
            "architecture": ["64bit", "ELF"],
            "concurrency": 7,
            "max_memory": 5702,
            "min_threads": 1,
            "username": cls.username,
            "version": WORKER_VERSION,
            "python_version": [
                sys.version_info.major,
                sys.version_info.minor,
                sys.version_info.micro,
            ],
            "gcc_version": [9, 3, 0],
            "compiler": "g++",
            "unique_key": cls.unique_key,
            "modified": True,
            "near_github_api_limit": False,
            "ARCH": "?",
            "nps": 0.0,
            "worker_arch": "x86-64-avx512",
        }

    @classmethod
    def tearDownClass(cls):
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_usernames=[cls.username],
            clear_pgndb=True,
            clear_runs=True,
            drop_runs=True,
        )

    def setUp(self):
        # The class shares its clients, so no test inherits another's failed logins
        # or spent requests.
        failed_logins.clear()
        api_token_rate_limit.clear()
        self._reset_runs()

    def _reset_runs(self) -> None:
        self.rundb.runs.delete_many({})
        if hasattr(self.rundb, "run_cache"):
            self.rundb.run_cache.flush_all()
            self.rundb.run_cache.run_cache.clear()
        self.rundb.unfinished_runs.clear()
        self.rundb.wtt_map.clear()
        self.rundb.worker_runs.clear()
        self.rundb.connections_counter.clear()

    def _payload(self, *, password: str, worker_info: dict | None = None) -> dict:
        return {
            "password": password,
            "worker_info": copy.deepcopy(worker_info or self.worker_info),
        }

    def _assert_worker_error_response(
        self,
        response,
        *,
        status_code: int,
        path: str,
        contains: str | None = None,
    ) -> dict:
        self.assertEqual(response.status_code, status_code)
        body = response.json()
        self.assertTrue(isinstance(body.get("duration"), (int, float)))
        self.assertIn("error", body)
        self.assertTrue(body["error"].startswith(f"{path}:"))
        if contains is not None:
            self.assertIn(contains, body["error"])
        return body

    def _create_run(self, *, num_games: int = 400) -> str:
        run_id = self.rundb.new_run(
            "master",
            "master",
            num_games,
            "10+0.01",
            "10+0.01",
            "book.pgn",
            "10",
            1,
            "",
            "",
            info="Worker API test run",
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="Base",
            msg_new="New",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a0.nnue"],
            rescheduled_from="653db116cc309ae839563103",
            tests_repo="https://github.com/official-stockfish/Stockfish",
            auto_purge=False,
            username=self.username,
            start_time=datetime.now(UTC),
            arch_filter="avx",
        )
        run = self.rundb.get_run(run_id)
        run["approved"] = True
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return str(run_id)

    def _create_run_with_task(self, *, spsa: bool = False) -> tuple[str, int]:
        run_id = self._create_run()
        run = self.rundb.get_run(run_id)
        if spsa:
            run["args"]["spsa"] = {
                "iter": 1,
                "num_iter": 10,
                "alpha": 1,
                "gamma": 1,
                "A": 1,
                "params": [
                    {
                        "name": "param name",
                        "a": 1,
                        "c": 1,
                        "theta": 1,
                        "min": 0,
                        "max": 100,
                    },
                ],
            }
        worker_info = copy.deepcopy(self.worker_info)
        worker_info["remote_addr"] = "127.0.0.1"
        worker_info["country_code"] = "US"
        task = {
            "num_games": 200,
            "stats": {
                "wins": 0,
                "draws": 0,
                "losses": 0,
                "crashes": 0,
                "time_losses": 0,
                "pentanomial": [0, 0, 0, 0, 0],
            },
            "active": True,
            "last_updated": datetime.now(UTC),
            "start": 0,
            "worker_info": worker_info,
        }
        run["tasks"].append(task)
        run["workers"] = 1
        run["cores"] = worker_info["concurrency"]
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return str(run_id), 0

    def _build_pgn_payload(self, run_id: str, task_id: int) -> str:
        pgn_text = "1. e4 e5 2. d4 d5"
        with io.BytesIO() as gz_buffer:
            with gzip.GzipFile(
                filename=f"{run_id}-{task_id}.pgn.gz",
                mode="wb",
                fileobj=gz_buffer,
            ) as gz:
                gz.write(pgn_text.encode())
            return base64.b64encode(gz_buffer.getvalue()).decode()

    def _stop_all_runs(self) -> None:
        runs = self.rundb.runs.find({})
        for run in runs:
            run_ = self.rundb.get_run(str(run["_id"]))
            run_["finished"] = True
            for task in run_["tasks"]:
                task["active"] = False
            self.rundb.buffer(run_, priority=Prio.SAVE_NOW)
        if hasattr(self.rundb, "run_cache"):
            self.rundb.run_cache.flush_all()

    def test_request_version_ok(self):
        response = self.client.post(
            "/api/request_version",
            json=self._payload(password=self.password),
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["version"], WORKER_VERSION)
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_request_version_wrong_password(self):
        response = self.client.post(
            "/api/request_version",
            json=self._payload(password="wrong password"),
        )
        self._assert_worker_error_response(
            response,
            status_code=401,
            path="/api/request_version",
        )

    def test_request_version_invalid_json_body(self):
        response = self.client.post(
            "/api/request_version",
            content=b"{",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertIn("error", body)
        self.assertTrue(body["error"].startswith("/api/request_version:"))
        self.assertIn("request is not json encoded", body["error"])
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_a_body_that_is_not_standard_json_is_refused(self):
        # The tokens the API reference lists as not JSON, at the worker boundary
        # and at the filter one.
        bodies = {
            "NaN": b'{"n": NaN}',
            "Infinity": b'{"n": Infinity}',
            "-Infinity": b'{"n": -Infinity}',
            "unpaired surrogate escape": b'{"s": "\\ud800"}',
            "byte order mark": b"\xef\xbb\xbf{}",
            "nesting past the depth limit": b"[" * 250 + b"]" * 250,
        }
        for path, client in (
            ("/api/request_version", self.client),
            ("/api/actions", self.login_client),
        ):
            for name, body in bodies.items():
                with self.subTest(path=path, body=name):
                    response = client.post(
                        path,
                        content=body,
                        headers={"content-type": "application/json"},
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(
                        response.json()["error"],
                        f"{path}: request is not json encoded",
                    )

    def test_a_worker_request_is_parsed_once(self):
        # The worker boundary validates the body with a schema, which parses and
        # checks in one pass on the Rust path. Nothing may parse it in Python
        # beside that, or the document is read twice on the busiest route.
        from unittest import mock

        with mock.patch(
            "json.loads",
            side_effect=AssertionError("the body was parsed in Python"),
        ):
            response = self.client.post(
                "/api/request_version",
                json=self._payload(password=self.password),
            )
        self.assertEqual(response.status_code, 200)

    def test_worker_endpoints_wrong_password(self):
        endpoints = [
            "/api/request_version",
            "/api/request_task",
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
            "/api/worker_log",
        ]
        for path in endpoints:
            response = self.client.post(
                path,
                json=self._payload(password="wrong password"),
            )
            self._assert_worker_error_response(
                response,
                status_code=401,
                path=path,
            )

    def test_a_body_past_the_limit_is_refused(self):
        response = self.client.post(
            "/api/request_version",
            content=b"{" + b" " * API_BODY_MAX_BYTES + b"}",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(
            response.json()["error"],
            f"/api/request_version: request body exceeds {API_BODY_MAX_BYTES} bytes",
        )

    def test_a_body_without_a_length_is_refused_at_the_limit(self):
        def chunks():
            for _ in range(API_BODY_MAX_BYTES // 65536 + 8):
                yield b" " * 65536

        response = self.client.post("/api/request_version", content=chunks())
        self.assertEqual(response.status_code, 413)

    def test_a_pgn_upload_may_send_more(self):
        response = self.client.post(
            "/api/upload_pgn",
            content=b"{" + b" " * (2 * API_BODY_MAX_BYTES) + b"}",
            headers={"content-type": "application/json"},
        )
        self.assertNotEqual(response.status_code, 413)
        response = self.client.post(
            "/api/upload_pgn",
            content=b"{" + b" " * API_PGN_BODY_MAX_BYTES + b"}",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 413)

    def test_failed_passwords_stop_the_address(self):
        for _ in range(FAILED_LOGIN_BURST):
            response = self.client.post(
                "/api/request_version",
                json=self._payload(password="wrong password"),
            )
            self.assertEqual(response.status_code, 401)
        response = self.client.post(
            "/api/request_version",
            json=self._payload(password=self.password),
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], str(FAILED_LOGIN_REFILL_S))
        self.assertIn("Too many failed logins", response.json()["error"])

    def test_a_refused_request_repeats_no_password(self):
        secret = "a-password-that-must-stay-out-of-logs"
        payload = self._payload(password=self.password)
        payload["password"] = [secret]
        with unittest.mock.patch("builtins.print") as printed:
            response = self.client.post("/api/request_version", json=payload)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(secret, response.text)
        self.assertIn("at password: expected str [string_type]", response.text)
        logged = " ".join(str(call.args) for call in printed.call_args_list)
        self.assertNotIn(secret, logged)
        self.assertIn("at password", logged)

    def test_worker_endpoints_missing_password_is_validation_error(self):
        endpoints = [
            "/api/request_version",
            "/api/request_task",
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
            "/api/worker_log",
        ]
        for path in endpoints:
            response = self.client.post(
                path,
                json={"worker_info": copy.deepcopy(self.worker_info)},
            )
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
            )

    def test_worker_endpoints_missing_worker_info_is_validation_error(self):
        endpoints = [
            "/api/request_version",
            "/api/request_task",
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
            "/api/worker_log",
        ]
        for path in endpoints:
            response = self.client.post(
                path,
                json={"password": self.password},
            )
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
            )

    def test_worker_endpoints_invalid_json_body(self):
        endpoints = [
            "/api/request_version",
            "/api/request_task",
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
            "/api/worker_log",
        ]
        for path in endpoints:
            response = self.client.post(
                path,
                content=b"{",
                headers={"content-type": "application/json"},
            )
            self.assertEqual(response.status_code, 400)
            body = response.json()
            self.assertIn("error", body)
            self.assertTrue(body["error"].startswith(f"{path}:"))
            self.assertIn("request is not json encoded", body["error"])
            self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_a_number_past_the_float_range_is_refused(self):
        # `1e400` is JSON, and the parser reads it as an infinity, which no
        # float field takes.
        body = json.dumps(self._payload(password=self.password))
        self.assertIn('"nps": 0.0', body)
        response = self.client.post(
            "/api/request_task",
            content=body.replace('"nps": 0.0', '"nps": 1e400').encode(),
            headers={"content-type": "application/json"},
        )
        self._assert_worker_error_response(
            response,
            status_code=400,
            path="/api/request_task",
            contains="worker_info.nps",
        )

    def test_a_refused_request_lists_its_first_failures(self):
        # The body is bounded by the proxy alone, so the report is not one line
        # per undeclared key.
        payload = self._payload(password=self.password)
        payload |= {f"undeclared{i:04}": 1 for i in range(1000)}
        response = self.client.post("/api/request_task", json=payload)
        body = self._assert_worker_error_response(
            response,
            status_code=400,
            path="/api/request_task",
            contains="the first 5 validation errors (stopped at limit=5):\n",
        )
        self.assertEqual(body["error"].count("extra_forbidden"), REPORT_LIMIT)

    def test_invalid_arch(self):
        worker_info = copy.deepcopy(self.worker_info)
        worker_info["worker_arch"] = "bad_arch"

        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password, worker_info=worker_info),
        )
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertIn("error", body)
        self.assertTrue(body["error"].startswith("/api/request_task:"))
        self.assertIn("bad_arch", body["error"])
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_request_task_no_runs_returns_task_waiting(self):
        self._reset_runs()
        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password),
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("task_waiting", body)
        self.assertFalse(body["task_waiting"])
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_request_task_ok(self):
        self._stop_all_runs()
        run_ids = [self._create_run() for _ in range(3)]

        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password),
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertNotIn("error", body)

        run_id = str(body["run"]["_id"])
        self.assertIn(run_id, run_ids)

        run = self.rundb.get_run(run_id)
        self.assertEqual(len(run["tasks"]), 1)
        self.assertEqual(run["workers"], 1)
        self.assertEqual(run["cores"], self.worker_info["concurrency"])
        self.assertTrue(run["tasks"][body["task_id"]]["active"])

    def test_request_task_blocked_worker_is_application_error(self):
        if worker_name is None:  # pragma: no cover
            raise unittest.SkipTest("worker_name import missing")

        worker_short = worker_name(self.worker_info, short=True)
        self.rundb.workerdb.update_worker(
            worker_short,
            blocked=True,
            message="blocked for test",
        )
        try:
            response = self.client.post(
                "/api/request_task",
                json=self._payload(password=self.password),
            )
        finally:
            self.rundb.workerdb.update_worker(
                worker_short,
                blocked=False,
                message="",
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("error", body)
        self.assertIn("Request_task:", body["error"])
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_task_endpoints_missing_run_id_is_validation_error(self):
        endpoints = [
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
        ]
        pgn_payload = self._build_pgn_payload("missing-run", 0)
        for path in endpoints:
            payload = {
                **self._payload(password=self.password),
                "task_id": 0,
            }
            if path == "/api/upload_pgn":
                payload["pgn"] = pgn_payload
            response = self.client.post(path, json=payload)
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
                contains="run_id",
            )

    def test_task_endpoints_missing_task_id_is_validation_error(self):
        run_id, task_id = self._create_run_with_task()
        endpoints = [
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
        ]
        pgn_payload = self._build_pgn_payload(run_id, task_id)
        for path in endpoints:
            payload = {
                **self._payload(password=self.password),
                "run_id": run_id,
            }
            if path == "/api/upload_pgn":
                payload["pgn"] = pgn_payload
            response = self.client.post(path, json=payload)
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
                contains="task_id",
            )

    def test_task_endpoints_invalid_run_id_is_error(self):
        endpoints = [
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
        ]
        pgn_payload = self._build_pgn_payload("0123456789abcdef01234567", 0)
        for path in endpoints:
            payload = {
                **self._payload(password=self.password),
                "run_id": "0123456789abcdef01234567",
                "task_id": 0,
            }
            if path == "/api/upload_pgn":
                payload["pgn"] = pgn_payload
            response = self.client.post(path, json=payload)
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
                contains="Invalid run_id",
            )

    def test_task_endpoints_invalid_task_id_is_error(self):
        run_id, _task_id = self._create_run_with_task()
        endpoints = [
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
        ]
        pgn_payload = self._build_pgn_payload(run_id, 0)
        for path in endpoints:
            payload = {
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": 99,
            }
            if path == "/api/upload_pgn":
                payload["pgn"] = pgn_payload
            response = self.client.post(path, json=payload)
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
                contains="Invalid task_id",
            )

    def test_task_endpoints_refuse_a_task_id_that_is_no_index(self):
        # The request schema states a task_id is a non-negative integer, and a
        # bool is not one, so the schema refuses both, naming the field, before
        # the run's task list is read.
        run_id, _task_id = self._create_run_with_task()
        for task_id in (-1, True):
            payload = {
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
            }
            response = self.client.post("/api/beat", json=payload)
            self._assert_worker_error_response(
                response,
                status_code=400,
                path="/api/beat",
                contains="at task_id:",
            )

    def test_task_endpoints_mismatched_worker_info_is_error(self):
        run_id, task_id = self._create_run_with_task()
        endpoints = [
            "/api/update_task",
            "/api/beat",
            "/api/request_spsa",
            "/api/failed_task",
            "/api/stop_run",
            "/api/upload_pgn",
        ]
        pgn_payload = self._build_pgn_payload(run_id, task_id)
        worker_info = copy.deepcopy(self.worker_info)
        worker_info["unique_key"] = "f4f1a1b6-2dd0-4f2b-ae6e-3f6f3b3b4c7b"
        for path in endpoints:
            payload = {
                **self._payload(password=self.password, worker_info=worker_info),
                "run_id": run_id,
                "task_id": task_id,
            }
            if path == "/api/upload_pgn":
                payload["pgn"] = pgn_payload
            response = self.client.post(path, json=payload)
            self._assert_worker_error_response(
                response,
                status_code=400,
                path=path,
                contains="Invalid unique_key",
            )

    def test_worker_log_ok(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/worker_log",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "message": "hello",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(isinstance(body.get("duration"), (int, float)))
        action = self.rundb.actiondb.actions.find_one(
            {
                "action": "worker_log",
                "username": self.username,
                "run_id": run_id,
                "task_id": task_id,
                "message": "hello",
            }
        )
        self.assertIsNotNone(action)
        assert action is not None
        self.assertEqual(action["run_id"], run_id)
        self.assertEqual(action["task_id"], task_id)
        self.assertIn("run", action)
        self.assertEqual(action["action"], "worker_log")

    def test_worker_log_with_run_id_requires_task_id(self):
        run_id, _task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/worker_log",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "message": "hello",
            },
        )
        self._assert_worker_error_response(
            response,
            status_code=400,
            path="/api/worker_log",
            contains="Missing task_id for worker_log run context",
        )

    def test_worker_log_truncates_long_message(self):
        run_id, task_id = self._create_run_with_task()
        long_message = "x" * (ACTION_MESSAGE_SIZE + 25)

        response = self.client.post(
            "/api/worker_log",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "message": long_message,
            },
        )
        self.assertEqual(response.status_code, 200)

        action = self.rundb.actiondb.actions.find_one(
            {
                "action": "worker_log",
                "username": self.username,
                "run_id": run_id,
                "task_id": task_id,
            }
        )
        self.assertIsNotNone(action)
        assert action is not None
        self.assertEqual(action["message"], long_message[:ACTION_MESSAGE_SIZE])
        self.assertEqual(len(action["message"]), ACTION_MESSAGE_SIZE)

    def test_log_message_truncates_long_message(self):
        long_message = "y" * (ACTION_MESSAGE_SIZE + 25)

        self.rundb.actiondb.log_message(
            username=self.username,
            message=long_message,
        )

        action = self.rundb.actiondb.actions.find_one(
            {
                "action": "log_message",
                "username": self.username,
            },
            sort=[("time", -1), ("_id", -1)],
        )
        self.assertIsNotNone(action)
        assert action is not None
        self.assertEqual(action["message"], long_message[:ACTION_MESSAGE_SIZE])
        self.assertEqual(len(action["message"]), ACTION_MESSAGE_SIZE)

    def test_update_task_ok(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/update_task",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "stats": {
                    "wins": 0,
                    "draws": 0,
                    "losses": 0,
                    "crashes": 0,
                    "time_losses": 0,
                    "pentanomial": [0, 0, 0, 0, 0],
                },
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("task_alive", body)
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_beat_ok(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/beat",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("task_alive"))
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_request_spsa_ok(self):
        run_id, task_id = self._create_run_with_task(spsa=True)
        response = self.client.post(
            "/api/request_spsa",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("task_alive"))
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_failed_task_ok(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/failed_task",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "message": "failed for test",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_stop_run_ok(self):
        run_id, task_id = self._create_run_with_task()
        self.rundb.userdb.user_cache.update_one(
            {"username": self.username},
            {"$set": {"cpu_hours": 1000}},
        )
        try:
            response = self.client.post(
                "/api/stop_run",
                json={
                    **self._payload(password=self.password),
                    "run_id": run_id,
                    "task_id": task_id,
                    "message": "stop run for test",
                },
            )
        finally:
            self.rundb.userdb.user_cache.update_one(
                {"username": self.username},
                {"$set": {"cpu_hours": 0}},
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_stop_run_insufficient_cpu_hours_is_error(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/stop_run",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "message": "stop run for test",
            },
        )
        self._assert_worker_error_response(
            response,
            status_code=401,
            path="/api/stop_run",
            contains="too few games",
        )

    def test_stop_run_finished_run_is_error(self):
        run_id, task_id = self._create_run_with_task()
        run = self.rundb.get_run(run_id)
        run["finished"] = True
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        self.rundb.userdb.user_cache.update_one(
            {"username": self.username},
            {"$set": {"cpu_hours": 1000}},
        )
        try:
            response = self.client.post(
                "/api/stop_run",
                json={
                    **self._payload(password=self.password),
                    "run_id": run_id,
                    "task_id": task_id,
                    "message": "stop run for test",
                },
            )
        finally:
            self.rundb.userdb.user_cache.update_one(
                {"username": self.username},
                {"$set": {"cpu_hours": 0}},
            )

        self._assert_worker_error_response(
            response,
            status_code=401,
            path="/api/stop_run",
            contains="already finished",
        )

    def test_upload_pgn_ok(self):
        run_id, task_id = self._create_run_with_task()
        pgn_payload = self._build_pgn_payload(run_id, task_id)

        response = self.client.post(
            "/api/upload_pgn",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "pgn": pgn_payload,
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(isinstance(body.get("duration"), (int, float)))

    def test_upload_pgn_missing_payload_is_error(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/upload_pgn",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
            },
        )
        self._assert_worker_error_response(
            response,
            status_code=400,
            path="/api/upload_pgn",
            contains="Missing pgn",
        )

    def test_upload_pgn_invalid_base64_is_error(self):
        run_id, task_id = self._create_run_with_task()
        response = self.client.post(
            "/api/upload_pgn",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "pgn": "not-base64",
            },
        )
        self._assert_worker_error_response(
            response,
            status_code=400,
            path="/api/upload_pgn",
        )

    def test_upload_pgn_invalid_gzip_is_error(self):
        run_id, task_id = self._create_run_with_task()
        invalid_payload = base64.b64encode(b"not-gzip").decode()
        response = self.client.post(
            "/api/upload_pgn",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": task_id,
                "pgn": invalid_payload,
            },
        )
        self._assert_worker_error_response(
            response,
            status_code=400,
            path="/api/upload_pgn",
        )

    def test_get_active_runs(self):
        run_id = self._create_run()
        self.rundb.active_runs_feed.cache_clear()
        response = self.client.get("/api/active_runs")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn(run_id, body)

    def test_actions_post(self):
        response = self.client.post(
            "/api/actions",
            json={"run_id": "64e74776a170cb1f26fa3930"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "*")
        self.assertEqual(
            response.headers.get("access-control-allow-headers"),
            "content-type",
        )
        self.assertTrue(isinstance(response.json(), list))

    def test_actions_accepts_the_queries_the_client_sends(self):
        # The three shapes static/js/notifications.js posts. Narrowing this
        # endpoint may not narrow it past its own caller.
        run_id = self._create_run()
        for query in (
            {
                "action": {"$in": ["finished_run", "stop_run", "delete_run"]},
                "run_id": run_id,
                "time": {"$gte": 0},
            },
            {
                "action": {"$in": ["finished_run", "stop_run", "delete_run"]},
                "run_id": {"$in": [run_id]},
            },
            {"action": "new_run", "run_id": run_id},
        ):
            response = self.client.post("/api/actions", json=query)
            self.assertEqual(response.status_code, 200, repr(query))
            self.assertTrue(isinstance(response.json(), list))

    def test_actions_finds_what_the_query_names(self):
        # The schema narrows what may be asked; it must not narrow what comes
        # back for a query the endpoint still accepts.
        marker = f"actions query probe {datetime.now(UTC).isoformat()}"
        self.rundb.actiondb.log_message(username=self.username, message=marker)
        response = self.login_client.post(
            "/api/actions",
            json={"action": "log_message", "username": self.username},
        )
        self.assertEqual(response.status_code, 200)
        found = response.json()
        self.assertIn(marker, [action["message"] for action in found])

    def test_actions_compares_an_integer_past_64_bits(self):
        # MongoDB encodes no such integer; the filter compares the number.
        marker = f"actions integer probe {datetime.now(UTC).isoformat()}"
        self.rundb.actiondb.log_message(username=self.username, message=marker)
        for query, found in (
            ({"message": marker, "time": {"$lt": 10**20}}, [marker]),
            ({"message": marker, "task_id": 2**63}, []),
        ):
            response = self.login_client.post("/api/actions", json=query)
            self.assertEqual(response.status_code, 200, query)
            self.assertEqual([action["message"] for action in response.json()], found)

    def test_actions_returns_the_newest_first(self):
        stamp = datetime.now(UTC).isoformat()
        for order in ("older", "newer"):
            self.rundb.actiondb.log_message(
                username=self.username, message=f"actions order probe {stamp} {order}"
            )
        response = self.login_client.post(
            "/api/actions",
            json={"action": "log_message", "username": self.username},
        )
        self.assertEqual(response.status_code, 200)
        found = response.json()
        times = [action["time"] for action in found]
        self.assertEqual(times, sorted(times, reverse=True))
        probes = [action["message"] for action in found if stamp in action["message"]]
        self.assertEqual(probes[0], f"actions order probe {stamp} newer")

    def test_actions_refuses_a_query_that_runs_code_or_scans(self):
        # Every one of these is handed straight to MongoDB by an endpoint with
        # no schema: the first four run the caller's own code or pattern on the
        # database server, and the rest ask it for unbounded work.
        for query in (
            {"$where": "function () { return true; }"},
            {"$expr": {"$gt": ["$time", 0]}},
            {"action": {"$function": {"body": "function () {}", "args": []}}},
            {"run_id": {"$regex": "(a+)+$"}},
            {"$text": {"$search": "anything"}},
            {"action": {"$in": ["new_run"] * 1001}},
            {"$or": [{"action": "new_run"}] * 17},
            {"$or": []},
            {"not_an_action_field": 1},
            {"action": {"$gt": {"nested": "document"}}},
            [],
        ):
            response = self.login_client.post("/api/actions", json=query)
            self.assertEqual(response.status_code, 400, repr(query))
            self.assertIn("error", response.json())

    def test_actions_rejects_a_body_that_is_not_json(self):
        response = self.login_client.post(
            "/api/actions",
            content=b"{",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("request is not json encoded", response.json()["error"])

    def test_actions_refuses_a_body_past_the_size_limit(self):
        query = {"run_id": {"$in": ["0" * 24] * ACTION_QUERY_LIST_MAX}}
        padding = {"message": "x" * ACTIONS_BODY_MAX}
        response = self.client.post("/api/actions", json=query | padding)
        self.assertEqual(response.status_code, 413)
        self.assertIn("error", response.json())

    def test_actions_stops_a_filter_past_its_time_bound(self):
        from unittest import mock

        from pymongo.errors import ExecutionTimeout

        from fishtest.api import ACTIONS_QUERY_TIME_MAX_MS

        cursor = mock.MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.__iter__.side_effect = ExecutionTimeout("time limit exceeded")
        db = mock.MagicMock()
        db.__getitem__.return_value.find.return_value = cursor
        with mock.patch.object(self.rundb, "db", db):
            response = self.login_client.post("/api/actions", json={"message": "x"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["error"],
            f"/api/actions: the filter took longer than {ACTIONS_QUERY_TIME_MAX_MS} ms",
        )
        db.__getitem__.assert_called_once_with("actions")
        db["actions"].find.assert_called_once_with(
            {"message": "x"}, max_time_ms=ACTIONS_QUERY_TIME_MAX_MS
        )

    def test_actions_answers_the_largest_client_query(self):
        # The widest filter static/js/notifications.js builds: every run id its
        # LRU holds. A login lifts the list to the schema's cap.
        query = {
            "action": {"$in": ["finished_run", "stop_run", "delete_run"]},
            "run_id": {"$in": ["0" * 24] * ANONYMOUS_ACTIONS_RUN_IDS_MAX},
        }
        response = self.client.post("/api/actions", json=query)
        self.assertEqual(response.status_code, 200)
        query["run_id"]["$in"] = ["0" * 24] * ACTION_QUERY_LIST_MAX
        response = self.client.post("/api/actions", json=query)
        self.assertEqual(response.status_code, 401)
        response = self.login_client.post("/api/actions", json=query)
        self.assertEqual(response.status_code, 200)

    def test_actions_refuses_a_filter_without_explaining_it(self):
        # A refused filter gets a fixed answer rather than a report, and the
        # check stops at the first failure: a report that reads every failure
        # costs time linear in the body.
        from unittest import mock

        import fishtest.api as api_module

        query = {"username": {"$in": [{"x": 1}] * 6000}}
        with mock.patch.object(
            api_module,
            "action_query_schema",
            wraps=api_module.action_query_schema,
        ) as schema:
            response = self.login_client.post("/api/actions", json=query)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"],
            "/api/actions: request is not a filter this endpoint accepts",
        )
        schema.load.assert_called_once_with(mock.ANY, limit=1)

    def test_actions_reads_a_filter_once(self):
        from unittest import mock

        import fishtest.api as api_module

        with mock.patch.object(
            api_module,
            "action_query_schema",
            wraps=api_module.action_query_schema,
        ) as schema:
            response = self.login_client.post(
                "/api/actions", json={"action": "new_run"}
            )
        self.assertEqual(response.status_code, 200)
        schema.load.assert_called_once()
        schema.is_valid_json.assert_not_called()

    def test_actions_options_is_not_allowed(self):
        response = self.client.options(
            "/api/actions",
            headers={
                "Origin": "https://example.org",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(response.status_code, 405)

    def test_get_run(self):
        run_id = self._create_run()
        response = self.client.get(f"/api/get_run/{run_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("_id"), run_id)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "*")
        self.assertEqual(
            response.headers.get("access-control-allow-headers"),
            "content-type",
        )

    def test_get_run_options_is_not_allowed(self):
        run_id = self._create_run()
        response = self.client.options(
            f"/api/get_run/{run_id}",
            headers={
                "Origin": "https://example.org",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(response.status_code, 405)

    def test_get_elo(self):
        run_id = self._create_run()
        response = self.client.get(f"/api/get_elo/{run_id}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json())

    def test_duplicate_workers(self):
        self._stop_all_runs()
        self._create_run(num_games=400)

        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("error", response.json())

        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("error", response.json())

    def test_auto_purge_runs(self):
        self._stop_all_runs()
        run_id = self._create_run(num_games=1200)

        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password),
        )
        body = response.json()
        self.assertEqual(body["run"]["_id"], run_id)
        self.assertEqual(body["task_id"], 0)

        task1 = self.rundb.get_run(run_id)["tasks"][0]
        task_size1 = task1["num_games"]

        n_wins = task_size1 // 5
        n_losses = task_size1 // 5
        n_draws = task_size1 - n_wins - n_losses

        response = self.client.post(
            "/api/update_task",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": 0,
                "stats": {
                    "wins": n_wins,
                    "draws": n_draws,
                    "losses": n_losses,
                    "crashes": 0,
                    "time_losses": 0,
                    "pentanomial": [n_losses // 2, 0, n_draws // 2, 0, n_wins // 2],
                },
            },
        )
        self.assertFalse(response.json()["task_alive"])
        run = self.rundb.get_run(run_id)
        self.assertFalse(run["finished"])

        response = self.client.post(
            "/api/request_task",
            json=self._payload(password=self.password),
        )
        body = response.json()
        self.assertEqual(body["run"]["_id"], run_id)
        self.assertEqual(body["task_id"], 1)

        task2 = self.rundb.get_run(run_id)["tasks"][1]
        task_size2 = task2["num_games"]
        task_start2 = task2["start"]

        self.assertEqual(task_start2, task_size1)

        n_wins = 2 * ((task_size2 // 5) // 2)
        n_losses = 2 * ((task_size2 // 5) // 2)
        n_draws = task_size2 - n_wins - n_losses

        response = self.client.post(
            "/api/update_task",
            json={
                **self._payload(password=self.password),
                "run_id": run_id,
                "task_id": 1,
                "stats": {
                    "wins": n_wins,
                    "draws": n_draws,
                    "losses": n_losses,
                    "crashes": 0,
                    "time_losses": 0,
                    "pentanomial": [n_losses // 2, 0, n_draws // 2, 0, n_wins // 2],
                },
            },
        )
        self.assertFalse(response.json()["task_alive"])

        run = self.rundb.get_run(run_id)
        self.assertTrue(run["finished"])
        self.assertTrue(all([not t["active"] for t in run["tasks"]]))

    def test_download_run_pgns_streaming_response(self):
        run_id = "testrun123"
        pgn_a = b"pgn-a"
        pgn_b = b"pgn-bb"
        self.rundb.upload_pgn(f"{run_id}-0", pgn_a)
        self.rundb.upload_pgn(f"{run_id}-1", pgn_b)

        response = self.client.get(f"/api/run_pgns/{run_id}.pgn.gz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("content-length"),
            str(len(pgn_a) + len(pgn_b)),
        )
        self.assertEqual(response.headers.get("content-type"), "application/gzip")
        self.assertEqual(len(response.content), len(pgn_a) + len(pgn_b))

        # HEAD answers with the same headers and does not read the archive.
        with unittest.mock.patch(
            "fishtest.rundb.GeneratorAsFileReader.read",
            return_value=b"",
        ) as read:
            head = self.client.head(f"/api/run_pgns/{run_id}.pgn.gz")
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.headers, response.headers)
        self.assertEqual(head.content, b"")
        read.assert_not_called()

    def test_download_pgn_streaming_response(self):
        run_id = "0123456789abcdef01234567-0"
        raw_pgn = b"pgn-bytes"
        pgn_bytes = gzip.compress(raw_pgn)
        self.rundb.upload_pgn(run_id, pgn_bytes)

        response = self.client.get(f"/api/pgn/{run_id}.pgn")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertEqual(response.headers.get("content-length"), str(len(pgn_bytes)))
        self.assertEqual(response.headers.get("content-type"), "application/gzip")
        self.assertEqual(response.content, raw_pgn)


if __name__ == "__main__":
    unittest.main()
