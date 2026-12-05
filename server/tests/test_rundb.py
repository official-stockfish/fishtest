"""Test RunDb persistence and run lifecycle behavior."""

import gzip
import json
import random
import sys
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import test_support
from bson.objectid import ObjectId
from pymongo import DESCENDING
from pymongo.errors import ExecutionTimeout

import fishtest.github_api as gh
from fishtest.api import WORKER_VERSION
from fishtest.run_cache import Prio
from fishtest.schemas import REPORT_LIMIT, books_schema, runs_schema
from fishtest.spsa_handler import _pack_flips, _unpack_flips
from fishtest.stats import stat_util


class CreateRunDBTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rundb = test_support.get_rundb()
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_pgndb=True,
            clear_runs=True,
            drop_runs=True,
            close_conn=False,
        )

    @classmethod
    def tearDownClass(cls):
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_pgndb=True,
            clear_runs=True,
            drop_runs=True,
        )

    def setUp(self):
        random.seed()
        self.remote_addr = "127.0.0.1"
        self.rundb.runs.create_index(
            [("last_updated", DESCENDING), ("tc_base", DESCENDING)],
            name="finished_ltc_runs",
            partialFilterExpression={
                "finished": True,
                "tc_base": {"$gte": self.rundb.ltc_lower_bound},
                "deleted": False,
            },
        )
        self.rundb.runs.create_index(
            [("args.info", "text")],
            name="finished_runs_text",
            default_language="none",
            partialFilterExpression={"finished": True, "deleted": False},
        )
        self.chunk_size = 200
        self.worker_info = {
            "uname": "Linux 5.11.0-40-generic",
            "architecture": ["64bit", "ELF"],
            "concurrency": 1,
            "max_memory": 5702,
            "min_threads": 1,
            "username": "TestWorkerUser",
            "version": WORKER_VERSION,
            "python_version": [
                sys.version_info.major,
                sys.version_info.minor,
                sys.version_info.micro,
            ],
            "gcc_version": [
                9,
                3,
                0,
            ],
            "unique_key": "amaya-5a28-4b7d-b27b-d78d97ecf11a",
            "near_github_api_limit": False,
            "modified": True,
            "ARCH": "?",
            "nps": 0.0,
            "remote_addr": self.remote_addr,
        }

    def tearDown(self):
        self.rundb.runs.delete_many({"args.username": "TestRunDbUser"})

    def _create_test_run(
        self,
        *,
        tc: str = "10+0.01",
        finished: bool = False,
        tests_repo: str = "https://github.com/15408be06cfa0ff6/Stockfish",
        master_repo: str | None = None,
        sprt: dict | None = None,
    ) -> str:
        num_tasks = 4
        num_games = num_tasks * self.chunk_size

        run_id = self.rundb.new_run(
            "master",
            "master",
            num_games,
            tc,
            tc,
            "book.pgn",
            "10",
            1,
            "",
            "",
            info="The ultimate patch",
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="Bad stuff",
            msg_new="Super stuff",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a0.nnue", "nn-0000000000a1.nnue"],
            rescheduled_from="653db116cc309ae839563103",
            tests_repo=tests_repo,
            master_repo=master_repo,
            auto_purge=False,
            username="TestRunDbUser",
            start_time=datetime.now(UTC),
            sprt=sprt,
        )

        run = self.rundb.get_run(run_id)
        run["finished"] = finished
        task = {
            "num_games": self.chunk_size,
            "stats": {"wins": 0, "draws": 0, "losses": 0, "crashes": 0},
            "pending": True,
            "active": True,
        }
        run["tasks"].append(task)
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return run_id

    def test_10_create_run(self):
        run_id_stc = self._create_test_run(finished=True)
        run_id_ltc = self._create_test_run()
        run = self.rundb.get_run(run_id_ltc)
        print(run["tasks"][0])
        self.assertTrue(run["tasks"][0]["active"])
        run["tasks"][0]["active"] = True
        run["tasks"][0]["worker_info"] = self.worker_info
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        self.assertTrue(self.rundb.get_run(run_id_stc)["finished"])

        for run in self.rundb.get_unfinished_runs():
            if run["args"]["username"] == "TestRunDbUser":
                print(run["args"])

    def test_11_get_unfinished_runs_keeps_default_projection_lightweight(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["args"]["spsa"] = {
            "iter": 7,
            "param_history": [[{"theta": 12.0, "R": 0.08, "c": 1.5}]],
        }
        run["bad_tasks"] = [
            {"num_games": 0, "stats": {"wins": 0, "draws": 0, "losses": 0}}
        ]
        run["tasks"][0]["worker_info"] = self.worker_info
        run["tasks"][0]["last_updated"] = datetime.now(UTC)
        run["tasks"][0]["stats"] = {
            "wins": 1,
            "draws": self.chunk_size - 2,
            "losses": 1,
            "crashes": 0,
        }
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        unfinished_run = next(
            run for run in self.rundb.get_unfinished_runs() if str(run["_id"]) == run_id
        )

        self.assertNotIn("tasks", unfinished_run)
        self.assertNotIn("bad_tasks", unfinished_run)
        self.assertEqual(unfinished_run["args"]["spsa"]["iter"], 7)
        self.assertNotIn("param_history", unfinished_run["args"]["spsa"])

    def test_12_get_unfinished_runs_for_stats_returns_task_projection(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"][0]["worker_info"] = self.worker_info
        run["tasks"][0]["last_updated"] = datetime.now(UTC)
        run["tasks"][0]["stats"] = {
            "wins": 2,
            "draws": self.chunk_size - 4,
            "losses": 2,
            "crashes": 0,
        }
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        unfinished_run = next(
            run
            for run in self.rundb.get_unfinished_runs_for_stats()
            if str(run["_id"]) == run_id
        )

        self.assertIn("tasks", unfinished_run)
        self.assertNotIn("results", unfinished_run)
        self.assertEqual(
            set(unfinished_run["args"].keys()),
            {"username", "tc", "threads"},
        )
        self.assertEqual(
            unfinished_run["tasks"][0]["worker_info"],
            {"username": self.worker_info["username"]},
        )
        self.assertIn("last_updated", unfinished_run["tasks"][0])
        self.assertIn("num_games", unfinished_run["tasks"][0])
        self.assertIn("stats", unfinished_run["tasks"][0])
        self.assertNotIn("active", unfinished_run["tasks"][0])

    def test_13_get_unfinished_runs_username_filter_is_pushed_to_query(self):
        self._create_test_run()
        self.addCleanup(
            self.rundb.runs.delete_many,
            {"args.username": "OtherRunDbUser"},
        )
        other_run_id = self.rundb.new_run(
            "master",
            "master",
            self.chunk_size * 4,
            "10+0.01",
            "10+0.01",
            "book.pgn",
            "10",
            1,
            "",
            "",
            info="The other patch",
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="Bad stuff",
            msg_new="Super stuff",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a0.nnue", "nn-0000000000a1.nnue"],
            rescheduled_from="653db116cc309ae839563103",
            tests_repo="https://github.com/15408be06cfa0ff6/Stockfish",
            auto_purge=False,
            username="OtherRunDbUser",
            start_time=datetime.now(UTC),
        )
        other_run = self.rundb.get_run(other_run_id)
        other_run["tasks"].append(
            {
                "num_games": self.chunk_size,
                "stats": {"wins": 0, "draws": 0, "losses": 0, "crashes": 0},
                "pending": True,
                "active": True,
            }
        )
        self.rundb.buffer(other_run, priority=Prio.SAVE_NOW)

        unfinished_runs = list(self.rundb.get_unfinished_runs(username="TestRunDbUser"))
        unfinished_runs_for_stats = list(
            self.rundb.get_unfinished_runs_for_stats(username="TestRunDbUser")
        )

        self.assertTrue(unfinished_runs)
        self.assertEqual(len(unfinished_runs), 1)
        self.assertEqual(unfinished_runs[0]["args"]["username"], "TestRunDbUser")
        self.assertEqual(len(unfinished_runs_for_stats), 1)
        self.assertEqual(
            unfinished_runs_for_stats[0]["args"]["username"],
            "TestRunDbUser",
        )

    def test_14_new_run_canonicalizes_tests_repo(self):
        run_id = self._create_test_run(
            tests_repo="https://github.com/15408be06cfa0ff6/Stockfish/",
        )

        run = self.rundb.get_run(run_id)

        self.assertEqual(
            run["args"]["tests_repo"],
            "https://github.com/15408be06cfa0ff6/Stockfish",
        )

    def test_15_new_run_canonicalizes_master_repo(self):
        run_id = self._create_test_run(
            master_repo="https://github.com/official-stockfish/Stockfish/",
        )

        run = self.rundb.get_run(run_id)

        self.assertEqual(
            run["args"]["master_repo"],
            "https://github.com/official-stockfish/Stockfish",
        )

    def test_16_new_run_refuses_an_sprt_bound_that_is_not_finite(self):
        # The run form reads the bounds with `float()`, which takes "inf".
        def sprt(elo0):
            return stat_util.SPRT(
                alpha=0.05,
                beta=0.05,
                elo0=elo0,
                elo1=2.0,
                elo_model="normalized",
                batch_size=8,
            )

        self._create_test_run(sprt=sprt(0.0))
        with self.assertRaisesRegex(Exception, "does not validate"):
            self._create_test_run(sprt=sprt(float("inf")))

    def test_17_a_refused_run_names_each_bad_field(self):
        sprt = stat_util.SPRT(
            alpha=0.05,
            beta=0.05,
            elo0=float("nan"),
            elo1=float("inf"),
            elo_model="normalized",
            batch_size=8,
        )
        with self.assertRaises(Exception) as caught:
            self._create_test_run(sprt=sprt)
        self.assertIn("args.sprt.elo0", str(caught.exception))
        self.assertIn("args.sprt.elo1", str(caught.exception))

    def test_18_the_log_of_a_broken_cache_lists_its_first_entries(self):
        # The report stops at its first failures, in the cache's own order.
        broken = {f"host{i:03}-4cores-abcd{i:04}": None for i in range(100)}
        with (
            mock.patch.object(self.rundb, "wtt_map", broken),
            mock.patch.object(self.rundb.run_cache, "validate"),
            mock.patch.object(self.rundb.actiondb, "log_message") as log,
        ):
            self.rundb.validate_data_structures()
        message = log.call_args.kwargs["message"]
        listed = [name for name in broken if name in message]
        self.assertEqual(listed, list(broken)[:REPORT_LIMIT])

    def test_19_a_run_id_in_capitals_names_the_cached_run(self):
        # ObjectId reads hex in either case, so a URL may name a run in
        # capitals. The cache and the run lock key the run by the id the run
        # carries, which the cache schema states.
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        self.assertIs(self.rundb.get_run(run_id.upper()), run)
        self.assertIs(
            self.rundb.active_run_lock(run_id.upper()),
            self.rundb.active_run_lock(run_id),
        )
        cache = self.rundb.run_cache.run_cache
        with self.rundb.run_cache.run_cache_lock:
            del cache[run_id]
        self.assertEqual(self.rundb.get_run(run_id.upper())["_id"], run["_id"])
        self.assertIn(run_id, cache)
        self.assertNotIn(run_id.upper(), cache)
        self.rundb.run_cache.validate()

    def test_20_update_task(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"][0]["active"] = True
        run["tasks"][0]["worker_info"] = self.worker_info
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        self.rundb.connections_counter[self.remote_addr] = 1
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 3,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertFalse(run["task_alive"])
        self.assertTrue("error" in run)
        self.rundb.connections_counter[self.remote_addr] = 1
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 4,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertFalse(run["task_alive"])
        self.assertTrue("info" in run)
        # revive task
        run_ = self.rundb.get_run(run_id)
        run_["tasks"][0]["active"] = True
        self.rundb.buffer(run_, priority=Prio.SAVE_NOW)
        self.rundb.connections_counter[self.remote_addr] = 1
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 4,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertEqual(run, {"task_alive": True})
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 2,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertEqual(run, {"task_alive": False})

    def test_21_the_run_writers_store_the_types_the_schema_states(self):
        # A field states the type it stores, so the writers that fill a live
        # run must store that type: the throughput and rate updates, the
        # scheduler's itp, and the finishing write, whose zeros are float
        # literals the finished-run rule pins. The helper's task is a stub no
        # worker was given, so the run is checked as new_run wrote it.
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"] = []
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        runs_schema.validate(run, fail_fast=True)

        # The two updates walk every unfinished run, and the other tests leave
        # runs with stub tasks behind, so they are pointed at this one.
        with mock.patch.object(self.rundb, "unfinished_runs", {run_id}):
            self.rundb.update_nps_gpm()
            self.rundb.update_itp()
        runs_schema.validate(self.rundb.get_run(run_id), fail_fast=True)

        self.rundb.set_inactive_run(self.rundb.get_run(run_id))
        runs_schema.validate(self.rundb.get_run(run_id), fail_fast=True)

    def test_30_finish(self):
        run_id = self._create_test_run()
        print("run_id: {}".format(run_id))
        run = self.rundb.get_run(run_id)
        run["finished"] = True
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        self.assertTrue(self.rundb.get_run(run_id)["finished"])

    def test_40_list_LTC(self):
        self._create_test_run(finished=True)
        self._create_test_run(tc="40+0.4", finished=True)
        finished_runs = self.rundb.get_finished_runs(limit=3, ltc_only=True)[0]
        self.assertTrue(finished_runs)
        for run in finished_runs:
            print(run["args"]["tc"])
            self.assertGreaterEqual(run["tc_base"], self.rundb.ltc_lower_bound)

    def test_41_finished_text_search_finds_matches_beyond_max_count_window(self):
        now = datetime.now(UTC)
        docs = []
        for index in range(1000):
            docs.append(
                {
                    "_id": ObjectId(),
                    "finished": True,
                    "deleted": False,
                    "args": {
                        "username": "TestRunDbUser",
                        "info": f"recent scope row {index}",
                    },
                    "last_updated": now - timedelta(minutes=index),
                    "tc_base": self.rundb.ltc_lower_bound,
                }
            )
        docs.append(
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "needle outside cap",
                },
                "last_updated": now - timedelta(minutes=1001),
                "tc_base": self.rundb.ltc_lower_bound,
            }
        )

        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                text="needle",
                ltc_only=True,
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertIn("needle outside cap", finished_runs[0]["args"]["info"])
        finally:
            self.rundb.runs.delete_many(
                {"args.info": {"$regex": "^(recent scope row|needle outside cap)"}}
            )

    def test_42_finished_text_search_finds_matches_beyond_explicit_cap(self):
        now = datetime.now(UTC)
        docs = []
        for index in range(3):
            docs.append(
                {
                    "_id": ObjectId(),
                    "finished": True,
                    "deleted": False,
                    "args": {
                        "username": "TestRunDbUser",
                        "info": f"explicit cap row {index}",
                    },
                    "last_updated": now - timedelta(minutes=index),
                    "tc_base": self.rundb.ltc_lower_bound,
                }
            )
        docs.append(
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "explicit needle outside cap",
                },
                "last_updated": now - timedelta(minutes=4),
                "tc_base": self.rundb.ltc_lower_bound,
            }
        )

        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                text="needle",
                ltc_only=True,
                max_count=3,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertIn(
                "explicit needle outside cap", finished_runs[0]["args"]["info"]
            )
        finally:
            self.rundb.runs.delete_many(
                {
                    "args.info": {
                        "$regex": "^(explicit cap row|explicit needle outside cap)"
                    }
                }
            )

    def test_43_text_search_to_info_regex_single_word(self):
        result = self.rundb._text_search_to_info_regex("ltc")
        self.assertEqual(result, r"\bltc\b")

    def test_43b_text_search_to_info_regex_writes_a_nul_as_an_escape(self):
        # MongoDB refuses a pattern holding a NUL, and matches one as \x00.
        result = self.rundb._text_search_to_info_regex('a\x00b "c\x00 d"')
        self.assertEqual(result, r"\ba\x00b\b|c\x00\ d")

    def test_44_text_search_to_info_regex_multiple_words(self):
        result = self.rundb._text_search_to_info_regex("ltc lmr")
        self.assertEqual(result, r"\bltc\b|\blmr\b")

    def test_45_text_search_to_info_regex_quoted_phrase(self):
        result = self.rundb._text_search_to_info_regex('"branch search"')
        self.assertEqual(result, r"branch\ search")

    def test_46_text_search_to_info_regex_negation_returns_none(self):
        result = self.rundb._text_search_to_info_regex("-master ltc")
        self.assertIsNone(result)

    def test_47_text_search_to_info_regex_empty_returns_none(self):
        self.assertIsNone(self.rundb._text_search_to_info_regex(""))
        self.assertIsNone(self.rundb._text_search_to_info_regex("   "))

    def test_48_text_search_to_info_regex_special_chars_escaped(self):
        result = self.rundb._text_search_to_info_regex("a+b")
        self.assertEqual(result, r"\ba\+b\b")

    def test_49_finished_text_only_search_uses_text_index(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "regex path test needle here",
                },
                "last_updated": now - timedelta(minutes=10),
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "regex path test other row",
                },
                "last_updated": now - timedelta(minutes=5),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                text="needle",
                ltc_only=True,
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertIn("needle", finished_runs[0]["args"]["info"])
        finally:
            self.rundb.runs.delete_many({"args.info": {"$regex": "^regex path test"}})

    def test_50_finished_username_plus_text_uses_regex_path(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestSearchUser50",
                    "info": "user text combo needle",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestOtherUser50",
                    "info": "user text combo needle",
                },
                "last_updated": now - timedelta(minutes=2),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                username="TestSearchUser50",
                text="needle",
                ltc_only=True,
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertEqual(finished_runs[0]["args"]["username"], "TestSearchUser50")
        finally:
            self.rundb.runs.delete_many({"args.info": {"$regex": "^user text combo"}})

    def test_51_finished_runs_filters_deleted_rows_after_query(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestDeletedFilterUser",
                    "info": "visible finished row",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": True,
                "args": {
                    "username": "TestDeletedFilterUser",
                    "info": "deleted finished row",
                },
                "last_updated": now,
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                username="TestDeletedFilterUser",
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertEqual(finished_runs[0]["args"]["info"], "visible finished row")
        finally:
            self.rundb.runs.delete_many({"args.username": "TestDeletedFilterUser"})

    def test_52_finished_runs_default_limit_returns_all_matches(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user",
                    "info": "limit zero visible row 1",
                },
                "last_updated": now,
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user",
                    "info": "limit zero visible row 2",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                username="limit-zero-user",
            )
            self.assertEqual(count, 2)
            self.assertEqual(len(finished_runs), 2)
            self.assertEqual(
                [run["args"]["info"] for run in finished_runs],
                ["limit zero visible row 1", "limit zero visible row 2"],
            )
        finally:
            self.rundb.runs.delete_many({"args.username": "limit-zero-user"})

    def test_53_finished_runs_limit_zero_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "limit must be None or a positive integer"
        ):
            self.rundb.get_finished_runs(limit=0)

    def test_54_finished_runs_multi_username_default_limit_returns_all(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user-a",
                    "info": "multi limit zero row a",
                },
                "last_updated": now,
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user-b",
                    "info": "multi limit zero row b",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                usernames=["limit-zero-user-a", "limit-zero-user-b"],
            )
            self.assertEqual(count, 2)
            self.assertEqual(len(finished_runs), 2)
            self.assertEqual(
                [run["args"]["username"] for run in finished_runs],
                ["limit-zero-user-a", "limit-zero-user-b"],
            )
        finally:
            self.rundb.runs.delete_many(
                {"args.username": {"$in": ["limit-zero-user-a", "limit-zero-user-b"]}}
            )

    def test_55_finished_runs_multi_username_missing_last_updated_is_safe(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": "z-has-last-updated",
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "heap-safe-user-a",
                    "info": "timestamped row",
                },
                "last_updated": now,
            },
            {
                "_id": "a-missing-last-updated",
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "heap-safe-user-b",
                    "info": "missing timestamp row",
                },
            },
            {
                "_id": "b-none-last-updated",
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "heap-safe-user-c",
                    "info": "none timestamp row",
                },
                "last_updated": None,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                usernames=[
                    "heap-safe-user-a",
                    "heap-safe-user-b",
                    "heap-safe-user-c",
                ],
                limit=3,
            )
            self.assertEqual(count, 3)
            self.assertEqual(
                [run["args"]["username"] for run in finished_runs],
                [
                    "heap-safe-user-a",
                    "heap-safe-user-b",
                    "heap-safe-user-c",
                ],
            )
        finally:
            self.rundb.runs.delete_many(
                {
                    "args.username": {
                        "$in": [
                            "heap-safe-user-a",
                            "heap-safe-user-b",
                            "heap-safe-user-c",
                        ]
                    }
                }
            )

    def test_56_finished_runs_read_a_time_window(self):
        # `last_updated` holds the window's start and `until` leaves out its
        # end, on one user's runs, on several merged and on all of them.
        now = datetime.now(UTC).replace(microsecond=0)
        users = ["window-user-a", "window-user-b"]
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {"username": users[age % 2], "info": "window row"},
                "last_updated": now - timedelta(minutes=age),
            }
            for age in range(4)
        ]
        self.rundb.runs.insert_many(docs)
        start, end = now - timedelta(minutes=2), now - timedelta(minutes=1)
        try:
            for filters in (
                {"username": users[0]},
                {"usernames": users, "limit": 10},
                {},
            ):
                finished_runs, count = self.rundb.get_finished_runs(
                    **filters, last_updated=start, until=now
                )
                ages = [
                    (now - run["last_updated"]) // timedelta(minutes=1)
                    for run in finished_runs
                    if run["args"]["username"] in users
                ]
                expected = [1, 2] if "username" not in filters else [2]
                self.assertEqual(ages, expected, filters)
                if filters:
                    self.assertEqual(count, len(expected), filters)
            finished_runs, _ = self.rundb.get_finished_runs(
                usernames=users, limit=10, until=end
            )
            self.assertEqual(len(finished_runs), 2)
        finally:
            self.rundb.runs.delete_many({"args.username": {"$in": users}})

    def test_57_finished_runs_read_the_runs_that_set_an_arch_filter(self):
        now = datetime.now(UTC)
        user = "arch-filter-user"
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {"username": user, "info": "arch row", **arch_filter},
                "last_updated": now - timedelta(minutes=age),
            }
            for age, arch_filter in enumerate(
                (
                    {"arch_filter": "avx2"},
                    {"arch_filter": ""},
                    {"arch_filter": "avx2"},
                    {"arch_filter": "icl"},
                    {},
                )
            )
        ]
        self.rundb.runs.insert_many(docs)
        try:
            # A run that sets no filter, or an empty one, adds none.
            arch_filters = self.rundb.get_finished_runs_arch_filters(
                username=user, max_time_ms=2000
            )
            self.assertEqual(sorted(arch_filters), ["avx2", "icl"])
            finished_runs, count = self.rundb.get_finished_runs(
                username=user, arch_filters=["avx2"], max_time_ms=2000
            )
            self.assertEqual(count, 2)
            self.assertEqual(
                [run["_id"] for run in finished_runs], [docs[0]["_id"], docs[2]["_id"]]
            )
            # A count past its time bound is past it without the hint too, so
            # it is not read again.
            timeout = ExecutionTimeout("time limit exceeded")
            with (
                mock.patch.object(
                    self.rundb.runs, "count_documents", side_effect=timeout
                ) as count_documents,
                self.assertRaises(ExecutionTimeout),
            ):
                self.rundb.get_finished_runs(username=user, max_time_ms=1)
            count_documents.assert_called_once()
        finally:
            self.rundb.runs.delete_many({"args.username": user})

    def test_58_finished_runs_read_the_runs_that_set_an_option(self):
        user = "option-user"
        options = [
            ("Hash=16 nodestime=600", "Hash=16"),
            ("Hash=16", "SyzygyPath=/a.b"),
            ("nodestimeX=1", ""),
            ("a+b=1", ""),
            ("", "Threads=2 NODESTIME=10"),
            ("aab=1", ""),
        ]
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {"username": user, "new_options": new, "base_options": base},
                "last_updated": datetime.now(UTC),
            }
            for new, base in options
        ]
        self.rundb.runs.insert_many(docs)
        try:
            # A name matched whole and whatever its case, in either engine's
            # options, and as written: a pattern character matches itself.
            for option, expected in (
                ("nodestime", [0, 4]),
                ("SYZYGYPATH", [1]),
                ("a+b", [3]),
                ("aab", [5]),
                ("time", []),
            ):
                finished_runs, count = self.rundb.get_finished_runs(
                    username=user, option=option
                )
                ids = {run["_id"] for run in finished_runs}
                self.assertEqual(
                    sorted(i for i, doc in enumerate(docs) if doc["_id"] in ids),
                    expected,
                    option,
                )
                self.assertEqual(count, len(expected), option)
        finally:
            self.rundb.runs.delete_many({"args.username": user})

    def test_60_has_run_pgns_matches_only_the_run_task_pgns(self):
        run_id = "0123456789abcdef01234567"
        other_run_id = "0123456789abcdef01234568"
        self.assertFalse(self.rundb.has_run_pgns(run_id))

        self.rundb.upload_pgn(f"{other_run_id}-0", gzip.compress(b"pgn"))
        self.assertFalse(self.rundb.has_run_pgns(run_id))

        self.rundb.upload_pgn(f"{run_id}-3", gzip.compress(b"pgn"))
        self.assertTrue(self.rundb.has_run_pgns(run_id))

    def test_90_delete_runs(self):
        for run in self.rundb.runs.find():
            if run["args"]["username"] == "TestRunDbUser" and "deleted" not in run:
                print("del ")
                run["deleted"] = True
                run["finished"] = True
                for w in run["tasks"]:
                    w["pending"] = False
                self.rundb.buffer(run, priority=Prio.SAVE_NOW)

    def test_flips(self):
        random.seed(0)
        for _ in range(0, 100):
            L = random.randint(0, 1000)
            a = [random.choice((-1, 1)) for _ in range(0, L)]
            b = _pack_flips(a)
            self.assertTrue(isinstance(b, bytes))
            c = _unpack_flips(b, length=L)
            self.assertEqual(a, c)


