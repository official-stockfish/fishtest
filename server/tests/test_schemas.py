"""Pin the sets the valgebra schemas denote.

The schemas are the only place Fishtest states the shape of a document before it
reaches the database, so each case below fixes one decision: a leaf's members, a
record's required and optional keys, or a cross-field rule that no single field
can express.
"""

import copy
import ipaddress
import json
import math
import sys
import unittest
from datetime import UTC, datetime
from itertools import combinations
from typing import Annotated, Literal

import annotated_types as at
import bson
from bson.objectid import ObjectId
from valgebra import (
    ValidationError,
    Validator,
    anything,
    complement,
    intersection,
    nothing,
    union,
)

from fishtest import schemas as s
from fishtest import spsa_workflow, util
from fishtest.stats import stat_util

OID = ObjectId("64e74776a170cb1f26fa3930")
RUN_ID = "64e74776a170cb1f26fa3930"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
LONG_WORKER = "host-4cores-abcd1234-abcd"
SHORT_WORKER = "host-4cores-abcd1234"
RUN_REF = {"run_id": "64e74776a170cb1f26fa3930", "run": "patch-abcdef0"}
# One document per action, so reachability is shown rather than not-disproven.
ACTION_WITNESSES = {
    "failed_task": {**RUN_REF, "worker": LONG_WORKER, "task_id": 0, "message": "m"},
    "crash_or_time": {**RUN_REF, "worker": LONG_WORKER, "task_id": 0, "message": "m"},
    "dead_task": {**RUN_REF, "worker": LONG_WORKER, "task_id": 0},
    "system_event": {"username": "fishtest.system", "message": "m"},
    "new_run": {**RUN_REF, "message": "m"},
    "upload_nn": {"nn": "nn-0000000000a0.nnue"},
    "modify_run": {**RUN_REF, "message": "m"},
    "delete_run": {**RUN_REF},
    "stop_run": {**RUN_REF, "message": "m"},
    "finished_run": {**RUN_REF, "message": "m"},
    "approve_run": {**RUN_REF, "message": "approved"},
    "purge_run": {**RUN_REF, "message": "m"},
    "block_user": {"user": "someone", "message": "blocked"},
    "accept_user": {"user": "someone", "message": "accepted"},
    "block_worker": {"worker": SHORT_WORKER, "message": "blocked"},
    "log_message": {"message": "m"},
    "worker_log": {"worker": LONG_WORKER, "message": "m"},
}

ACTION_NAMES = (
    "failed_task",
    "crash_or_time",
    "dead_task",
    "system_event",
    "new_run",
    "upload_nn",
    "modify_run",
    "delete_run",
    "stop_run",
    "finished_run",
    "approve_run",
    "purge_run",
    "block_user",
    "accept_user",
    "block_worker",
    "log_message",
    "worker_log",
)

ZERO_RESULTS = {
    "wins": 0,
    "draws": 0,
    "losses": 0,
    "crashes": 0,
    "time_losses": 0,
    "pentanomial": [0, 0, 0, 0, 0],
}

WORKER_INFO_API = {
    "uname": "Linux 6.1",
    "architecture": ["64bit", "ELF"],
    "concurrency": 4,
    "max_memory": 8192,
    "min_threads": 1,
    "username": "user00",
    "version": 325,
    "python_version": [3, 14, 0],
    "gcc_version": [13, 2, 0],
    "compiler": "g++",
    "unique_key": "abcd1234-abcd-abcd-abcd-abcdef012345",
    "modified": False,
    "worker_arch": "x86-64-avx2",
    "ARCH": "x86-64",
    "nps": 1000000.0,
    "near_github_api_limit": False,
}

WORKER_INFO_RUNS = {
    **WORKER_INFO_API,
    "remote_addr": "1.2.3.4",
    "country_code": "IT",
}

SPRT = {
    "alpha": 0.05,
    "beta": 0.05,
    "elo0": 0.0,
    "elo1": 2.0,
    "elo_model": "normalized",
    "state": "",
    "llr": 0.0,
    "batch_size": 32,
    "lower_bound": -math.log(19),
    "upper_bound": math.log(19),
    "lost_samples": 0,
}

ARGS = {
    "base_tag": "master",
    "new_tag": "patch",
    "base_nets": ["nn-0000000000a0.nnue"],
    "new_nets": ["nn-0000000000a1.nnue"],
    "num_games": 100,
    "tc": "10+0.1",
    "new_tc": "10+0.1",
    "book": "UHO_Lichess.epd",
    "book_depth": "8",
    "threads": 1,
    "resolved_base": "a" * 40,
    "resolved_new": "b" * 40,
    "msg_base": "base msg",
    "msg_new": "new msg",
    "base_options": "Hash=16",
    "new_options": "Hash=16",
    "info": "",
    "base_signature": "123456",
    "new_signature": "123457",
    "username": "user00",
    "tests_repo": "https://github.com/official-stockfish/Stockfish",
    "auto_purge": False,
    "throughput": 100,
    "itp": 100.0,
    "priority": 0,
    "adjudication": True,
    "sprt": SPRT,
}

SPSA = {
    "A": 50,
    "alpha": 0.602,
    "gamma": 0.101,
    "raw_params": "p,1,0,2,0.1,0.02",
    "iter": 0,
    "num_iter": 100,
    "params": [
        {
            "name": "p",
            "start": 1.0,
            "min": 0.0,
            "max": 2.0,
            "c_end": 0.1,
            "r_end": 0.02,
            "c": 0.1,
            "a_end": 1.0,
            "a": 1.0,
            "theta": 1.0,
        }
    ],
}

TASK = {
    "num_games": 100,
    "active": False,
    "last_updated": NOW,
    "start": 0,
    "stats": ZERO_RESULTS,
    "worker_info": WORKER_INFO_RUNS,
}

# A finished run whose aggregates match its single inactive, zero-scoring task.
RUN = {
    "_id": OID,
    "version": s.RUN_VERSION,
    "start_time": NOW,
    "last_updated": NOW,
    "tc_base": 10.0,
    "approved": True,
    "approver": "user00",
    "finished": True,
    "deleted": False,
    "failed": False,
    "failures": 0,
    "is_green": False,
    "is_yellow": False,
    "workers": 0,
    "cores": 0,
    "committed_games": 0,
    "total_games": 100,
    "results": ZERO_RESULTS,
    "nps": 0.0,
    "games_per_minute": 0.0,
    "args": ARGS,
    "tasks": [TASK],
    "bad_tasks": [],
}


def run_with(**changes):
    run = copy.deepcopy(RUN)
    run.update(copy.deepcopy(changes))
    return run


class TestLeaves(unittest.TestCase):
    def assert_members(self, schema, members, non_members):
        for value in members:
            self.assertTrue(schema.is_valid(value), f"{value!r} should be a member")
        for value in non_members:
            self.assertFalse(schema.is_valid(value), f"{value!r} should be rejected")

    def test_run_id(self):
        self.assert_members(s.run_id, [RUN_ID], ["", "zz", RUN_ID + "0", OID, None])

    def test_run_id_pgns(self):
        self.assert_members(
            s.run_id_pgns, [f"{RUN_ID}-0", f"{RUN_ID}-12"], [RUN_ID, f"{RUN_ID}-01"]
        )

    def test_worker_names(self):
        self.assert_members(
            s.short_worker_name,
            ["host-4cores-abcd1234"],
            ["host-4cores-abcd1234-abcd", "host", 4],
        )
        self.assert_members(
            s.long_worker_name,
            ["host-4cores-abcd1234-abcd", "host-4cores-abcd1234-abcd*"],
            ["host-4cores-abcd1234"],
        )

    def test_username(self):
        self.assert_members(s.username, ["ab", "user00"], ["a", "user-00", ""])
        self.assert_members(
            s.action_username, ["fishtest.system", "user00"], ["fishtest system"]
        )

    def test_legacy_username_reads_the_startup_set(self):
        self.assertFalse(s.username.is_valid("a"))
        s.legacy_usernames.add("a")
        try:
            self.assertTrue(s.username.is_valid("a"))
        finally:
            s.legacy_usernames.discard("a")

    def test_numbers(self):
        # An int is not a float and a float is not an int: each field says
        # which one it stores.
        self.assert_members(s.ufloat, [0.0, 1.5], [0, 1, -0.5, "0", None])
        self.assert_members(s.sfloat, [0.5], [0.0, -1.0, 1])
        self.assert_members(s.finite_float, [-1.5, 0.0, 1e308], [0, 1, "0", None])
        self.assert_members(s.uint, [0, 1], [-1, 0.0, 1.5, "1"])
        self.assert_members(s.suint, [1], [0, -1, 1.0])
        self.assert_members(s.game_count, [0, 2, 100], [1, 3, -2, 2.0])

    def test_a_float_field_is_finite(self):
        # `load` reads a number past the float range as an infinity, and
        # `float()` reads "inf" and "nan" from a form: no float field takes one.
        self.assertEqual(Validator(float).load("1e400"), math.inf)
        with self.assertRaises(ValidationError):
            s.finite_float.load("1e400")
        for schema in (s.finite_float, s.ufloat, s.sfloat):
            for text in ("inf", "-inf", "nan", "1e400"):
                self.assertNotIn(float(text), schema, text)

    def test_datetime_utc(self):
        self.assert_members(s.datetime_utc, [NOW], [datetime(2026, 1, 1), NOW.date()])

    def test_book(self):
        self.assert_members(
            s.book, ["UHO.epd", "UHO.pgn"], ["UHO.txt", "UHO", "", "UHO.epd\n"]
        )

    def test_repos(self):
        self.assert_members(
            s.github_repo,
            ["https://github.com/a/b", "https://www.github.com/a/b"],
            ["https://github.com/a/b/", "http://github.com/a/b", ""],
        )
        self.assert_members(
            s.github_repo_input,
            ["https://github.com/a/b", "https://github.com/a/b/"],
            ["https://gitlab.com/a/b", ""],
        )
        self.assert_members(s.tests_repo_input, ["", "https://github.com/a/b/"], ["x"])

    def test_gzip_data(self):
        self.assert_members(
            s.gzip_data, [b"\x1f\x8b\x08\x00"], [b"", b"PK\x03\x04", "\x1f\x8b"]
        )

    def test_option_list(self):
        self.assert_members(
            s.option_list,
            ["", "Hash=16", "Hash=16 Threads=2"],
            ["Hash=16  Threads=2", "Hash", "Hàsh=16"],
        )

    def test_ip_address(self):
        self.assert_members(
            s.ip_address,
            ["1.2.3.4", "::1", "2001:db8::1:2", "::ffff:1.2.3.4", "fe80::1%eth0"],
            ["1.2.3.4.5", "1.2.3", "1.2.3.256", "", 16909060],
        )

    def test_the_ipv4_pattern_is_what_ipaddress_reads(self):
        # The pattern settles an IPv4 address with no call into Python, and the
        # predicate beside it reads an IPv6 one alone, so the two together admit
        # the strings `ipaddress` does: every octet of up to three digits is
        # asked at each place, with the spellings either might read otherwise.
        def is_read(address):
            try:
                ipaddress.ip_address(address)
            except ValueError:
                return False
            return True

        octets = [f"{n:0{width}}" for width in (1, 2, 3) for n in range(1000)]
        octets += ["", " 1", "1 ", "+1", "-1", "1_0", "0x1", "\u0661", "1\n"]
        places = ("{}.0.0.1", "10.{}.0.1", "10.0.{}.1", "10.0.0.{}", "::ffff:10.0.0.{}")
        addresses = [place.format(octet) for octet in octets for place in places]
        addresses += ["", "1.2.3", "1.2.3.4.5", "1.2.3.4/32", "1.2.3.4%1", "::1/64"]
        for address in addresses:
            read = is_read(address)
            self.assertEqual(s.ip_address.is_valid(address), read, repr(address))
            # An IPv6 address holds a colon, and an IPv4 one none.
            self.assertEqual(
                s.ipv4_address.is_valid(address),
                read and ":" not in address,
                repr(address),
            )

    def test_an_ipv4_address_is_settled_without_the_predicate(self):
        # A union asks the branch that runs a predicate only of a value its
        # other branches refuse.
        self.assertEqual(s.ipv4_address.relation_to(s.ip_address), "subset")
        asked = []

        def is_asked(value):
            asked.append(value)
            return True

        rule = Annotated[str, at.Predicate(is_asked)]
        address = s.ipv4_address | Validator(rule)
        self.assertTrue(address.is_valid("1.2.3.4"))
        address.validate("1.2.3.4")
        self.assertEqual(asked, [])
        self.assertTrue(address.is_valid("::1"))
        self.assertEqual(asked, ["::1"])

    def test_email(self):
        self.assert_members(s.email, ["user@example.com"], ["user@", "user", ""])

    def test_regex_pattern(self):
        self.assert_members(s.regex_pattern, ["[a-z]+", ""], ["[a-z", 1])

    def test_residual_color(self):
        self.assert_members(s.residual_color, ["green", "red"], ["blue", None])

    def test_a_literal_admits_only_its_constants_type(self):
        # A literal admits the values equal to its constant and of its type, so
        # 0 is not 0.0 and 1 is not True.
        finished = Validator({"nps": 0.0})
        self.assertTrue(finished.is_valid({"nps": 0.0}))
        self.assertFalse(finished.is_valid({"nps": 0}))


class TestAlgebraRecipes(unittest.TestCase):
    def test_has(self):
        self.assertTrue(s.has("a", "b").is_valid({"a": 1, "b": 2, "c": 3}))
        self.assertFalse(s.has("a", "b").is_valid({"a": 1}))
        self.assertFalse(s.has("a").is_valid("not a mapping"))

    def test_key_cardinality(self):
        self.assertTrue(s.at_least_one_of("a", "b").is_valid({"b": 1}))
        self.assertFalse(s.at_least_one_of("a", "b").is_valid({"c": 1}))
        self.assertTrue(s.at_most_one_of("a", "b").is_valid({}))
        self.assertFalse(s.at_most_one_of("a", "b").is_valid({"a": 1, "b": 2}))
        self.assertTrue(s.one_of("a", "b").is_valid({"a": 1}))
        self.assertFalse(s.one_of("a", "b").is_valid({}))
        self.assertFalse(s.one_of("a", "b").is_valid({"a": 1, "b": 2}))

    def test_implies(self):
        schema = s.implies(s.open_record({"a": True}), s.open_record({"b": 1}))
        self.assertTrue(schema.is_valid({"a": True, "b": 1}))
        self.assertFalse(schema.is_valid({"a": True, "b": 2}))
        self.assertTrue(schema.is_valid({"a": False, "b": 2}))

    def test_implies_admits_what_the_condition_leaves(self):
        # The rule is "outside the condition, or in the consequent", the set
        # the two intersections denote.
        condition, then = s.has("a"), s.has("b")
        spelled_out = union(
            intersection(condition, then),
            intersection(complement(condition), anything),
        )
        self.assertTrue(s.implies(condition, then).is_equivalent(spelled_out))

    def test_list_of_is_the_fixed_length_list(self):
        self.assertTrue(
            s.list_of(3, s.uint).is_equivalent(Validator([s.uint, s.uint, s.uint]))
        )
        self.assertTrue(s.list_of(1, s.uint).is_valid([0]))
        for value in ([], [0, 0], [-1], (0,)):
            self.assertFalse(s.list_of(1, s.uint).is_valid(value), repr(value))

    def test_open_record_leaves_nested_records_closed(self):
        schema = s.open_record({"inner": {"x": 1}})
        self.assertTrue(schema.is_valid({"inner": {"x": 1}, "extra": "ok"}))
        self.assertFalse(schema.is_valid({"inner": {"x": 1, "extra": "no"}}))
        # A nested record that takes extra keys is an open record too.
        both = s.open_record({"inner": s.open_record({"x": 1})})
        self.assertTrue(both.is_valid({"inner": {"x": 1, "extra": "ok"}, "extra": 0}))
        self.assertFalse(both.is_valid({"inner": {"x": 2, "extra": "ok"}}))

    def test_a_key_narrowed_by_a_pattern_keys_a_clause(self):
        # A `str` narrowed by a pattern names a language of keys, so the mapping
        # is keyed by it, and a relation reads the keys.
        keyed = Validator({s.run_id: int})
        self.assertTrue(keyed.is_valid({RUN_ID: 1}))
        self.assertFalse(keyed.is_valid({"not-a-run-id": 1}))
        self.assertFalse(keyed.is_valid({RUN_ID: "not an int"}))
        self.assertEqual(keyed.relation_to(dict[str, int]), "subset")
        self.assertEqual(Validator(dict[str, int]).relation_to(keyed), "not_subset")
        # A declared field is governed by the field, not by the clause.
        record = Validator({"last": str, s.run_id: int})
        self.assertTrue(record.is_valid({"last": "x", RUN_ID: 1}))
        self.assertFalse(record.is_valid({"last": "x", "other": 1}))

    def test_keys_in_constrains_the_keys_beside_the_mapping(self):
        # A key narrowed by a predicate is refused where it is written; the key
        # shape rides a predicate beside the mapping instead.
        with self.assertRaises(NotImplementedError):
            Validator({s.ip_address: int})
        keyed = intersection(dict[str, int], s.keys_in(s.ip_address))
        self.assertTrue(keyed.is_valid({"1.2.3.4": 1}))
        self.assertFalse(keyed.is_valid({"not-an-ip": 1}))
        self.assertFalse(keyed.is_valid({"1.2.3.4": "not an int"}))
        # A declared field is governed by the field, not by the clause, so it is
        # exempt from the key shape.
        record = intersection({"last": str, str: int}, s.keys_in(s.ip_address, "last"))
        self.assertTrue(record.is_valid({"last": "x", "1.2.3.4": 1}))
        self.assertFalse(record.is_valid({"last": "x", "other": 1}))