class UpdateBooksTest(unittest.TestCase):
    BOOK = {
        "total": 10,
        "white": 4,
        "black": 6,
        "min_depth": None,
        "max_depth": 8,
        "sri": "sha384-" + "A" * 64,
    }

    @classmethod
    def setUpClass(cls):
        cls.rundb = test_support.get_rundb()

    def setUp(self):
        stored = self.rundb.kvstore.get("books")
        loaded = self.rundb.books
        self.addCleanup(setattr, self.rundb, "books", loaded)
        if stored is None:
            self.addCleanup(self.rundb.kvstore.pop, "books", None)
        else:
            self.addCleanup(self.rundb.kvstore.__setitem__, "books", stored)

    def _update_books_from(self, books):
        download = mock.patch.object(
            gh, "download_from_github", return_value=json.dumps(books).encode()
        )
        with download:
            self.rundb.update_books()

    def test_a_book_gaining_a_field_is_stored_with_the_declared_fields(self):
        self._update_books_from({"UHO.epd": {**self.BOOK, "description": "x"}})
        self.assertEqual(self.rundb.books, {"UHO.epd": self.BOOK})
        self.assertEqual(self.rundb.kvstore["books"], {"UHO.epd": self.BOOK})
        self.assertIn(self.rundb.books, books_schema)

    def test_a_book_missing_a_field_keeps_the_stored_books(self):
        self._update_books_from({"UHO.epd": self.BOOK})
        self._update_books_from({"UHO2.epd": {"total": 10}})
        self.assertEqual(self.rundb.books, {"UHO.epd": self.BOOK})
        self.assertEqual(self.rundb.kvstore["books"], {"UHO.epd": self.BOOK})


if __name__ == "__main__":
    unittest.main()