class TestDocuments(unittest.TestCase):
    def test_user(self):
        user = {
            "_id": OID,
            "username": "user00",
            "password": "secret",
            "registration_time": NOW,
            "pending": False,
            "blocked": False,
            "email": "user00@example.com",
            "groups": ["approvers"],
            "tests_repo": "",
            "machine_limit": 16,
        }
        s.user_schema.validate(user)
        self.assertFalse(s.user_schema.is_valid({**user, "groups": ["a", "a"]}))
        self.assertFalse(s.user_schema.is_valid({**user, "unknown": 1}))
        self.assertFalse(
            s.user_schema.is_valid({k: v for k, v in user.items() if k != "email"})
        )

    def test_worker(self):
        worker = {
            "worker_name": "host-4cores-abcd1234",
            "blocked": False,
            "message": "hello",
            "last_updated": NOW,
        }
        s.worker_schema.validate(worker)
        self.assertFalse(s.worker_schema.is_valid({**worker, "message": "x" * 501}))

    def test_pgns(self):
        record = {"run_id": f"{RUN_ID}-0", "pgn_zip": b"\x1f\x8b\x08\x00", "size": 4}
        s.pgns_schema.validate(record)
        self.assertFalse(s.pgns_schema.is_valid({**record, "size": 5}))

    def test_nn_requires_both_tests_when_one_is_present(self):
        net = {"downloads": 0, "name": "nn-0000000000a0.nnue", "user": "user00"}
        s.nn_schema.validate(net)
        self.assertFalse(s.nn_schema.is_valid({**net, "is_master": True}))
        tested = {
            **net,
            "is_master": True,
            "first_test": {"date": NOW, "id": RUN_ID},
            "last_test": {"date": NOW, "id": RUN_ID},
        }
        s.nn_schema.validate(tested)
        backwards = copy.deepcopy(tested)
        backwards["first_test"]["date"] = datetime(2027, 1, 1, tzinfo=UTC)
        self.assertFalse(s.nn_schema.is_valid(backwards))

    def test_action_is_a_tagged_union(self):
        action = {
            "_id": OID,
            "time": 1.0,
            "action": "system_event",
            "username": "fishtest.system",
            "message": "started",
        }
        s.action_schema.validate(action)
        # the discriminant selects the branch: another action's fields do not fit
        self.assertFalse(s.action_schema.is_valid({**action, "action": "new_run"}))
        self.assertFalse(s.action_schema.is_valid({**action, "action": "unknown"}))
        # system_event is the one action reserved to the system user
        self.assertFalse(s.action_schema.is_valid({**action, "username": "user00"}))

    def test_action_stop_run_needs_worker_and_task_together(self):
        action = {
            "_id": OID,
            "time": 1.0,
            "action": "stop_run",
            "username": "user00",
            "run_id": RUN_ID,
            "run": "patch-abcdef0",
            "message": "stopped",
        }
        s.action_schema.validate(action)
        self.assertFalse(s.action_schema.is_valid({**action, "task_id": 0}))
        s.action_schema.validate(
            {**action, "task_id": 0, "worker": "host-4cores-abcd1234-abcd"}
        )

    def test_api_request(self):
        request = {
            "password": "secret",
            "worker_info": WORKER_INFO_API,
            "run_id": RUN_ID,
            "task_id": 0,
            "stats": ZERO_RESULTS,
        }
        s.api_schema.validate(request)
        # a task_id is only meaningful beside its run_id
        self.assertFalse(
            s.api_schema.is_valid({k: v for k, v in request.items() if k != "run_id"})
        )
        # the access check reads the same body, and admits the extra keys
        s.api_access_schema.validate(request)
        # a bool is an int to Python, and no index or count is one
        self.assertFalse(s.api_schema.is_valid({**request, "task_id": True}))
        self.assertFalse(
            s.api_schema.is_valid(
                {**request, "worker_info": {**WORKER_INFO_API, "concurrency": True}}
            )
        )

    def test_a_worker_message_is_narrowed_to_what_an_action_holds(self):
        # The API accepts any string and an action caps it, so the server
        # narrows in between; without that a long report was accepted and then
        # dropped when the action failed to validate.
        long_message = "x" * (s.ACTION_MESSAGE_SIZE + 1)
        request = {
            "password": "secret",
            "worker_info": WORKER_INFO_API,
            "message": long_message,
        }
        s.api_schema.validate(request)
        self.assertFalse(s.action_message.is_valid(long_message))
        self.assertTrue(
            s.action_message.is_valid(long_message[: s.ACTION_MESSAGE_SIZE])
        )

    def test_action_query_says_what_a_filter_may_ask(self):
        # The three shapes the notifications client posts.
        for query in (
            {
                "action": {"$in": ["finished_run", "stop_run", "delete_run"]},
                "run_id": RUN_ID,
                "time": {"$gte": 1.0},
            },
            {
                "action": {"$in": ["finished_run", "stop_run", "delete_run"]},
                "run_id": {"$in": [RUN_ID]},
            },
            {"action": "new_run", "run_id": RUN_ID},
        ):
            s.action_query_schema.validate(query)
        # An empty filter is the documented "recent actions".
        s.action_query_schema.validate({})
        # The operators the server's own query builder uses.
        s.action_query_schema.validate({"action": {"$nin": ["system_event"]}})
        s.action_query_schema.validate({"time": {"$lte": 1.0}})
        # The boolean operators nest, which is what `recursive` ties.
        s.action_query_schema.validate(
            {"$or": [{"action": "new_run"}, {"$and": [{"username": "user00"}]}]}
        )

    def test_action_query_refuses_code_patterns_and_unbounded_work(self):
        for query in (
            # Each of these runs the caller's own code on the database server.
            {"$where": "function () { return true; }"},
            {"$expr": {"$gt": ["$time", 0]}},
            {"action": {"$function": {"body": "function () {}", "args": []}}},
            {"action": {"$accumulator": {"init": "function () {}"}}},
            # A pattern is a way to spend the server's time.
            {"run_id": {"$regex": "(a+)+$"}},
            {"$text": {"$search": "anything"}},
            # And so is an unbounded list of terms.
            {"action": {"$in": ["new_run"] * (s.ACTION_QUERY_LIST_MAX + 1)}},
            {"$or": [{"action": "new_run"}] * (s.ACTION_QUERY_CLAUSE_MAX + 1)},
            # MongoDB refuses an empty clause list; so does this, by name.
            {"$or": []},
            # A field an action does not carry, and a value no comparison takes.
            {"not_an_action_field": 1},
            {"action": {"$gt": {"nested": "document"}}},
            {"action": {"$in": "not a list"}},
            # A filter is a document.
            [],
            "a string",
            None,
        ):
            self.assertFalse(s.action_query_schema.is_valid(query), repr(query))

    def test_action_query_numbers_are_json_numbers(self):
        # NaN is no JSON number, at the top or in a list; an infinity is one.
        for query in (
            {"time": math.nan},
            {"time": {"$gt": math.nan}},
            {"time": {"$in": [1.0, math.nan]}},
        ):
            self.assertFalse(s.action_query_schema.is_valid(query), repr(query))
        for query in ({"time": math.inf}, {"time": {"$lt": -math.inf}}):
            self.assertTrue(s.action_query_schema.is_valid(query), repr(query))
        self.assertEqual(
            s.action_query_schema.load(b'{"time": 1e400}'), {"time": math.inf}
        )

    def test_a_filter_integer_past_64_bits_is_compared_as_a_float(self):
        # JSON writes 10000000000000000000 and 1e19 alike, and MongoDB encodes
        # no integer past 64 bits: each is written as the float it is, one past
        # the float range as an infinity, and every other value is kept.
        query = {
            "$or": [
                {"task_id": 2**63},
                {"time": {"$in": [-(2**63) - 1, 10**400, -(10**400), 7]}},
            ],
            "run": True,
            "task_id": 2**63 - 1,
        }
        self.assertRaises(OverflowError, bson.encode, query)
        stored = s.bson_numbers(query)
        self.assertEqual(
            stored,
            {
                "$or": [
                    {"task_id": 2.0**63},
                    {"time": {"$in": [-(2.0**63), math.inf, -math.inf, 7]}},
                ],
                "run": True,
                "task_id": 2**63 - 1,
            },
        )
        self.assertIs(type(stored["$or"][0]["task_id"]), float)
        self.assertIs(type(stored["task_id"]), int)
        self.assertIs(stored["run"], True)
        bson.encode(stored)

    def test_an_anonymous_filter_is_one_notifications_js_sends(self):
        # Every anonymous filter is one a login may ask, so the endpoint parses
        # a body once and checks the narrower set on the result.
        anonymous = s.anonymous_actions_query_schema
        self.assertEqual(anonymous.relation_to(s.action_query_schema), "subset")
        self.assertEqual(s.action_query_schema.relation_to(anonymous), "not_subset")
        finished = ["finished_run", "stop_run", "delete_run"]
        widest = [RUN_ID] * s.ANONYMOUS_ACTIONS_RUN_IDS_MAX
        for query in (
            {"action": {"$in": finished}, "run_id": RUN_ID, "time": {"$gte": 1.5}},
            {"action": {"$in": finished}, "run_id": {"$in": widest}},
            {"action": "new_run", "run_id": RUN_ID},
        ):
            self.assertTrue(anonymous.is_valid(query), repr(query))
        for query in (
            {},
            {"action": "new_run"},
            {"run_id": {"$in": [*widest, RUN_ID]}},
            {"run_id": RUN_ID, "action": "failed_task"},
            {"run_id": RUN_ID, "time": {"$gte": 2**63}},
            {"run_id": RUN_ID, "time": {"$gte": True}},
            {"run_id": RUN_ID, "time": {"$lt": 1.5}},
            {"run_id": RUN_ID, "username": "user00"},
        ):
            self.assertFalse(anonymous.is_valid(query), repr(query))

    def test_action_query_names_the_key_it_refused(self):
        with self.assertRaises(ValidationError) as caught:
            s.action_query_schema.validate({"$where": "x"}, limit=1)
        self.assertEqual(caught.exception.path, ("$where",))

    def test_results_must_agree_with_the_pentanomial(self):
        s.results_schema.validate(ZERO_RESULTS)
        self.assertFalse(s.results_schema.is_valid({**ZERO_RESULTS, "wins": 1}))


class TestRunsSchema(unittest.TestCase):
    def test_valid_run(self):
        s.runs_schema.validate(RUN, limit=1)

    def test_aggregates_must_match_the_tasks(self):
        for field, value in [
            ("cores", 1),
            ("workers", 1),
            ("committed_games", 1),
            ("total_games", 2),
        ]:
            self.assertFalse(s.runs_schema.is_valid(run_with(**{field: value})), field)

    def test_finished_run_is_idle(self):
        self.assertFalse(s.runs_schema.is_valid(run_with(nps=1.0)))
        running = run_with(finished=False, workers=1, cores=4, committed_games=100)
        running["tasks"][0]["active"] = True
        s.runs_schema.validate(running, limit=1)

    def test_flags_are_exclusive(self):
        self.assertFalse(
            s.runs_schema.is_valid(run_with(is_green=True, is_yellow=True))
        )

    def test_failed_run_has_failures(self):
        self.assertFalse(s.runs_schema.is_valid(run_with(failed=True, failures=0)))

    def test_approval_carries_an_approver(self):
        self.assertFalse(s.runs_schema.is_valid(run_with(approved=True, approver="")))
        self.assertFalse(s.runs_schema.is_valid(run_with(approved=False)))

    def test_sprt_and_spsa_are_exclusive(self):
        run = run_with()
        run["args"]["spsa"] = SPSA
        self.assertFalse(s.runs_schema.is_valid(run))
        del run["args"]["sprt"]
        s.runs_schema.validate(run, limit=1)

    def test_sprt_carries_exactly_one_of_overshoot_and_lost_samples(self):
        run = run_with()
        del run["args"]["sprt"]["lost_samples"]
        self.assertFalse(s.runs_schema.is_valid(run))
        run["args"]["sprt"]["overshoot"] = {
            "last_update": 0,
            "skipped_updates": 0,
            "ref0": 0.0,
            "m0": 0.0,
            "sq0": 0.0,
            "ref1": 0.0,
            "m1": 0.0,
            "sq1": 0.0,
        }
        s.runs_schema.validate(run, limit=1)

    def test_sprt_bounds_are_the_ones_alpha_and_beta_imply(self):
        run = run_with()
        alpha = beta = 0.05
        # what stat_util.SPRT stores, from the alpha and beta this record pins
        run["args"]["sprt"]["lower_bound"] = math.log(beta / (1 - alpha))
        run["args"]["sprt"]["upper_bound"] = math.log((1 - beta) / alpha)
        s.runs_schema.validate(run, limit=1)
        run["args"]["sprt"]["lower_bound"] = -1.0
        self.assertFalse(s.runs_schema.is_valid(run))

    def test_bad_task_is_inactive_and_scoreless(self):
        run = run_with()
        run["tasks"][0]["bad"] = True
        s.runs_schema.validate(run, limit=1)
        run["tasks"][0]["active"] = True
        self.assertFalse(s.runs_schema.is_valid(run))

    def test_a_task_is_read_by_whether_it_runs(self):
        # "active" names the record a task is read by, so a key of the other
        # record is refused at that key, and a bad task at the games it counts.
        for schema, active in (
            (s.running_task_schema, True),
            (s.stopped_task_schema, False),
        ):
            named = s.open_record({"active": active})
            self.assertEqual(schema.relation_to(named), "subset", active)
        running = {**TASK, "active": True}
        stopped = {**TASK, "active": False}
        flips = {"iter": 0, "packed_flips": b"\x80"}
        played = {**ZERO_RESULTS, "wins": 2, "pentanomial": [0, 0, 0, 0, 1]}
        for task in (
            running,
            {**running, "spsa_params": flips},
            {**running, "stats": played},
            stopped,
            {**stopped, "stats": played},
            {**stopped, "bad": True, "stats": ZERO_RESULTS},
        ):
            self.assertIn(task, s.task_schema)
        for task, paths in (
            ({**running, "bad": True}, {("bad",)}),
            ({**stopped, "spsa_params": flips}, {("spsa_params",)}),
            (
                {**stopped, "bad": True, "stats": played},
                {("stats", "wins"), ("stats", "pentanomial", 4)},
            ),
            ({**running, "active": 1}, {("active",)}),
        ):
            with self.assertRaises(ValidationError) as caught:
                s.task_schema.validate(task)
            found = {error["path"] for error in caught.exception.errors}
            self.assertEqual(found, paths)

    def test_a_run_rule_reports_the_field_that_breaks_it(self):
        # Each rule reads one field and holds the run to the record it names,
        # so the report is of that record's fields.
        for fields, path in (
            ({"finished": True, "workers": 1}, ("workers",)),
            ({"finished": False, "is_green": True}, ("is_green",)),
            ({"approved": True, "approver": ""}, ("approver",)),
            ({"approved": False, "approver": "user00"}, ("approver",)),
            ({"is_green": True, "is_yellow": True}, ("is_yellow",)),
            ({"failed": True, "failures": 0}, ("failures",)),
        ):
            with self.assertRaises(ValidationError) as caught:
                s.runs_schema.validate(run_with(**fields))
            found = [error["path"] for error in caught.exception.errors]
            self.assertEqual(found, [path], fields)

    def test_a_run_holds_no_infinity_but_a_bad_tasks_residual(self):
        def at_path(run, path):
            for key in path[:-1]:
                run = run[key]
            return run, path[-1]

        paths = [
            ("tc_base",),
            ("nps",),
            ("args", "itp"),
            ("args", "sprt", "elo0"),
            ("args", "sprt", "llr"),
            ("tasks", 0, "worker_info", "nps"),
        ]
        for path in paths:
            for value in (math.inf, -math.inf, math.nan):
                run = run_with()
                parent, key = at_path(run, path)
                parent[key] = value
                self.assertFalse(s.runs_schema.is_valid(run), (path, value))
        param = SPSA["params"][0]
        self.assertIn(param, s.spsa_param)
        for key in ("start", "min", "max", "theta", "c", "a"):
            self.assertNotIn({**param, key: math.inf}, s.spsa_param, key)
        # A worker deviating past what the chi-squared survival function
        # resolves is stopped with an infinite residual.
        bad_task = {
            **TASK,
            "bad": True,
            "task_id": 0,
            "residual": math.inf,
            "residual_color": "red",
        }
        s.bad_task_schema.validate(bad_task)

    def test_spsa_flips_are_one_bit_per_parameter(self):
        run = run_with()
        del run["args"]["sprt"]
        run["args"]["spsa"] = SPSA
        run["tasks"][0]["active"] = True
        run["tasks"][0]["spsa_params"] = {"iter": 0, "packed_flips": b"\x80"}
        run["finished"] = False
        run["workers"] = 1
        run["cores"] = 4
        run["committed_games"] = 100
        s.runs_schema.validate(run, limit=1)
        # one parameter needs one byte, not two
        run["tasks"][0]["spsa_params"]["packed_flips"] = b"\x80\x00"
        self.assertFalse(s.runs_schema.is_valid(run))

    def test_unknown_key_is_rejected(self):
        self.assertFalse(s.runs_schema.is_valid(run_with(unknown_field=1)))


class TestWritersAgreeWithTheSchemas(unittest.TestCase):
    """A field says which type it stores, so the code that fills it must store
    that type. These pin the SPRT and SPSA constructors, and the chi-square
    residual a bad task stores."""

    def test_chi2_residuals(self):
        # A worker whose results sit exactly on the average has a residual
        # below zero, which the cap raises to zero: a bad task stores it as the
        # float the field states.
        tasks = [
            {"worker_info": {"unique_key": key}, "stats": {"pentanomial": penta}}
            for key, penta in (
                ("average", [0, 20, 20, 20, 0]),
                ("draws", [0, 20, 30, 10, 0]),
                ("wins", [0, 20, 10, 30, 0]),
            )
        ]
        residuals = util.get_chi2(tasks)["residual"]
        self.assertEqual(residuals["average"], 0.0)
        for residual in residuals.values():
            self.assertIn(residual, Validator(float))

    def test_sprt_constructor(self):
        sprt = stat_util.SPRT(
            alpha=0.05,
            beta=0.05,
            elo0=0.0,
            elo1=2.0,
            elo_model="normalized",
            batch_size=32,
        )
        s.sprt_schema.validate(sprt, limit=1)

    def test_sprt_constructor_keeps_a_bound_the_schema_refuses(self):
        # The run form reads the bounds with `float()`, which takes these, and
        # the constructor stores them as given: the schema is what refuses the
        # run.
        for text in ("inf", "-inf", "nan", "1e400"):
            sprt = stat_util.SPRT(
                alpha=0.05,
                beta=0.05,
                elo0=float(text),
                elo1=2.0,
                elo_model="normalized",
                batch_size=32,
            )
            self.assertFalse(s.sprt_schema.is_valid(sprt), text)

    def test_sprt_constructor_survives_an_update(self):
        sprt = stat_util.SPRT(
            alpha=0.05,
            beta=0.05,
            elo0=0.0,
            elo1=2.0,
            elo_model="normalized",
            batch_size=1,
        )
        results = {
            "wins": 30,
            "losses": 30,
            "draws": 40,
            "pentanomial": [2, 8, 30, 8, 2],
        }
        stat_util.update_SPRT(results, sprt)
        s.sprt_schema.validate(sprt, limit=1)

    def test_spsa_form_parsing(self):
        spsa = spsa_workflow.build_spsa_state(
            {
                "spsa_A": "0.1",
                "spsa_alpha": "0.602",
                "spsa_gamma": "0.101",
                "spsa_raw_params": "Hash,16,8,32,2,0.002",
            },
            num_games=1000,
        )
        s.spsa_schema.validate(spsa, limit=1)


class TestInternalStructures(unittest.TestCase):
    def test_cache(self):
        cache = {
            RUN_ID: {
                "run": RUN,
                "is_changed": False,
                "last_sync_time": 1.0,
                "last_access_time": 1.0,
                "priority": 0,
            }
        }
        s.cache_schema.validate(cache, limit=1)
        self.assertFalse(s.cache_schema.is_valid({"not-a-run-id": cache[RUN_ID]}))

    def test_books_are_parsed_and_checked_in_one_pass(self):
        # books.json arrives as bytes from a third party, so it is validated on
        # the way in rather than after it is stored.
        book = {
            "total": 10,
            "white": 4,
            "black": 6,
            "min_depth": None,
            "max_depth": 8,
            "sri": "sha384-" + "A" * 64,
        }
        raw = json.dumps({"UHO.epd": book}).encode()
        self.assertEqual(s.books_download_schema.load(raw), {"UHO.epd": book})
        with self.assertRaises(ValidationError):
            s.books_download_schema.load(
                json.dumps({"UHO.epd": {"total": 10}}).encode()
            )
        with self.assertRaises(ValidationError) as caught:
            s.books_download_schema.load(b"not json at all")
        self.assertEqual(caught.exception.code, "json_invalid")

    def test_a_downloaded_book_may_carry_fields_the_stored_one_does_not(self):
        # The books repository may describe a book with more than this server
        # reads. The download admits the extra field; the stored copy, which is
        # the download projected onto the declared fields, does not carry it.
        book = {
            "total": 10,
            "white": 4,
            "black": 6,
            "min_depth": None,
            "max_depth": 8,
            "sri": "sha384-" + "A" * 64,
        }
        downloaded = {"UHO.epd": {**book, "description": "Unbalanced openings"}}
        self.assertIn(downloaded, s.books_download_schema)
        self.assertNotIn(downloaded, s.books_schema)
        self.assertTrue(s.books_schema.is_subtype_of(s.books_download_schema))
        self.assertNotIn(
            {"UHO.epd": {**downloaded["UHO.epd"], "total": 11}},
            s.books_download_schema,
        )
        # The download opens the book records and not the mapping, so its keys
        # stay book names.
        self.assertNotIn({1: book}, s.books_download_schema)
        self.assertNotIn({"README.md": book}, s.books_download_schema)

    def test_legacy_usernames(self):
        self.assertEqual(s.legacy_usernames_schema.ensure(["a", "b"]), ["a", "b"])
        with self.assertRaises(ValidationError):
            s.legacy_usernames_schema.validate(["a", 1])
        with self.assertRaises(ValidationError):
            s.legacy_usernames_schema.validate({"a"})

    def test_wtt_map(self):
        s.wtt_map_schema.validate({"host-4cores-abcd1234": (RUN_ID, 0)})
        self.assertFalse(
            s.wtt_map_schema.is_valid({"host-4cores-abcd1234": [RUN_ID, 0]})
        )
        self.assertFalse(s.wtt_map_schema.is_valid({"not-a-worker": (RUN_ID, 0)}))

    def test_connections_counter(self):
        s.connections_counter_schema.validate({"1.2.3.4": 1})
        self.assertFalse(s.connections_counter_schema.is_valid({"1.2.3.4": 0}))
        self.assertFalse(s.connections_counter_schema.is_valid({"not-an-ip": 1}))

    def test_unfinished_runs(self):
        s.unfinished_runs_schema.validate({RUN_ID})
        s.unfinished_runs_schema.validate(set())
        self.assertFalse(s.unfinished_runs_schema.is_valid([RUN_ID]))

    def test_worker_runs_mixes_a_record_with_a_catch_all(self):
        s.worker_runs_schema.validate(
            {"host-4cores-abcd1234": {RUN_ID: True, "last_run": RUN_ID}}
        )
        self.assertFalse(
            s.worker_runs_schema.is_valid(
                {"host-4cores-abcd1234": {"nonsense": True, "last_run": RUN_ID}}
            )
        )

    def test_github_commit_payloads_state_what_a_reader_needs(self):
        head = {
            "sha": "a" * 40,
            "commit": {
                "message": "Title\nBench 1234567",
                "committer": {"date": "2026-02-24T12:00:00Z"},
            },
        }
        s.github_commits.validate([head])
        self.assertFalse(s.github_commits.is_valid([]))
        self.assertFalse(s.github_commits.is_valid({"message": "rate limit"}))
        s.github_commit_head.validate(head)
        s.github_commit_sha.validate(head)
        # Open records, so a payload that grows a key still validates.
        s.github_commit_head.validate({**head, "url": "https://example.invalid"})
        # A sha the caller cannot use is not a sha.
        self.assertFalse(s.github_commit_sha.is_valid({**head, "sha": ""}))
        self.assertFalse(s.github_commit_sha.is_valid({"commit": head["commit"]}))
        # The message reader is the tolerant one: no date needed.
        s.github_commit_message.validate({"commit": {"message": "m"}})
        self.assertFalse(s.github_commit_message.is_valid({"commit": {}}))
        self.assertFalse(
            s.github_commit_message.is_valid({"commit": {"message": None}})
        )
        self.assertFalse(s.github_commit_message.is_valid({}))
        # The date is the format strptime is given.
        self.assertFalse(
            s.github_commit_head.is_valid(
                {**head, "commit": {**head["commit"], "committer": {"date": "today"}}}
            )
        )

    def test_github_api_cache_is_a_version_and_a_list_of_pairs(self):
        entry = [["normalize_repo", "https://github.com/a/b"], "https://github.com/a/b"]
        s.github_api_cache_schema.validate({"version": 2, "lru_cache": [entry]})
        # A BSON round trip returns a tuple as a list, so both spellings pass.
        s.github_api_cache_schema.validate(
            {"version": 2, "lru_cache": [(("normalize_repo",), "x")]}
        )
        s.github_api_cache_schema.validate({"version": 2, "lru_cache": []})
        for bad in (
            {"version": 2},
            {"version": 2, "lru_cache": "not a list"},
            {"version": 2, "lru_cache": [["only-one-element"]]},
            {"version": 2, "lru_cache": [["not-a-key-sequence", "v"]]},
            {"version": -1, "lru_cache": []},
            "not a document",
        ):
            self.assertFalse(s.github_api_cache_schema.is_valid(bad), repr(bad))

    def test_books(self):
        book = {
            "total": 10,
            "white": 4,
            "black": 6,
            "min_depth": None,
            "max_depth": 8,
            "sri": "sha384-" + "A" * 64,
        }
        s.books_schema.validate({"UHO.epd": book})
        self.assertFalse(s.books_schema.is_valid({"UHO.epd": {**book, "total": 11}}))
        # The clause is keyed by book names, so no other key is admitted.
        self.assertFalse(s.books_schema.is_valid({"UHO.txt": book}))


class TestSchemaAlgebra(unittest.TestCase):
    """Ask the schemas about themselves.

    is_subtype_of, is_equivalent and is_empty are sound in the True direction
    only: a True is always correct, a False is either a genuine non-relation or
    one valgebra does not prove. So no assertion here reads a False as a proof.

    `relation_to` is what tells those two apart: "subset" is exactly what
    is_subtype_of answers True for, "not_subset" is a *refutation* -- some value
    of the subject lies outside the other schema -- and "undecided" is the
    conservative answer. A negative claim is asserted as "not_subset" where the
    procedure decides it, and through membership, which is exact in both
    directions, where it does not.
    """

    def module_validators(self):
        return {
            name: value
            for name, value in vars(s).items()
            if isinstance(value, Validator) and not name.startswith("_")
        }

    def test_no_schema_is_provably_uninhabited(self):
        """Catch the uninhabited schemas the decision procedure decides.

        Emptiness is `s <= nothing`, and `relation_to(nothing)` is where its
        third answer lives: "subset" proves the schema holds no value, and is
        what this rejects. A bare `is_empty()` folds the other two answers
        together, so it could not say which schemas are merely unproven -- what
        declines here is opaque by construction (a predicate) or bounded (the
        work budget), never a claim that a schema is empty.

        The sweep catches only what the procedure decides: a contradictory
        refinement is caught. An `intersection(record, bare_callable)`, which it
        would not decide, never builds --
        `test_a_bare_callable_is_refused_where_a_schema_goes` pins the refusal.
        """
        answers = {
            name: v.relation_to(nothing) for name, v in self.module_validators().items()
        }
        self.assertEqual([name for name, a in answers.items() if a == "subset"], [])
        self.assertEqual(
            set(answers.values()) - {"not_subset", "undecided"},
            set(),
            "an unexpected third answer about emptiness",
        )

    def test_the_leaves_are_provably_inhabited(self):
        # "not_subset" against the bottom is a statement about a *value*: some
        # member of the schema is outside `nothing`, so there is one. That is a
        # proof, where a False from is_empty() would only mean "not proven
        # empty". A leaf carrying a predicate is opaque by construction and is
        # covered by a witness in TestLeaves instead.
        leaves = [
            s.uint,
            s.suint,
            s.finite_float,
            s.ufloat,
            s.sfloat,
            s.game_count,
            s.run_id,
            s.run_id_pgns,
            s.run_name,
            s.valid_username,
            s.action_username,
            s.action_message,
            s.worker_message,
            s.short_worker_name,
            s.long_worker_name,
            s.worker_name_or_show,
            s.worker_arch,
            s.compiler,
            s.net_name,
            s.tc,
            s.str_int,
            s.sha,
            s.sri384,
            s.uuid,
            s.country_code,
            s.book,
            s.residual_color,
            s.github_repo,
            s.github_repo_input,
            s.tests_repo,
            s.tests_repo_input,
            s.github_commit_date,
            s.unix_timestamp_param,
            s.option_list,
            s.sprt_overshoot,
            s.spsa_param,
            s.spsa_param_sample,
        ]
        for leaf in leaves:
            self.assertEqual(leaf.relation_to(nothing), "not_subset", repr(leaf))

    def test_a_refinement_is_a_subtype_of_what_it_refines(self):
        for narrow, wide in [
            (s.suint, s.uint),
            (s.game_count, s.uint),
            (s.sfloat, s.ufloat),
            (s.ufloat, s.finite_float),
            (s.uint, int),
            (s.finite_float, float),
            (s.valid_username, s.username),
            (s.username, s.action_username),
            (s.short_worker_name, s.worker_name_or_show),
            (s.ipv4_address, s.ip_address),
        ]:
            self.assertTrue(narrow.is_subtype_of(wide), f"{narrow!r} </= {wide!r}")

    def test_sibling_leaves_are_refuted_against_each_other(self):
        # A "not_subset" is a statement about a value, so these are refutations
        # rather than unproven relations: each pair names a distinction a field
        # relies on to say which of the two it stores.
        for left, right in [
            (s.uint, s.ufloat),
            (s.ufloat, s.uint),
            (s.run_id, s.run_name),
            (s.short_worker_name, s.long_worker_name),
        ]:
            self.assertEqual(left.relation_to(right), "not_subset", f"{left!r}")

    def test_an_integer_field_refuses_a_bool(self):
        # `bool` subclasses `int`, so a bare `int` admits `True`; the integer
        # scalars are met with the complement of `bool`.
        self.assertIn(True, Validator(int))
        for schema, member in (
            (s.integer, -1),
            (s.uint, 0),
            (s.suint, 1),
            (s.game_count, 2),
        ):
            self.assertIn(member, schema)
            self.assertNotIn(True, schema)
            self.assertNotIn(False, schema)
            self.assertTrue(intersection(schema, bool).is_empty(), f"{schema!r}")

    def test_a_finite_float_is_an_interval_a_relation_reads(self):
        # Finite is written as bounds rather than a predicate, so a relation
        # decides it both ways: a bounded field is proved finite, and a bare
        # float is refuted on a value outside the bounds.
        self.assertEqual(s.sfloat.relation_to(s.finite_float), "subset")
        self.assertEqual(Validator(float).relation_to(s.finite_float), "not_subset")
        self.assertEqual(s.finite_float.relation_to(s.ufloat), "not_subset")

    def test_an_int_field_and_a_float_field_share_no_value(self):
        # The two are disjoint sets, which is what lets a field state which one
        # it stores.
        self.assertTrue(intersection(s.uint, s.ufloat).is_empty())

    def test_every_action_names_a_kind_the_log_holds(self):
        # Every branch pins its own "action", so the union admits the names of
        # ACTION_NAMES and no other, with no check of the name beside it.
        named = s.open_record({"action": Literal[s.ACTION_NAMES]})
        self.assertEqual(s.action_schema.relation_to(named), "subset")

    def test_the_action_branches_are_pairwise_disjoint(self):
        # Each branch pins its own "action", so no document is in two of them.
        # A `True` from is_empty() is a proof, so this holds for every value,
        # not only for the documents the suite writes.
        branches = [Validator(branch) for branch in s.action_branches]
        for left, right in combinations(branches, 2):
            self.assertTrue(intersection(left, right).is_empty(), f"{left!r}")

    def test_every_action_branch_pins_its_own_name(self):
        # valgebra reads a union of records by the tag they share, and a branch
        # under a rule at its record's tag.
        for name, branch in zip(ACTION_NAMES, s.action_branches, strict=True):
            named = s.open_record({"action": name})
            self.assertEqual(Validator(branch).relation_to(named), "subset", name)

    def test_a_refused_action_is_reported_against_the_branch_it_names(self):
        base = {"_id": OID, "time": 1.0, "username": "user00"}
        stop = {**base, "action": "stop_run", **ACTION_WITNESSES["stop_run"]}
        log = {**base, "action": "worker_log", **ACTION_WITNESSES["worker_log"]}
        for refused, paths in (
            ({**stop, "message": 1}, [("message",)]),
            ({**stop, "worker": LONG_WORKER}, [("task_id",)]),
            ({**log, "message": 1}, [("message",)]),
            ({**log, "run_id": RUN_ID}, [("run",)]),
        ):
            with self.assertRaises(ValidationError) as caught:
                s.action_schema.validate(refused)
            found = [error["path"] for error in caught.exception.errors]
            self.assertEqual(found, paths, repr(refused))

    def test_an_action_rule_binds_the_action_it_names(self):
        # Each rule stands in one action's branch: the keys of a stop or a log
        # are held to its own rule, and no other action's to either.
        base = {"_id": OID, "time": 1.0, "username": "user00"}
        stop = {**base, "action": "stop_run", **ACTION_WITNESSES["stop_run"]}
        log = {**base, "action": "worker_log", **ACTION_WITNESSES["worker_log"]}
        message = {**base, "action": "log_message", "message": "m"}
        for admitted in (
            stop,
            {**stop, "worker": LONG_WORKER, "task_id": 0},
            log,
            {**log, **RUN_REF},
            {**log, **RUN_REF, "task_id": 0},
            {**message, "worker": LONG_WORKER},
        ):
            s.action_schema.validate(admitted)
        for refused in (
            {**stop, "worker": LONG_WORKER},
            {**stop, "task_id": 0},
            {**log, "run_id": RUN_ID},
            {**log, "run": "patch-abcdef0"},
            {**log, "task_id": 0},
        ):
            self.assertFalse(s.action_schema.is_valid(refused), repr(refused))

    def test_the_discriminant_selects_the_shape(self):
        # The branches are disjoint (see above): each pins its own "action",
        # and a document carries one. What this checks is that the name decides
        # which fields are required, so a document wearing the wrong name is
        # rejected on the fields the new name demands.
        #
        # Note this is not "no other name is accepted": two actions can require
        # the same fields, and then relabelling produces a document that really
        # is a valid instance of the other branch. That is the discriminant
        # working, not an overlap.
        system_event = {
            "_id": OID,
            "time": 1.0,
            "action": "system_event",
            "username": "fishtest.system",
            "message": "started",
        }
        s.action_schema.validate(system_event)
        for name in ("new_run", "upload_nn", "delete_run", "failed_task"):
            self.assertFalse(
                s.action_schema.is_valid({**system_event, "action": name}), name
            )

    def test_every_branch_of_the_union_is_reachable(self):
        # A branch no document can reach is dead weight in the union. Shown
        # with a witness per action: membership is exact, where a False from
        # is_empty() would only mean "not proven unreachable".
        for name, extra in ACTION_WITNESSES.items():
            document = {"_id": OID, "time": 1.0, "username": "user00", **extra}
            document["action"] = name
            s.action_schema.validate(document, limit=1)
        self.assertEqual(sorted(ACTION_WITNESSES), sorted(ACTION_NAMES))

    def test_the_recipes_denote_what_they_claim(self):
        self.assertEqual(s.has("a"), Validator({"a": anything, anything: anything}))
        # Declaring the names together is the meet of declaring each alone, so
        # the one-node spelling is the same set.
        self.assertTrue(
            s.has("a", "b").is_equivalent(intersection(s.has("a"), s.has("b")))
        )
        self.assertTrue(
            s.one_of("a", "b").is_equivalent(
                intersection(s.at_least_one_of("a", "b"), s.at_most_one_of("a", "b"))
            )
        )

    def test_the_stored_worker_info_extends_the_received_one(self):
        # Closed-record width is inside what valgebra decides, so this relation
        # is proven rather than sampled: everything a worker sends is admitted
        # by the stored shape once its own extra keys are allowed for, and the
        # closed received shape does not admit them.
        self.assertTrue(
            s.worker_info_schema_runs.is_subtype_of(s.open_record(s.worker_info_fields))
        )
        # The other half is a membership question, which is exact, rather than
        # a subtyping one, whose False would only mean "not proven".
        self.assertTrue(s.worker_info_schema_runs.is_valid(WORKER_INFO_RUNS))
        self.assertFalse(s.worker_info_schema_api.is_valid(WORKER_INFO_RUNS))

    def test_a_raw_input_schema_admits_the_persisted_form(self):
        # One regular language inside another is decided, so the containment is
        # proven rather than sampled: a canonical repo is an accepted input, and
        # an input with the trailing slash is one the persisted form refuses.
        self.assertEqual(s.github_repo.relation_to(s.github_repo_input), "subset")
        self.assertEqual(s.tests_repo.relation_to(s.tests_repo_input), "subset")
        self.assertEqual(s.github_repo_input.relation_to(s.github_repo), "not_subset")
        repos = [
            "https://github.com/official-stockfish/Stockfish",
            "https://www.github.com/a/b",
            "https://github.com/a.b-c_d/e.f-g_h",
        ]
        for repo in repos:
            self.assertTrue(s.github_repo.is_valid(repo))
            self.assertTrue(s.github_repo_input.is_valid(repo))
            self.assertTrue(s.github_repo_input.is_valid(repo + "/"))
            self.assertFalse(s.github_repo.is_valid(repo + "/"))

    def test_the_head_commit_is_below_the_message_reader(self):
        # The head schema is the meet of the message reader and a date, so every
        # payload the head accepts the tolerant loop accepts too. Stating it as
        # a meet is what makes that a proof rather than two shapes to keep in
        # step by hand.
        self.assertEqual(
            s.github_commit_head.relation_to(s.github_commit_message), "subset"
        )

    def test_a_bare_callable_is_refused_where_a_schema_goes(self):
        # A callable is a predicate as `Annotated` metadata only. A rule met
        # with its record instead of refining it would be the set holding the
        # one function object, which admits nothing and which no relation
        # proves empty; valgebra refuses it at build, so the module cannot
        # import with one.
        with self.assertRaises(NotImplementedError):
            intersection(s.book_fields, s.total_is_white_plus_black)

    def test_a_schema_prints_back_as_its_annotation(self):
        self.assertEqual(
            repr(s.ufloat), f"Annotated[float, Ge(0.0), Le({sys.float_info.max!r})]"
        )
        self.assertEqual(repr(s.run_id), "Annotated[str, Regex('[a-f0-9]{24}')]")


class TestErrorModel(unittest.TestCase):
    def test_error_carries_a_code_and_a_path(self):
        with self.assertRaises(ValidationError) as caught:
            s.runs_schema.validate(run_with(version="24"), limit=1)
        error = caught.exception.errors[0]
        self.assertEqual(error["path"], ("version",))
        self.assertEqual(error["code"], "int_type")

    def test_a_limited_report_is_the_full_reports_first_failures(self):
        run = run_with(nps=0, cores="x", itp=1, unknown_field=1, failures=-1)
        reports = []
        for limit in (None, s.REPORT_LIMIT):
            with self.assertRaises(ValidationError) as caught:
                s.runs_schema.validate(run, limit=limit)
            reports.append(caught.exception.errors)
        full, limited = reports
        self.assertGreater(len(full), s.REPORT_LIMIT)
        self.assertEqual(limited, full[: s.REPORT_LIMIT])

    def test_failures_aggregate_by_default(self):
        request = {"password": 1, "worker_info": 2}
        with self.assertRaises(ValidationError) as caught:
            s.api_access_schema.validate(request)
        self.assertEqual(
            sorted(error["path"] for error in caught.exception.errors),
            [("password",), ("worker_info",)],
        )

    def test_a_raising_cross_field_check_keeps_its_message(self):
        # The record admits a running run on any core count, so the count is
        # the rule's to refuse, and its message names both numbers.
        running = run_with(finished=False, workers=1, cores=7, committed_games=100)
        running["tasks"][0]["active"] = True
        with self.assertRaises(ValidationError) as caught:
            s.runs_schema.validate(running)
        self.assertIn(
            "Cores from tasks: 4. Cores from run: 7",
            str(caught.exception),
        )

    def test_a_raising_rule_keeps_its_whole_message(self):
        # The rule's account names both totals; the refusal carries it whole,
        # past the first eighty characters.
        with self.assertRaises(ValidationError) as caught:
            s.runs_schema.validate(run_with(total_games=999))
        self.assertEqual(
            [error["expected"] for error in caught.exception.errors],
            [
                "a passing total_games_must_match (raised Exception: Total games"
                " mismatch. Total games from tasks: 100. Total games from run:"
                " 999)"
            ],
        )

    def test_a_refusal_names_the_rule_that_failed(self):
        with self.assertRaises(ValidationError) as caught:
            s.legacy_username.validate("not-a-legacy-name")
        self.assertEqual(
            caught.exception.errors[0]["expected"], "a passing is_legacy_username"
        )
        with self.assertRaises(ValidationError) as caught:
            s.connections_counter_schema.validate({"1.2.3.4": 1, "not-an-ip": 1})
        self.assertEqual(
            caught.exception.errors[0]["expected"],
            "a passing undeclared_keys_belong (raised ValueError: The undeclared"
            " key 'not-an-ip' is outside the key set)",
        )

    def test_a_refused_union_names_its_rule_branch(self):
        # A name neither branch admits is refused by the union, which names
        # each branch as the branch names itself alone.
        with self.assertRaises(ValidationError) as caught:
            s.username.validate("!!")
        error = caught.exception.errors[0]
        self.assertEqual(error["code"], "union_error")
        self.assertIn("str and a passing is_legacy_username", error["expected"])

    def test_a_refused_action_reports_the_record_it_names(self):
        # The tag names the record a document is read by, so the report is of
        # that action's fields, and of no other branch's.
        base = {"_id": OID, "time": 1.0, "username": "user00"}
        stop = {**base, "action": "stop_run", **ACTION_WITNESSES["stop_run"]}
        for document, code, path in (
            ({**stop, "task_id": 0}, "missing_key", ("worker",)),
            ({**stop, "message": 5}, "string_type", ("message",)),
            ({**stop, "nn": "x"}, "extra_forbidden", ("nn",)),
        ):
            with self.assertRaises(ValidationError) as caught:
                s.action_schema.validate(document)
            self.assertEqual(
                [(e["code"], e["path"]) for e in caught.exception.errors],
                [(code, path)],
            )

    def test_an_action_no_branch_holds_is_refused_at_its_name(self):
        # The name tells which record was meant, so without one the report is of
        # the name alone: every name the union holds, and no branch's fields.
        document = {"_id": OID, "time": 1.0, "username": "user00", "nn": "x"}
        names = ", ".join(f"the literal {name!r}" for name in s.ACTION_NAMES)
        for refused, code, expected in (
            ({**document, "action": "unknown"}, "union_error", f"one of: {names}"),
            (document, "missing_key", "required key 'action'"),
        ):
            with self.assertRaises(ValidationError) as caught:
                s.action_schema.validate(refused)
            self.assertEqual(
                [
                    (e["path"], e["code"], e["expected"])
                    for e in caught.exception.errors
                ],
                [(("action",), code, expected)],
            )

    def test_a_key_rule_reads_only_a_mapping_its_shape_admits(self):
        # A meet asks its predicate only of a value its other members admit, so
        # a counter refused for a value reports the value, and nothing from the
        # key rule beside it.
        with self.assertRaises(ValidationError) as caught:
            s.connections_counter_schema.validate({"1.2.3.4": 0, "not-an-ip": 1})
        self.assertEqual(
            [(e["code"], e["path"]) for e in caught.exception.errors],
            [("greater_than", ("1.2.3.4",))],
        )

    def test_a_cross_field_rule_reads_only_a_member_of_its_record(self):
        # The rule runs on the record's members, so a document missing a field
        # the rule reads reports the field, and nothing from the rule.
        for schema in (
            s.pgns_schema,
            s.nn_schema,
            s.results_schema,
            s.spsa_results_schema,
            s.runs_schema,
            s.book_schema,
        ):
            with self.assertRaises(ValidationError) as caught:
                schema.validate({})
            self.assertEqual(
                {e["code"] for e in caught.exception.errors},
                {"missing_key"},
                repr(schema),
            )
        stats = {k: v for k, v in ZERO_RESULTS.items() if k != "pentanomial"}
        request = {
            "password": "secret",
            "worker_info": WORKER_INFO_API,
            "run_id": RUN_ID,
            "task_id": 0,
            "stats": stats,
        }
        with self.assertRaises(ValidationError) as caught:
            s.api_schema.validate(request)
        self.assertEqual(
            [(e["code"], e["path"]) for e in caught.exception.errors],
            [("missing_key", ("stats", "pentanomial"))],
        )
        run = run_with()
        del run["tasks"]
        with self.assertRaises(ValidationError) as caught:
            s.runs_schema.validate(run)
        # The record and a rule beside it both require the tasks: one failure.
        self.assertEqual(
            [(e["code"], e["path"]) for e in caught.exception.errors],
            [("missing_key", ("tasks",))],
        )


if __name__ == "__main__":
    unittest.main()
