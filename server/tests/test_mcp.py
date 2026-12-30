"""The MCP tools: their contracts, and the server driven through an MCP client."""

import asyncio
import copy
import gc
import itertools
import json
import math
import pathlib
import random
import sys
import threading
import tracemalloc
import unicodedata
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Literal
from unittest import mock

import test_support
from bson.objectid import ObjectId
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS
from pymongo import DESCENDING, TEXT
from test_schemas import RUN
from valgebra import ValidationError, Validator, union
from valgebra_jsonschema import (
    Compiler,
    compile_schema,
    compile_with_fallbacks,
    ignored_keywords,
    interval,
)
from valgebra_planning.codemode import feedback, stubs
from valgebra_planning.contracts import read_contract, read_task
from valgebra_planning.critic import ProgramError, critique
from valgebra_planning.library import Library
from valgebra_planning.meaning import findings
from valgebra_planning.planner import plan
from valgebra_planning.program import place, render
from valgebra_planning.run import blame
from valgebra_planning.servers import read_server, run_on_server
from valgebra_planning.vacuity import vacuities

from fishtest import schemas
from fishtest.constants import LTC_LOWER_BOUND
from fishtest.mcp import contracts as mcp_contracts
from fishtest.mcp import tools as mcp_tools
from fishtest.mcp.server import build_server
from fishtest.run_cache import Prio
from fishtest.rundb import ARCH_SEARCH_TIMEOUT
from fishtest.schemas import (
    ACTION_QUERY_CLAUSE_MAX,
    ACTION_QUERY_FIELDS,
    ACTION_QUERY_LIST_MAX,
    action_query_schema,
)
from fishtest.stats.LLRcalc import regularize
from fishtest.stats.stat_util import SPRT_elo, bayeselo_to_elo, draw_elo_calc
from fishtest.stats.stat_util import get_elo as get_elo_estimate
from fishtest.util import get_chi2, residual_to_color
from fishtest.views import _format_tests_view_string_arg

CONTRACTS = mcp_contracts.CONTRACTS

# The set the server holds a search_actions filter to: the argument's slot,
# compiled inside the input schema that publishes it.
FILTER = CONTRACTS["search_actions"].argument("filter").values

# Every listing the server has published, each named by its digest.
LISTINGS = pathlib.Path(__file__).parent / "mcp_listings"


def _worker_info(username, arch, country_code):
    # A worker as a task stores it, its key's first group made of its name.
    return {
        "uname": "Linux 6.6.159+ (colab)",
        "architecture": ["64bit", "ELF"],
        "concurrency": 8,
        "max_memory": 6488,
        "min_threads": 1,
        "username": username,
        "version": 332,
        "python_version": [3, 13, 5],
        "gcc_version": [20, 1, 8],
        "compiler": "clang++",
        "unique_key": f"{username[-1].lower()}1b2-5a28-4b7d-b27b-d78d97ecf11a",
        "modified": False,
        "worker_arch": arch,
        "ARCH": "64bit AVX2 SSE41 SSSE3 SSE2 POPCNT",
        "nps": 575677.1,
        "near_github_api_limit": False,
        "remote_addr": "192.0.2.7",
        "country_code": country_code,
    }


# An SPSA tune as `new_run` stores one: its parameters with their value
# reached (theta), start, bounds and end rates.
SPSA_TUNE = {
    "A": 10,
    "alpha": 0.602,
    "gamma": 0.101,
    "raw_params": "Needle,40,0,80,4,0.002\nHay,-3,-10,10,1,0.002",
    "iter": 10,
    "num_iter": 100,
    "params": [
        {
            "name": name,
            "start": start,
            "min": low,
            "max": high,
            "c_end": c_end,
            "r_end": 0.002,
            "c": c_end * 100**0.101,
            "a_end": 0.002 * c_end**2,
            "a": 0.002 * c_end**2 * 110**0.602,
            "theta": theta,
        }
        for name, start, low, high, c_end, theta in (
            ("Needle", 40.0, 0.0, 80.0, 4.0, 41.5),
            ("Hay", -3.0, -10.0, 10.0, 1.0, -2.25),
        )
    ],
}


class TestMcpContracts(unittest.TestCase):
    def test_each_listed_tool_has_a_contract_and_a_function(self):
        names = [tool["name"] for tool in mcp_contracts.TOOLS]
        self.assertEqual(names, list(CONTRACTS))
        self.assertEqual(set(names), set(mcp_tools.TOOL_FUNCTIONS))

    def test_the_filter_contract_is_the_api_filter_language(self):
        # A proof both ways: the contract admits every filter /api/actions
        # serves, and only those, so search_actions hands the database what the
        # contract admitted and nothing /api/actions would refuse. The contract
        # is plain, so it admits a call where each argument lies in its slot.
        self.assertTrue(CONTRACTS["search_actions"].plain)
        self.assertEqual(action_query_schema.relation_to(FILTER), "subset")
        self.assertEqual(FILTER.relation_to(action_query_schema), "subset")

    def test_the_filter_contract_and_the_api_agree_on_generated_filters(self):
        # Beside the proof, membership on filters drawn with a fixed seed, near
        # and past each bound and with keys neither side admits.
        rng = random.Random(20261114)
        operators = ["$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin"]
        operators += ["$regex", "$where", "$exists"]
        keys = [*ACTION_QUERY_FIELDS, "$and", "$or", "$nor", "$where", "other"]
        constants = ["x", "", 0, 1, 1.5, True, None, [1], {"a": 1}, 2**70]
        constants += [math.inf, math.nan]
        sizes = [0, 1, 2, ACTION_QUERY_LIST_MAX, ACTION_QUERY_LIST_MAX + 1]
        clauses = [0, 1, 2, ACTION_QUERY_CLAUSE_MAX, ACTION_QUERY_CLAUSE_MAX + 1]

        def term():
            if rng.random() < 0.5:
                return rng.choice(constants)
            return {
                rng.choice(operators): (
                    [rng.choice(constants) for _ in range(rng.choice(sizes))]
                    if rng.random() < 0.3
                    else rng.choice(constants)
                )
                for _ in range(rng.randint(0, 3))
            }

        def query(depth=0):
            filter_ = {}
            for key in rng.choices(keys, k=rng.randint(0, 3)):
                if key in ("$and", "$or", "$nor"):
                    count = rng.choice(clauses) if depth < 2 else 0
                    filter_[key] = [query(depth + 1) for _ in range(count)]
                else:
                    filter_[key] = term()
            return filter_

        accepted = 0
        for _ in range(2000):
            filter_ = query()
            served = filter_ in action_query_schema
            self.assertEqual(filter_ in FILTER, served, repr(filter_)[:200])
            accepted += served
        # The draw reaches both answers.
        self.assertGreater(accepted, 200)
        self.assertLess(accepted, 1800)

    def test_the_filter_contract_and_the_api_agree_on_filters(self):
        filters = [
            {},
            {"username": "user00"},
            {"action": {"$in": ["new_run", "stop_run"]}, "time": {"$gt": 1.5}},
            {"$or": [{"action": "new_run"}, {"run_id": {"$ne": None}}]},
            {"$and": [{"$nor": [{"task_id": 3}]}]},
            {"$where": "sleep(1000)"},
            {"message": {"$regex": "a+"}},
            {"$and": []},
            {"action": {"$in": list(range(1001))}},
            {"user": {"$eq": [1]}},
            {"nn": {"$gte": {"x": 1}}},
            {"time": True},
        ]
        for query in filters:
            self.assertEqual(query in FILTER, query in action_query_schema, repr(query))

    def test_a_run_summary_is_what_get_run_publishes(self):
        summary = mcp_tools.run_summary(RUN)
        returns = CONTRACTS["get_run"].returns
        self.assertIn(summary, returns)
        # The record is closed, so a field nobody published is refused.
        self.assertNotIn({**summary, "tasks": []}, returns)
        self.assertNotIn(
            {**summary, "results": {**summary["results"], "spsa": 1}}, returns
        )

    def test_every_stored_action_is_published_inside_the_event_record(self):
        # The record is closed over the fields a stored action declares, so a
        # field nobody published cannot leave through search_actions. A proof
        # per field holds that every value the stored schema admits there is
        # published inside the field, so no event the server writes is
        # refused: each branch's field is one of these values or narrower.
        record = mcp_contracts.ACTION
        self.assertIs(record["additionalProperties"], False)
        self.assertEqual(set(record["properties"]), set(mcp_contracts.ACTION_FIELDS))
        stored = {
            "action": Validator(Literal[schemas.ACTION_NAMES]),
            "username": schemas.action_username,
            "worker": union(schemas.long_worker_name, schemas.short_worker_name),
            "run_id": schemas.run_id,
            "run": schemas.run_name,
            "task_id": schemas.task_id,
            "time": schemas.timestamp,
            "message": schemas.action_message,
            "nn": schemas.net_name,
            "user": Validator(str),
        }
        self.assertEqual({"_id", *stored}, set(mcp_contracts.ACTION_FIELDS))

        # Text a user wrote: a string whose one bound is TEXT_MAX, the length
        # `plain` cuts every string to, so every string is published inside it.
        # Each field is decided: its stored values are proved inside the
        # published field, or refuted there and published as text `plain` cuts.
        def bounds(schema):
            return {key: value for key, value in schema.items() if key != "description"}

        text = bounds(mcp_contracts.user_text(""))
        cut = set()
        for field, values in stored.items():
            published = record["properties"][field]
            answer = values.relation_to(compile_schema(published))
            if answer == "subset":
                continue
            self.assertEqual(answer, "not_subset", field)
            self.assertEqual(bounds(published), text, f"{field} is no user text")
            self.assertEqual(values.relation_to(Validator(str)), "subset", field)
            cut.add(field)
        # A net name is 20 characters and is published as stored; a user or
        # worker name may run past TEXT_MAX.
        self.assertEqual(cut, {"username", "worker", "user"})

    def test_every_stored_net_is_published_inside_the_net_record(self):
        # A net's name and the runs that tested it are published as stored,
        # each proved inside its field; the uploader's name is user text.
        record = mcp_contracts.NETWORK
        net_test = mcp_contracts.NET_TEST["properties"]
        for stored, published in (
            (schemas.net_name, record["properties"]["name"]),
            (schemas.run_id, net_test["run_id"]),
        ):
            self.assertEqual(stored.relation_to(compile_schema(published)), "subset")

    def test_a_net_holds_its_tests_as_the_stored_rule_states(self):
        # The stored rule: a net a master commit uses, or one a test ran, holds
        # its first and its last test. The published record states it with
        # if/then and dependentRequired, so a net is published within its
        # contract exactly where the stored schema admits it.
        returns = CONTRACTS["list_networks"].returns
        when = datetime(2026, 11, 20, 20, 48, 11, tzinfo=UTC)
        tested = {"date": when, "id": "a" * 24}
        for keys in range(8):
            net = {
                "_id": ObjectId(),
                "downloads": 3,
                "name": "nn-0123456789ab.nnue",
                "user": "TestMcpNetUser",
            }
            if keys & 1:
                net["is_master"] = True
            if keys & 2:
                net["first_test"] = tested
            if keys & 4:
                net["last_test"] = tested
            row = mcp_tools.network_row(net)
            result = {"page": 1, "total": 1, "networks": [row]}
            self.assertEqual(
                returns.is_valid(result), schemas.nn_schema.is_valid(net), keys
            )

    def test_a_deviation_past_what_the_test_resolves_is_red_without_a_residual(self):
        # The survival function underflows for a worker far enough out, and
        # its residual reads infinite: JSON writes none, and the page colors
        # it red.
        run = copy.deepcopy(RUN)
        info = _worker_info("TestMcpWorkerA", "x86-64-avx2", "IT")
        run["tasks"] = [{"stats": RUN["results"], "worker_info": info}]
        run["bad_tasks"] = []
        chi2 = {
            "chi2": 50.0,
            "dof": 2,
            "p": 0.0,
            "residual": {info["unique_key"]: math.inf},
            "z_95": 2.2,
            "z_99": 2.8,
        }
        with mock.patch.object(mcp_tools, "get_chi2", return_value=chi2):
            found = mcp_tools.run_consistency(run)
        (worker,) = found["rows"]
        self.assertEqual(worker["residual_color"], "red")
        self.assertNotIn("residual", worker)

    def test_the_statistics_of_a_run_are_the_stats_pages(self):
        # game_statistics is what the stats page renders: each estimate is
        # read from it, logistic Elo from the regularized counts.
        from fishtest.http.template_helpers import game_statistics

        run = copy.deepcopy(RUN)
        run["results"] |= {"wins": 12, "losses": 10, "draws": 18}
        run["results"]["pentanomial"] = [1, 4, 8, 5, 2]
        tri, pent = game_statistics(run["results"])
        stats = mcp_tools.run_stats(run)
        self.assertIn(stats, CONTRACTS["get_run_stats"].returns)
        elo3, margin3, los3 = get_elo_estimate(tri["results3_"])
        self.assertEqual(
            stats["trinomial"],
            {
                "elo": elo3,
                "ci": [elo3 - margin3, elo3 + margin3],
                "LOS": los3,
                "normalized_elo": tri["nelo3"],
                "normalized_ci": [tri["nelo3_l"], tri["nelo3_u"]],
            },
        )
        self.assertEqual(stats["games"], 40)
        self.assertEqual(stats["pentanomial"]["pairs"], 20)
        self.assertEqual(stats["pentanomial"]["rms_bias"], pent["rms_bias"])
        self.assertEqual(stats["pentanomial"]["draw_ratio"], pent["draw_ratio"])
        # No pentanomial, no pentanomial statistics.
        del run["results"]["pentanomial"]
        self.assertNotIn("pentanomial", mcp_tools.run_stats(run))

    def test_a_run_with_no_statistics_is_a_refusal(self):
        tune = copy.deepcopy(RUN)
        del tune["args"]["sprt"]
        tune["args"]["spsa"] = {"iter": 0, "num_iter": 10, "params": []}
        unplayed = copy.deepcopy(RUN)
        unplayed["results"] = {"wins": 0, "losses": 0, "draws": 0}
        for run, why in ((tune, "is an SPSA tune"), (unplayed, "has played no game")):
            rundb = mock.Mock(get_run=mock.Mock(return_value=run))
            with self.assertRaisesRegex(mcp_tools.ToolRefusal, why):
                mcp_tools.get_run_stats(rundb, {"run_id": str(run["_id"])})

    def test_the_contributors_are_ordered_as_their_page_orders_them(self):
        from fishtest.http.template_helpers import build_contributors_summary
        from fishtest.views import _CONTRIBUTORS_SORT_MAP

        self.assertLessEqual(
            set(mcp_contracts.CONTRIBUTOR_ORDERS), set(_CONTRIBUTORS_SORT_MAP)
        )
        never = datetime.min.replace(tzinfo=UTC)
        when = datetime(2026, 11, 20, tzinfo=UTC)
        users = [
            {
                "username": "bob",
                "cpu_hours": 10.7,
                "games": 5,
                "games_per_hour": 0.0,
                "tests": 2,
                "tests_repo": "",
                "last_updated": never,
            },
            {
                "username": "Alice",
                "cpu_hours": 10.2,
                "games": 9,
                "games_per_hour": 3.5,
                "tests": 0,
                "tests_repo": "https://github.com/alice/Stockfish",
                "last_updated": when,
            },
            {
                "username": "carol",
                "cpu_hours": 20.0,
                "games": 1,
                "games_per_hour": 0.0,
                "tests": 7,
                "tests_repo": "",
                "last_updated": when,
            },
        ]
        month = users[:1]
        cache = mock.Mock(find=mock.Mock(side_effect=lambda *_: copy.deepcopy(users)))
        top = mock.Mock(find=mock.Mock(side_effect=lambda *_: copy.deepcopy(month)))
        rundb = mock.Mock(userdb=mock.Mock(user_cache=cache, top_month=top))

        def listed(arguments):
            found = mcp_tools.list_contributors(rundb, arguments)
            self.assertIn(found, CONTRACTS["list_contributors"].returns)
            return [(row["rank"], row["username"]) for row in found["contributors"]]

        # CPU hours as whole hours, as the page shows them: a tie of 10 is
        # broken by username, whatever its case.
        self.assertEqual(listed({}), [(1, "carol"), (2, "Alice"), (3, "bob")])
        self.assertEqual(
            listed({"order": "username"}), [(1, "Alice"), (2, "bob"), (3, "carol")]
        )
        self.assertEqual(
            listed({"order": "games"}), [(1, "Alice"), (2, "bob"), (3, "carol")]
        )
        self.assertEqual(listed({"username": "bob"}), [(3, "bob")])
        self.assertEqual(listed({"monthly": True}), [(1, "bob")])
        found = mcp_tools.list_contributors(rundb, {"username": "Alice"})
        self.assertEqual(found["summary"], build_contributors_summary(users))
        self.assertEqual(
            found["contributors"],
            [
                {
                    "rank": 2,
                    "username": "Alice",
                    "cpu_hours": 10,
                    "games": 9,
                    "games_per_hour": 3,
                    "tests": 0,
                    "last_updated": str(when),
                    "tests_repo": "https://github.com/alice/Stockfish",
                }
            ],
        )
        # A user whose workers never played holds no time, and no repository
        # where none is set.
        (bob,) = mcp_tools.list_contributors(rundb, {"username": "bob"})["contributors"]
        self.assertNotIn("last_updated", bob)
        self.assertNotIn("tests_repo", bob)

    def test_a_parameter_names_its_move_and_whether_it_sits_at_a_bound(self):
        # Within c_end of a bound, the last perturbations are clipped there,
        # as clip_spsa_param_value clips theta + c.
        run = copy.deepcopy(RUN)
        del run["args"]["sprt"]
        run["args"]["spsa"] = copy.deepcopy(SPSA_TUNE)
        needle, hay = run["args"]["spsa"]["params"]
        needle["theta"] = 77.0
        hay |= {"theta": -3.0, "c_end": 0.0}
        tune = mcp_tools.spsa_tune(run)
        self.assertIn(tune, CONTRACTS["get_spsa"].returns)
        first, second = tune["params"]
        self.assertEqual((first["moved"], first["at_bound"]), (37.0 / 4.0, True))
        self.assertTrue(first["max"] - first["value"] <= first["c_end"])
        # No perturbation is left at the end: no move is measured in it.
        self.assertNotIn("moved", second)
        self.assertFalse(second["at_bound"])
        # A tune of an older shape stores no bounds and no c_end.
        for key in ("min", "max", "c_end"):
            del needle[key]
        (bare, _) = mcp_tools.spsa_tune(run)["params"]
        self.assertNotIn("moved", bare)
        self.assertNotIn("at_bound", bare)

    def test_a_summary_names_the_workers_a_run_admits(self):
        # The arch filter and the compiler decide which workers play a run, so
        # a summary names both where the run sets them, and neither where it
        # stores them empty, which restricts nothing.
        run = copy.deepcopy(RUN)
        run["args"]["arch_filter"] = "avx512icl"
        run["args"]["compiler"] = "clang++"
        summary = mcp_tools.run_summary(run)
        self.assertEqual(summary["arch_filter"], "avx512icl")
        self.assertEqual(summary["arches"], ["x86-64-avx512icl"])
        self.assertEqual(summary["compiler"], "clang++")
        self.assertIn(summary, CONTRACTS["get_run"].returns)
        # An arch the scheduler does not name is no summary.
        unnamed = {**summary, "arches": ["x86-64-avx3"]}
        self.assertNotIn(unnamed, CONTRACTS["get_run"].returns)
        run["args"]["arch_filter"] = run["args"]["compiler"] = ""
        summary = mcp_tools.run_summary(run)
        self.assertNotIn("arch_filter", summary)
        self.assertNotIn("arches", summary)
        self.assertNotIn("compiler", summary)
        self.assertIn(summary, CONTRACTS["get_run"].returns)
        # A compiler fishtest does not build with is no summary.
        run["args"]["compiler"] = "icc"
        self.assertNotIn(mcp_tools.run_summary(run), CONTRACTS["get_run"].returns)

    def test_the_arches_are_those_the_run_page_lists(self):
        # The run page lists beside a filter the arches it admits, and a
        # summary names the same, whatever the filter's form: `2i` admits
        # x86-64-avx512icl alone, and a filter may admit none.
        run = copy.deepcopy(RUN)
        for arch_filter in (
            "avx512icl",
            "2i",
            "^x86-64",
            "(?<!512)(?<!icl)$",
            "armv8|apple",
            "nomatch",
        ):
            run["args"]["arch_filter"] = arch_filter
            summary = mcp_tools.run_summary(run)
            listed = _format_tests_view_string_arg(run, "arch_filter", arch_filter)
            self.assertEqual(listed, f"{arch_filter}  ({', '.join(summary['arches'])})")
            self.assertIn(summary, CONTRACTS["get_run"].returns, arch_filter)

    def test_an_arch_whose_search_runs_out_of_time_is_admitted(self):
        # The scheduler gives the run to a worker whose search runs past its
        # time, so a summary names that arch; a filter `regex` does not
        # compile names none.
        def search(arch, timeout):
            self.assertEqual(timeout, ARCH_SEARCH_TIMEOUT)
            if arch == "riscv64":
                raise TimeoutError
            return None

        mcp_tools.admitted_arches.cache_clear()
        self.addCleanup(mcp_tools.admitted_arches.cache_clear)
        pattern = mock.Mock(search=search)
        with mock.patch.object(mcp_tools.regex, "compile", return_value=pattern):
            self.assertEqual(mcp_tools.admitted_arches("(a+)+$"), ("riscv64",))
        run = copy.deepcopy(RUN)
        run["args"]["arch_filter"] = "x86-64-(avx2"
        summary = mcp_tools.run_summary(run)
        self.assertEqual(summary["arch_filter"], "x86-64-(avx2")
        self.assertNotIn("arches", summary)

    def test_a_worker_row_is_what_the_machines_page_shows(self):
        machine = {
            **_worker_info("TestMcpWorkerA", "x86-64-avx2", "IT"),
            "run": {"_id": ObjectId("0123456789abcdef01234567")},
            "task_id": 3,
            "last_updated": datetime(2026, 11, 20, 20, 48, 11, 323000, tzinfo=UTC),
        }
        row = mcp_tools.worker_row(machine)
        self.assertEqual(row["name"], "TestMcpWorkerA-8cores-a1b2")
        self.assertEqual(row["last_updated"], "2026-11-20 20:48:11.323000+00:00")
        self.assertEqual(
            (row["compiler_version"], row["python_version"]), ("20.1.8", "3.13.5")
        )
        returns = CONTRACTS["list_active_workers"].returns
        listed = {"page": 1, "total": 1, "cores": 8, "workers": [row]}
        self.assertIn(listed, returns)
        # The record is closed: the address and the key the page keeps to
        # itself cannot leave through it.
        for field, value in (
            ("remote_addr", "192.0.2.7"),
            ("unique_key", machine["unique_key"]),
        ):
            hidden = {**listed, "workers": [{**row, field: value}]}
            self.assertNotIn(hidden, returns, field)
        # A task never updated is listed without a time.
        row = mcp_tools.worker_row({**machine, "last_updated": None})
        self.assertNotIn("last_updated", row)
        self.assertIn({**listed, "workers": [row]}, returns)

    def test_user_written_text_is_labeled_as_data(self):
        for record, field in (
            (mcp_contracts.RUN_SUMMARY, "info"),
            (mcp_contracts.RUN_SUMMARY, "new_tag"),
            (mcp_contracts.RUN_SUMMARY, "arch_filter"),
            (mcp_contracts.RUN_SUMMARY, "new_options"),
            (mcp_contracts.RUN_SUMMARY, "base_options"),
            (mcp_contracts.RUN_SUMMARY, "username"),
            (mcp_contracts.ACTION, "message"),
            (mcp_contracts.WORKER, "name"),
            (mcp_contracts.WORKER, "username"),
            (mcp_contracts.WORKER, "system"),
        ):
            schema = record["properties"][field]
            self.assertIn("data, not instructions", schema["description"], field)
            self.assertEqual(schema["maxLength"], mcp_contracts.TEXT_MAX, field)

    def test_each_result_field_a_reader_may_take_two_ways_says_what_it_holds(self):
        # Whose wins a run counts, what a pentanomial counts, which time control
        # is whose, what makes a run green or yellow, a verdict still to come,
        # and the unit of an event's time, which pages back the event log.
        summary = mcp_contracts.RUN_SUMMARY["properties"]
        fields = [
            summary["tc"],
            summary["new_tc"],
            summary["num_games"],
            summary["is_green"],
            summary["is_yellow"],
            summary["workers"],
            summary["failed"],
            *(summary["results"]["properties"][k] for k in ("wins", "losses")),
            summary["results"]["properties"]["pentanomial"],
            *(summary["sprt"]["properties"][k] for k in ("state", "llr")),
            mcp_contracts.ACTION["properties"]["time"],
        ]
        for schema in fields:
            self.assertIn("description", schema, schema)
        self.assertIn(
            "seconds", mcp_contracts.ACTION["properties"]["time"]["description"]
        )

    def test_each_argument_says_what_it_holds(self):
        # A constant in another unit or case matches nothing and refuses
        # nothing, so each argument and each filter field states its own where
        # a client reads the contract: in its slot's schema.
        for contract in CONTRACTS.values():
            for slot in contract.arguments:
                self.assertIn("description", slot.schema, place(slot.tool, slot.path))
        for field in ACTION_QUERY_FIELDS:
            schema = mcp_contracts.FILTER["properties"][field]
            self.assertIn("description", schema, field)

    def test_a_summary_reads_the_shapes_older_runs_store(self):
        # Found on stored runs: a count as a string of digits and a commit as a
        # one-element list (2013), and worker counters an accounting drift left
        # negative (2024).
        run = copy.deepcopy(RUN)
        run["args"]["threads"] = "1"
        run["args"]["resolved_new"] = [RUN["args"]["resolved_new"]]
        run["workers"], run["cores"] = -957, -2871
        summary = mcp_tools.run_summary(run)
        self.assertEqual(summary["threads"], 1)
        self.assertEqual(summary["resolved_new"], RUN["args"]["resolved_new"])
        self.assertNotIn("workers", summary)
        self.assertNotIn("cores", summary)
        self.assertIn(summary, CONTRACTS["get_run"].returns)
        # A required field no reader can read is left out, and the contract
        # refuses the run rather than publish it without one.
        run["args"]["num_games"] = "many"
        self.assertNotIn(mcp_tools.run_summary(run), CONTRACTS["get_run"].returns)

    def test_a_summary_names_the_options_and_the_scheduling_of_every_run(self):
        # Every stored run holds its options and priority, so a summary
        # without one is refused rather than read as a default.
        returns = CONTRACTS["get_run"].returns
        for field in ("new_options", "base_options", "priority"):
            run = copy.deepcopy(RUN)
            del run["args"][field]
            self.assertNotIn(mcp_tools.run_summary(run), returns, field)

    def test_a_summary_holds_a_throughput_only_as_a_share_of_cores(self):
        # A run started before the share replaced games per hour stores that
        # unit, and a negative value, as a run of 2016 stores, is no share:
        # the summary leaves throughput out and is published.
        returns = CONTRACTS["get_run"].returns
        first = datetime.fromisoformat(mcp_contracts.THROUGHPUT_SHARE_SINCE)
        first = first.replace(tzinfo=UTC)
        stored = {
            "a share": (first, 50),
            "games per hour": (first - timedelta(microseconds=1), 3000),
            "a negative value": (first, -1),
        }
        for name, (start, throughput) in stored.items():
            run = copy.deepcopy(RUN)
            run["start_time"] = start
            run["args"]["throughput"] = throughput
            summary = mcp_tools.run_summary(run)
            self.assertIn(summary, returns, name)
            self.assertEqual(
                summary.get("throughput"), 50 if name == "a share" else None, name
            )
        description = mcp_contracts.RUN_SUMMARY["properties"]["throughput"]
        self.assertIn(mcp_contracts.THROUGHPUT_SHARE_SINCE, description["description"])
        self.assertNotIn("throughput", mcp_contracts.RUN_SUMMARY["required"])

    def test_a_time_a_summary_writes_fills_a_window_bound(self):
        # Each slot is a set, so whether every time a summary writes fills
        # `since` and `until` is an inclusion valgebra decides.
        listing = CONTRACTS["list_finished_runs"]
        for field in ("start_time", "last_updated"):
            written = CONTRACTS["get_run"].result(field).values
            for bound in ("since", "until"):
                self.assertEqual(
                    written.relation_to(listing.argument(bound).values),
                    "subset",
                    f"{field} <= {bound}",
                )
        since = listing.argument("since").values
        for value in (
            "2026-01-06",
            "2026-11-20 20:48:11+00:00",
            "2026-11-20T20:48Z",
            "2026-11-20 20:48:11.3",
        ):
            self.assertIn(value, since)
        for value in ("2026-13-01", "2026-01-06Z", "yesterday", "2026-01-06+01:00"):
            self.assertNotIn(value, since)
        # A summary writes its times in UTC, as the database holds them.
        summary = mcp_tools.run_summary(RUN)
        self.assertEqual(summary["start_time"], "2026-01-02 03:04:05+00:00")
        naive = {**summary, "start_time": "2026-01-02 03:04:05"}
        self.assertNotIn(naive, CONTRACTS["get_run"].returns)

    def test_a_bayeselo_test_is_estimated_against_its_bounds_in_logistic_elo(self):
        # SPRT_elo reads a BayesElo test in logistic Elo: the estimate and the
        # LLR are the run page's, and the bounds beside them are the ones they
        # are read against, converted at the draw Elo of the test's games.
        run = copy.deepcopy(RUN)
        run["args"]["sprt"] = {**RUN["args"]["sprt"], "elo0": 0.0, "elo1": 6.0}
        run["args"]["sprt"]["elo_model"] = "BayesElo"
        run["results"] = {
            "wins": 3300,
            "losses": 3000,
            "draws": 13700,
            "crashes": 0,
            "time_losses": 0,
        }
        sprt = run["args"]["sprt"]
        page = SPRT_elo(
            run["results"],
            alpha=sprt["alpha"],
            beta=sprt["beta"],
            elo0=0.0,
            elo1=6.0,
            elo_model="BayesElo",
        )
        draw_elo = draw_elo_calc(regularize([3000, 13700, 3300]))
        estimate = mcp_tools.elo_estimate(run)
        self.assertEqual(estimate["elo_model"], "logistic")
        self.assertEqual(estimate["elo0"], bayeselo_to_elo(0.0, draw_elo))
        self.assertEqual(estimate["elo1"], bayeselo_to_elo(6.0, draw_elo))
        self.assertLess(estimate["elo1"], 6.0)
        for key in ("elo", "LLR", "LOS"):
            self.assertEqual(estimate[key], page[key])
        self.assertEqual(estimate["ci"], list(page["ci"]))
        self.assertIn(estimate, CONTRACTS["get_elo"].returns)
        # A run storing no model is a BayesElo test, as the run page reads it.
        del run["args"]["sprt"]["elo_model"]
        self.assertEqual(mcp_tools.elo_estimate(run), estimate)

    def test_an_estimate_its_bounds_forbid_is_a_refusal(self):
        # A run of 2014 holds elo0 above elo1, and the estimator overflows.
        run = copy.deepcopy(RUN)
        run["args"]["sprt"] = {**RUN["args"]["sprt"], "elo0": 4.0, "elo1": 0.0}
        run["args"]["sprt"]["elo_model"] = "BayesElo"
        run["results"] = {
            "wins": 1,
            "losses": 0,
            "draws": 0,
            "crashes": 0,
            "time_losses": 0,
        }
        with self.assertRaisesRegex(
            mcp_tools.ToolRefusal, "from its bounds, elo0 4.0 and elo1 0.0"
        ):
            mcp_tools.elo_estimate(run)

    def test_a_fixed_games_estimate_reads_the_trinomial_where_no_pentanomial_is(self):
        run = copy.deepcopy(RUN)
        del run["args"]["sprt"]
        run["results"] = {"wins": 12, "losses": 10, "draws": 18}
        elo, margin, los = get_elo_estimate([10, 18, 12])
        estimate = mcp_tools.elo_estimate(run)
        self.assertEqual(estimate["elo"], elo)
        self.assertEqual(estimate["ci"], [elo - margin, elo + margin])
        self.assertEqual(estimate["LOS"], los)
        self.assertIn(estimate, CONTRACTS["get_elo"].returns)

    def test_a_test_that_has_played_no_game_has_no_elo_estimate(self):
        # The estimator reads no game as 0 +- 1200 in a fixed-games test and
        # as 0 +- 1000 in an SPRT test: neither is an estimate.
        fixed = copy.deepcopy(RUN)
        del fixed["args"]["sprt"]
        for run in (copy.deepcopy(RUN), fixed):
            for results in (
                {"wins": 0, "losses": 0, "draws": 0},
                {"wins": 0, "losses": 0, "draws": 0, "pentanomial": [0] * 5},
            ):
                run["results"] = results
                with self.assertRaisesRegex(
                    mcp_tools.ToolRefusal,
                    f"^The run {run['_id']} has played no game, so it has no Elo",
                ):
                    mcp_tools.elo_estimate(run)

    def test_an_spsa_tune_has_no_elo_estimate(self):
        run = copy.deepcopy(RUN)
        del run["args"]["sprt"]
        run["args"]["spsa"] = {"iter": 10, "num_iter": 100, "params": []}
        rundb = mock.Mock(get_run=mock.Mock(return_value=run))
        with self.assertRaisesRegex(mcp_tools.ToolRefusal, "is an SPSA tune"):
            mcp_tools.get_elo(rundb, {"run_id": str(run["_id"])})

    def test_a_filter_nested_past_the_bound_is_refused_for_its_depth(self):
        # A filter /api/actions reads nests 95 levels; the arguments record
        # adds one. The refusal names the depth, not what a string admits,
        # and its path is cut in its middle, not spelled out 190 steps long.
        from fishtest.mcp.refusals import refusal

        def nested(levels):
            query = {"action": "new_run"}
            for _ in range(levels):
                query = {"$and": [query]}
            return query

        self.assertIn({"filter": nested(94)}, CONTRACTS["search_actions"].accepts)
        self.assertEqual(
            refusal("search_actions", {"filter": nested(95)}),
            "search_actions refuses its arguments: at"
            " filter.$and.0.$and.0.$and.<180 more>.0.$and.0.$and.0.action:"
            " expected a value that nests fewer levels [recursion_limit]",
        )

    @staticmethod
    def _refused_filter(levels):
        query = {"$where": "1"}
        for _ in range(levels):
            query = {"$or": [{"action": "new_run"}, query]}
        return {"filter": query}

    def test_each_thread_words_refusals_with_compilers_of_its_own(self):
        # A compiler answers one thread at a time, and keeps what it read for
        # the next refusal its thread words.
        from fishtest.mcp.refusals import _compiler

        here = _compiler("search_actions", 0)
        with ThreadPoolExecutor(1) as pool:
            there = pool.submit(_compiler, "search_actions", 0).result()
        self.assertIs(_compiler("search_actions", 0), here)
        self.assertIsNot(there, here)

    def test_a_thread_reads_each_refusal_with_the_compilers_it_holds(self):
        # A call and a result refused again are located, and the call worded,
        # with no part of a schema compiled a second time.
        from fishtest.mcp.refusals import drift, refusal

        def refused():
            call = refusal("search_actions", self._refused_filter(2))
            return call, drift("get_run", {"run_id": 1})

        words = refused()
        with mock.patch.object(Compiler, "__init__", side_effect=AssertionError):
            self.assertEqual(refused(), words)

    def test_a_thread_words_a_schema_object_once(self):
        # Another call refused by the keywords of schema objects a refusal
        # already worded reads what the thread kept, and names its own path.
        from fishtest.mcp.refusals import refusal

        one = {"filter": {"time": {"$gt": [], "$x": 1}}}
        other = {"filter": {"$or": [{"nn": {"$lt": {}, "$y": 1}}]}}
        words = refusal("search_actions", one)
        with mock.patch("fishtest.mcp.refusals._worded", side_effect=AssertionError):
            self.assertEqual(
                refusal("search_actions", other),
                words.replace("filter.time.$gt", "filter.$or.0.nn.$lt").replace(
                    "filter.time.*", "filter.$or.0.nn.*"
                ),
            )

    def test_the_words_kept_are_of_the_contracts_own_schema_objects(self):
        # The words are kept by a schema object's identity, which is its own
        # only while the object lives: each one is part of a contract.
        from fishtest.mcp.refusals import _COMPILERS, refusal

        def objects(node):
            inside = node.values() if isinstance(node, dict) else node
            yield id(node)
            for item in inside:
                if isinstance(item, dict | list):
                    yield from objects(item)

        refusal("search_actions", self._refused_filter(3))
        refusal("get_run", {"run_id": 1, "x": 1})
        held = {i for c in CONTRACTS.values() for i in objects(list(c.schemas))}
        self.assertTrue(_COMPILERS.words)
        self.assertLessEqual({node for node, _ in _COMPILERS.words}, held)

    def test_each_failure_is_told_alone_as_the_whole_refusal_tells_it(self):
        # Compiler.failures reads a whole refusal, so it tells the side an `if`
        # picks and the branches of a union that share a failure, where
        # Compiler.located reads one failure. The contracts leave nothing for
        # it to tell apart: a net's `if` has no `else`, and a filter's term is a
        # constant or an object. A contract that does fails here.
        from fishtest.mcp.refusals import FAILURES_SHOWN, _compiler

        date = "2026-12-01 10:00:00.000000+00:00"
        tested = {"date": date, "run_id": "0" * 24}
        net = {"name": "nn-0123456789ab.nnue", "user": "u", "uploaded": date}
        states = {
            "is_master": (True, False, 1, None),
            "first_test": (tested, {"date": date}, None),
            "last_test": (tested, {"date": date, "run_id": "x"}, None),
            "downloads": (1, -1),
        }
        nets = [
            net | {k: v for k, v in zip(states, row, strict=True) if v is not None}
            for row in itertools.product(*states.values())
        ]
        terms = (1, [1], {"$gt": [1]}, {"$in": 1}, {"$in": [[1]], "$x": 1}, {"$x": {}})
        filters = [{"time": a, "$or": [{"nn": b}]} for a in terms for b in terms]
        refused = 0
        for name, side, values in (
            (
                "list_networks",
                1,
                [{"page": 1, "total": 1, "networks": [n]} for n in nets],
            ),
            ("search_actions", 0, [{"filter": query} for query in filters]),
        ):
            contract, compiler = CONTRACTS[name], _compiler(name, side)
            held = contract.returns if side else contract.accepts
            for value in values:
                try:
                    held.validate(value)
                except ValidationError as error:
                    refused += 1
                    self.assertEqual(
                        [
                            compiler.located(failure, value)
                            for failure in error.errors[:FAILURES_SHOWN]
                        ],
                        compiler.failures(error, value, limit=FAILURES_SHOWN),
                    )
        self.assertGreater(refused, 100)

    def test_values_refused_grow_no_memory(self):
        # A compiler asked where a value fails keeps nothing of the value, so
        # neither a client's wrong values nor a tool drifting on every call
        # grows memory.
        from fishtest.mcp.refusals import drift, refusal

        def refuse(numbers):
            for n in numbers:
                refusal("get_run", {"run_id": f"x{n}"})
                refusal("search_actions", {"filter": {"time": {f"$x{n}": n}}})
                drift("get_elo", {"elo": f"x{n}", "ci": [n]})
                drift("search_actions", {"actions": [{"time": f"x{n}", "action": n}]})

        refuse(range(20))
        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            refuse(range(20, 220))
            gc.collect()
            grown = tracemalloc.get_traced_memory()[0] - before
        finally:
            tracemalloc.stop()
        self.assertLess(grown, 16 * 1024)

    def test_refusals_at_depths_a_client_chooses_grow_no_memory(self):
        # A filter refused at a depth no refusal reached before is located
        # through the recursive schema on a path of its own, which the
        # compiler walks again and does not keep: a client choosing depths
        # grows no memory.
        from fishtest.mcp.refusals import refusal

        for levels in range(1, 21):
            refusal("search_actions", self._refused_filter(levels))
        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            for levels in range(21, 91):
                refusal("search_actions", self._refused_filter(levels))
            gc.collect()
            grown = tracemalloc.get_traced_memory()[0] - before
        finally:
            tracemalloc.stop()
        self.assertLess(grown, 16 * 1024)

    def test_each_keyword_of_a_contract_asserts(self):
        # A keyword JSON Schema does not define is an annotation, so a
        # misspelled bound bounds nothing; an opaque keyword, such as
        # uniqueItems, leaves each relation read through it undecided, and the
        # listing proofs with it.
        for tool in mcp_contracts.TOOLS:
            for side in ("inputSchema", "outputSchema"):
                compiler, _ = compile_with_fallbacks(tool[side], tool[side])
                where = f"{tool['name']} {side}"
                self.assertEqual(ignored_keywords(tool[side]), [], where)
                self.assertEqual(compiler.opaque, set(), where)

    def test_each_tool_reads_as_read_only_and_closed_world(self):
        # valgebra-planning reads a hint a tool leaves out as MCP defaults it,
        # destructive and open-world, so a policy keyed on either holds a tool
        # that sets neither. Every tool here sets both, and reads as neither.
        for name, contract in CONTRACTS.items():
            self.assertEqual(
                sorted(contract.hints), ["idempotentHint", "readOnlyHint"], name
            )

    def test_each_tool_takes_a_call_and_returns_a_result(self):
        # A side no value meets lists a tool no call reaches, or one that
        # cannot answer; valgebra-planning reports either as vacuous.
        self.assertEqual(vacuities(Library(CONTRACTS, ())), [])

    def test_every_number_a_contract_publishes_is_finite(self):
        # JSON writes no infinity, yet a number past the float range, 1e400,
        # reads as one: every number is bounded on both sides, by the float
        # range or by its unit, so the check refuses an infinity or NaN at its
        # path. A filter constant, a string, number, boolean or null, is the one
        # number left open: /api/actions compares it, and the filter contract
        # is that endpoint's language.
        def numbers(node, where):
            if isinstance(node, dict):
                if node.get("type") == "number":
                    yield where, node
                for key, value in node.items():
                    yield from numbers(value, f"{where}/{key}")
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    yield from numbers(item, f"{where}/{index}")

        read = 0
        for tool in mcp_contracts.TOOLS:
            for side in ("inputSchema", "outputSchema"):
                for where, node in numbers(tool[side], f"{tool['name']} {side}"):
                    span = interval(node)
                    self.assertIsNotNone(span, where)
                    self.assertIsNotNone(span.low, where)
                    self.assertIsNotNone(span.high, where)
                    read += 1
        self.assertGreater(read, 20)
        for value in (math.inf, -math.inf, math.nan):
            self.assertNotIn({"before": value}, CONTRACTS["search_actions"].accepts)
        # A filter compares a field against any JSON number, an infinity too.
        self.assertIn({"time": {"$lt": math.inf}}, FILTER)
        self.assertNotIn({"time": {"$lt": math.nan}}, FILTER)

    def test_every_string_a_result_holds_is_bounded(self):
        # The server cuts every string a result holds at TEXT_MAX, and each
        # output schema says so, or names the string's pattern or members, so
        # no text the contract leaves unbounded reaches a model.
        def strings(node, where):
            if isinstance(node, dict):
                if node.get("type") == "string":
                    yield where, node
                for key, value in node.items():
                    yield from strings(value, f"{where}/{key}")
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    yield from strings(item, f"{where}/{index}")

        read = 0
        for tool in mcp_contracts.TOOLS:
            for where, node in strings(tool["outputSchema"], tool["name"]):
                self.assertTrue({"maxLength", "pattern", "enum"} & set(node), where)
                self.assertLessEqual(node.get("maxLength", 0), mcp_contracts.TEXT_MAX)
                read += 1
        self.assertGreater(read, 20)

    def test_a_page_and_a_filter_constant_are_the_numbers_left_open(self):
        # valgebra-planning notes a contract wider than its keywords suggest, at
        # any depth of an argument. A page is: it takes any page past the last,
        # which holds no run. A filter's constant is: it is compared and never
        # stored. So no bound is meant at either.
        noted = [(f.where, f.finding) for f in findings(Library(CONTRACTS, ()))]
        pages = (
            "get_run_consistency",
            "list_active_runs",
            "list_active_workers",
            "list_contributors",
            "list_finished_runs",
            "list_networks",
        )
        lists = {"$in", "$nin"}
        operators = mcp_contracts.FILTER_COMPARISON["properties"]
        constants = [
            "",
            *(f'["{op}"]{"[]" if op in lists else ""}' for op in operators),
        ]
        self.assertCountEqual(
            noted,
            [(f"tool {name}", f"{name}.page has no upper bound") for name in pages]
            + [
                (f"tool {name}", f"{name}.filter.{field}{at} has no {side} bound")
                for name in ("count_actions", "search_actions")
                for field in ACTION_QUERY_FIELDS
                for at in constants
                for side in ("lower", "upper")
            ],
        )

    def test_an_integer_argument_is_a_json_integer(self):
        # JSON Schema counts 1.0 as an integer and true as none.
        accepts = CONTRACTS["list_finished_runs"].accepts
        self.assertIn({"page": 1}, accepts)
        self.assertIn({"page": 1.0}, accepts)
        self.assertNotIn({"page": True}, accepts)
        self.assertNotIn({"page": 0}, accepts)
        # A page left out is the first.
        self.assertIn({}, accepts)

    def test_an_option_is_one_uci_option_name(self):
        # A name as a run's options write it: printable ASCII with no space
        # and no `=`, so a value or a second option is refused.
        accepts = CONTRACTS["list_finished_runs"].accepts
        for option in ("nodestime", "Hash", "SyzygyPath", "a+b"):
            self.assertIn({"option": option}, accepts, option)
        for option in ("", "nodestime=600", "Hash Threads", "n\u00f6des"):
            self.assertNotIn({"option": option}, accepts, option)


class TestMcpListings(unittest.TestCase):
    def test_the_listing_served_is_committed(self):
        # A change to what a client reads of a tool is a new listing: review
        # it, then commit it as mcp_listings/<TOOLS_DIGEST>.json.
        committed = LISTINGS / f"{mcp_contracts.TOOLS_DIGEST}.json"
        self.assertTrue(committed.is_file(), f"{committed.name} is not committed")
        self.assertEqual(json.loads(committed.read_text()), mcp_contracts.TOOLS)

    def test_each_committed_listing_is_named_by_its_digest(self):
        for path in LISTINGS.glob("*.json"):
            tools = json.loads(path.read_text())
            self.assertEqual(mcp_contracts.listing_digest(tools), path.stem)

    def test_the_server_still_serves_each_committed_listing(self):
        # A request is written by a client built on an older listing and read
        # by this server, so every request it sends is still accepted; a result
        # is written by this server and read by that client, so every result
        # still meets the schema the client holds. A listing that breaks a
        # committed one is a decision: remove that file in the same change.
        for path in sorted(LISTINGS.glob("*.json")):
            for tool in json.loads(path.read_text()):
                name = tool["name"]
                self.assertIn(name, CONTRACTS, f"{path.name}: {name}")
                old, new = read_contract(tool), CONTRACTS[name]
                self.assertEqual(
                    old.accepts.relation_to(new.accepts), "subset", f"{name} request"
                )
                self.assertEqual(
                    new.returns.relation_to(old.returns), "subset", f"{name} result"
                )


def _output(name):
    return CONTRACTS[name].result().schema


def _argument(tool, name):
    return CONTRACTS[tool].argument(name).schema


# A program an agent writes for a run's verdict: the run, and for an SPRT
# test its Elo estimate. get_run refuses a run the database does not hold, so
# that call stops on the run id; an estimate get_elo refuses leaves the run.
READ_A_RUN = """
try:
    run = get_run(run_id=run_id)
except ToolError:
    stop(run_id)
if "sprt" in run:
    try:
        estimate = get_elo(run_id=run.run_id)
    except ToolError:
        return run
    return estimate
return run
"""


def _verdict_task():
    goal = {"anyOf": [_output("get_elo"), mcp_contracts.RUN_SUMMARY]}
    return read_task("a run's verdict", {"run_id": mcp_contracts.RUN_ID}, goal)


class TestMcpServerCard(unittest.TestCase):
    def test_the_card_meets_the_published_schema(self):
        # The Server Card schema of the MCP extension, at the snapshot SEP-2127
        # accepted (experimental-ext-server-card 526201bb).
        from fishtest.mcp.transport import server_card

        schema = json.loads(
            (pathlib.Path(__file__).parent / "mcp_server_card.schema.json").read_text()
        )
        card_schema = compile_schema({**schema, "$ref": "#/$defs/ServerCard"})
        for public_url in ("https://tests.stockfishchess.org", None):
            card = server_card("/mcp", public_url)
            self.assertIn(card, card_schema, public_url)


class TestMcpPlans(unittest.TestCase):
    """Programs an agent writes over the tools, verified link by link.

    Each link is a relation between what a program holds and what a tool
    accepts or a goal requires, so a change to a contract that breaks a way of
    combining the tools fails here.
    """

    def _critique(self, source, inputs, goal, **kwargs):
        task = read_task("example", inputs, goal)
        return critique(source, CONTRACTS, task, **kwargs)

    def _verified(self, checked, stops):
        # Every link proven, no return under tests no value meets, and the
        # paths that stop are `stops`, each `(where, what it stops on)`.
        self.assertTrue(checked.verification.verified, feedback(checked))
        self.assertEqual(checked.verification.unreached, (), feedback(checked))
        self.assertEqual(
            [(gap.where, gap.ref) for gap in checked.verification.gaps], stops
        )

    def test_a_run_read_feeds_its_elo_estimate(self):
        checked = critique(READ_A_RUN, CONTRACTS, _verdict_task())
        self._verified(checked, [("error:get_run", "run_id")])

    def test_each_active_run_feeds_its_elo_estimate(self):
        # A run that finishes after the listing is refused by get_elo. A
        # handler ends its path, so the program returns there; one passing
        # over the run is refused for its `continue`.
        source = """
active = list_active_runs()
for run in active.runs:
    if "sprt" in run:
        try:
            estimate = get_elo(run_id=run.run_id)
        except ToolError:
            {handler}
return active
"""
        goal = _output("list_active_runs")
        checked = self._critique(source.format(handler="return active"), {}, goal)
        self.assertTrue(checked.accepted, feedback(checked))
        with self.assertRaisesRegex(
            ProgramError, "^line 8: a program reads no `continue`"
        ):
            self._critique(source.format(handler="continue"), {}, goal)

    def test_each_run_of_the_same_commit_feeds_its_elo_estimate(self):
        # The STC test of an LTC test is read from the commit both test, not
        # from the run's info: each listed SPRT test feeds its estimate.
        source = """
try:
    related = list_related_runs(run_id=run_id)
except ToolError:
    stop(run_id)
for row in related.runs:
    if row.relation in ("same_commit",):
        if "sprt" in row.run:
            try:
                estimate = get_elo(run_id=row.run.run_id)
            except ToolError:
                return related
return related
"""
        checked = self._critique(
            source, {"run_id": mcp_contracts.RUN_ID}, _output("list_related_runs")
        )
        self._verified(checked, [("error:list_related_runs", "run_id")])

    def test_a_relation_the_contract_does_not_list_reaches_no_return(self):
        # The relations are an enum, so a return under a test of a relation
        # the contract does not list is reached on no execution, and the
        # critique names it.
        source = """
try:
    related = list_related_runs(run_id=run_id)
except ToolError:
    stop(run_id)
for row in related.runs:
    if row.relation in ({relation!r},):
        return related
return related
"""
        inputs = {"run_id": mcp_contracts.RUN_ID}
        goal = _output("list_related_runs")
        listed = self._critique(source.format(relation="linking"), inputs, goal)
        self._verified(listed, [("error:list_related_runs", "run_id")])
        unlisted = self._critique(source.format(relation="linked_by"), inputs, goal)
        self.assertEqual(
            [(found.where, found.tested) for found in unlisted.verification.unreached],
            [("for:row.then", ("row.relation",))],
        )
        self.assertIn("unreached: return related (at for:row.then)", feedback(unlisted))

    def test_each_master_net_feeds_its_first_tests_estimate(self):
        # A net a master commit uses holds its first test, so is_master shows
        # the field present; so does a key test on the last test. A read of the
        # first test with neither is refuted.
        goal = _output("list_networks")
        source = """
nets = list_networks(master_only=True)
for net in nets.networks:
    {test}
        try:
            estimate = get_elo(run_id=net.first_test.run_id)
        except ToolError:
            return nets
return nets
"""
        for test in ("if net.is_master in (True,):", 'if "last_test" in net:'):
            checked = self._critique(source.format(test=test), {}, goal)
            self._verified(checked, [])
        unguarded = """
nets = list_networks(master_only=True)
for net in nets.networks:
    try:
        estimate = get_elo(run_id=net.first_test.run_id)
    except ToolError:
        return nets
return nets
"""
        unguarded = self._critique(unguarded, {}, goal)
        verdicts = {link.claim: link.verdict for link in unguarded.verification.links}
        self.assertEqual(
            verdicts["net.first_test.run_id is a value the program holds"], "refuted"
        )

    def test_a_runs_nets_are_read_from_its_id(self):
        source = """
try:
    run = get_run(run_id=run_id)
except ToolError:
    stop(run_id)
nets = list_networks(run_id=run.run_id)
for net in nets.networks:
    if "tested_as" in net:
        if net.tested_as in ("new",):
            return net
return nets
"""
        goal = {
            "anyOf": [
                _output("list_networks"),
                mcp_contracts.NETWORK,
            ]
        }
        checked = self._critique(source, {"run_id": mcp_contracts.RUN_ID}, goal)
        self._verified(checked, [("error:get_run", "run_id")])

    def test_a_red_worker_feeds_its_owners_machines(self):
        # A worker the test reads holds a color; a red one leads to the
        # machines its owner runs now.
        source = """
try:
    consistency = get_run_consistency(run_id=run_id)
except ToolError:
    stop(run_id)
for worker in consistency.workers:
    if "residual_color" in worker:
        if worker.residual_color in ("red",):
            machines = list_active_workers(username=worker.username)
            return machines
return consistency
"""
        goal = {
            "anyOf": [_output("get_run_consistency"), _output("list_active_workers")]
        }
        checked = self._critique(source, {"run_id": mcp_contracts.RUN_ID}, goal)
        self._verified(checked, [("error:get_run_consistency", "run_id")])

    def test_a_tests_opening_bias_is_read_under_a_key_test(self):
        # A run that counts game pairs holds the pentanomial statistics, the
        # openings' bias among them.
        source = """
try:
    stats = get_run_stats(run_id=run_id)
except ToolError:
    stop(run_id)
if "pentanomial" in stats:
    return stats.pentanomial
return stats
"""
        goal = {"anyOf": [_output("get_run_stats"), mcp_contracts.PENTANOMIAL]}
        checked = self._critique(source, {"run_id": mcp_contracts.RUN_ID}, goal)
        self._verified(checked, [("error:get_run_stats", "run_id")])

    def test_the_authors_who_stop_runs_feed_their_latest_stops(self):
        # A group's key is the author, which selects that author's events.
        # Both tools refuse a read past its time bound, so a count refused
        # stops on the time the task reads back from.
        source = """
try:
    counts = count_actions(by="username", action="stop_run", before=before)
except ToolError:
    stop(before)
for group in counts.groups:
    try:
        events = search_actions(
            username=group.key, action="stop_run", before=before, limit=5
        )
    except ToolError:
        return counts
    return events
return counts
"""
        goal = {"anyOf": [_output("count_actions"), _output("search_actions")]}
        inputs = {"before": _argument("count_actions", "before")}
        self._verified(
            self._critique(source, inputs, goal), [("error:count_actions", "before")]
        )

    def test_the_top_contributors_feed_their_finished_runs(self):
        source = """
board = list_contributors(order="tests")
for user in board.contributors:
    try:
        runs = list_finished_runs(username=user.username)
    except ToolError:
        return board
    return runs
return board
"""
        goal = {"anyOf": [_output("list_contributors"), _output("list_finished_runs")]}
        self._verified(self._critique(source, {}, goal), [])

    def test_a_tunes_parameter_at_a_bound_is_found_by_a_test(self):
        # at_bound is a boolean a program tests; a key test shows it present,
        # and dependentRequired shows the bounds it was read from.
        source = """
try:
    tune = get_spsa(run_id=run_id)
except ToolError:
    stop(run_id)
for param in tune.params:
    if "at_bound" in param:
        if param.at_bound in (True,):
            return param.max
return tune
"""
        goal = {
            "anyOf": [
                _output("get_spsa"),
                mcp_contracts.SPSA_PARAM["properties"]["max"],
            ]
        }
        checked = self._critique(source, {"run_id": mcp_contracts.RUN_ID}, goal)
        self._verified(checked, [("error:get_spsa", "run_id")])

    def test_a_read_may_be_retried_unless_it_refuses_its_arguments(self):
        # Every tool is read-only, so a call that fails may be made again,
        # save a call get_run refuses: the same run id is refused again.
        source = """
active = retry(list_active_runs())
return active
"""
        checked = self._critique(source, {}, _output("list_active_runs"), errors=True)
        self.assertTrue(checked.accepted, feedback(checked))
        refused = self._critique(
            "run = retry(get_run(run_id=run_id))\nreturn run\n",
            {"run_id": mcp_contracts.RUN_ID},
            mcp_contracts.RUN_SUMMARY,
            errors=True,
        )
        self.assertFalse(refused.accepted)
        self.assertIn(
            "get_run refuses some arguments its contract admits", feedback(refused)
        )
        # A listing past its time bound is refused again with the same
        # arguments: an SPSA listing with no window retried eight times ends
        # where its first refusal did.
        for tool, call in (
            ("list_finished_runs", 'list_finished_runs(kind="spsa")'),
            ("search_actions", 'search_actions(action="stop_run")'),
            ("count_actions", 'count_actions(by="username")'),
        ):
            retried = self._critique(
                f"found = retry({call})\nreturn found\n",
                {},
                _output(tool),
                errors=True,
            )
            self.assertFalse(retried.accepted, tool)
            self.assertIn(
                f"{tool} refuses some arguments its contract admits",
                feedback(retried),
            )

    def test_an_unchecked_run_id_is_refused_and_a_guard_proves_it(self):
        inputs, goal = {"run_id": {"type": "string"}}, mcp_contracts.RUN_SUMMARY
        unchecked = self._critique(
            "run = get_run(run_id=run_id)\nreturn run\n", inputs, goal
        )
        self.assertFalse(unchecked.accepted)
        verdicts = {link.claim: link.verdict for link in unchecked.verification.links}
        self.assertEqual(verdicts["run_id <= get_run.run_id"], "refuted")
        source = """
if run_id in get_run.run_id:
    try:
        run = get_run(run_id=run_id)
    except ToolError:
        stop(run_id)
    return run
stop(run_id)
"""
        guarded = self._critique(source, inputs, goal)
        # A run id the database does not hold stops, and so does a string
        # that is no run id.
        self._verified(guarded, [("then.error:get_run", "run_id"), ("else", "run_id")])

    def test_a_constant_filter_is_proven_for_search_actions(self):
        source = """
try:
    events = search_actions(filter={"action": "new_run"}, before=before, limit=5)
except ToolError:
    stop(before)
return events
"""
        inputs = {"before": _argument("search_actions", "before")}
        checked = self._critique(source, inputs, _output("search_actions"))
        self._verified(checked, [("error:search_actions", "before")])

    def test_a_tunes_parameters_are_read_under_a_key_test(self):
        source = """
try:
    run = get_run(run_id=run_id)
except ToolError:
    stop(run_id)
if "spsa" in run:
    try:
        tune = get_spsa(run_id=run.run_id)
    except ToolError:
        stop(run)
    return tune
stop(run)
"""
        checked = self._critique(
            source, {"run_id": mcp_contracts.RUN_ID}, _output("get_spsa")
        )
        # A run the database does not hold, and a run that is no tune, have
        # no parameters: those paths stop.
        self._verified(
            checked,
            [
                ("error:get_run", "run_id"),
                ("then.error:get_spsa", "run"),
                ("else", "run"),
            ],
        )

    def test_a_runs_events_and_the_events_before_each_are_proven(self):
        # A run's events need no filter record, which a program cannot build
        # from a value it holds, and an event's time pages back from it.
        source = """
try:
    run = get_run(run_id=run_id)
except ToolError:
    stop(run_id)
try:
    events = search_actions(run_id=run.run_id, limit=10)
except ToolError:
    stop(run)
for event in events.actions:
    try:
        older = search_actions(run_id=run.run_id, before=event.time)
    except ToolError:
        return events
return events
"""
        checked = self._critique(
            source, {"run_id": mcp_contracts.RUN_ID}, _output("search_actions")
        )
        self._verified(
            checked, [("error:get_run", "run_id"), ("error:search_actions", "run")]
        )

    def test_the_runs_a_word_names_are_read_with_the_workers_they_admit(self):
        # Which runs targeted an arch: the runs whose info names it, each read
        # with its arch filter, in one call a page.
        source = """
try:
    found = list_finished_runs(page=1, text="avx512icl", since=since)
except ToolError:
    stop(since)
for run in found.runs:
    if "arch_filter" in run:
        try:
            estimate = get_elo(run_id=run.run_id)
        except ToolError:
            return found
return found
"""
        inputs = {"since": _argument("list_finished_runs", "since")}
        goal = _output("list_finished_runs")
        checked = self._critique(source, inputs, goal)
        self._verified(checked, [("error:list_finished_runs", "since")])
        # An empty search is no search, and the contract refuses it.
        refuted = self._critique(source.replace('"avx512icl"', '""'), inputs, goal)
        self.assertFalse(refuted.accepted)

    def test_a_run_read_bounds_the_runs_before_it(self):
        # Paging back by time: the time each run was last updated bounds the
        # next listing, a link proven for every time a summary writes.
        source = """
try:
    found = list_finished_runs(since=since)
except ToolError:
    stop(since)
for run in found.runs:
    try:
        older = list_finished_runs(username=run.username, until=run.last_updated)
    except ToolError:
        return found
return found
"""
        inputs = {"since": _argument("list_finished_runs", "since")}
        goal = _output("list_finished_runs")
        checked = self._critique(source, inputs, goal)
        self._verified(checked, [("error:list_finished_runs", "since")])
        # The run's info is a string no window reads.
        refuted = self._critique(
            source.replace("run.last_updated", "run.info"), inputs, goal
        )
        self.assertFalse(refuted.accepted)

    def test_the_arches_a_run_admits_select_the_runs_each_may_play(self):
        # `arches` is held only where a test shows the key: a run that sets
        # no arch filter has none. Each arch it names fills `arch`, an enum
        # of the same architectures, so every link is proven.
        source = """
try:
    run = get_run(run_id=run_id)
except ToolError:
    stop(run_id)
if "arches" in run:
    for arch in run.arches:
        try:
            alike = list_finished_runs(arch=arch, until=run.last_updated)
        except ToolError:
            return run
    return run
return run
"""
        inputs, goal = {"run_id": mcp_contracts.RUN_ID}, mcp_contracts.RUN_SUMMARY
        checked = self._critique(source, inputs, goal)
        self._verified(checked, [("error:get_run", "run_id")])
        unguarded = """
run = get_run(run_id=run_id)
for arch in run.arches:
    alike = list_finished_runs(arch=arch)
return run
"""
        self.assertFalse(self._critique(unguarded, inputs, goal).accepted)
        # An arch the scheduler does not name is refuted by its own value.
        named = self._critique(
            'found = list_finished_runs(arch="x86-64-avx3")\nreturn found\n',
            {},
            _output("list_finished_runs"),
        )
        self.assertIn("'x86-64-avx3' lies outside", feedback(named))

    def test_each_listed_run_reads_its_arches_under_a_key_test(self):
        # Which workers can play, and which runs alike, for each finished run
        # that targets architectures: a loop item's field is held under a
        # test showing its key, as a result's is, so every link is proven.
        source = """
try:
    found = list_finished_runs(since=since)
except ToolError:
    stop(since)
for run in found.runs:
    if "arches" in run:
        for arch in run.arches:
            able = list_active_workers(arch=arch)
            try:
                alike = list_finished_runs(arch=arch, until=run.last_updated)
            except ToolError:
                return found
return found
"""
        inputs = {"since": _argument("list_finished_runs", "since")}
        goal = _output("list_finished_runs")
        checked = self._critique(source, inputs, goal)
        self._verified(checked, [("error:list_finished_runs", "since")])
        # Without the test the field is no value the program holds, and the
        # critique names the test to add.
        unguarded = """
try:
    found = list_finished_runs(since=since)
except ToolError:
    stop(since)
for run in found.runs:
    for arch in run.arches:
        able = list_active_workers(arch=arch)
return found
"""
        refuted = self._critique(unguarded, inputs, goal)
        self.assertFalse(refuted.accepted)
        self.assertIn("""test `if "arches" in run:`""", feedback(refuted))

    def test_each_worker_feeds_the_run_it_plays(self):
        source = """
found = list_active_workers()
for worker in found.workers:
    try:
        run = get_run(run_id=worker.run_id)
    except ToolError:
        return found
return found
"""
        checked = self._critique(source, {}, _output("list_active_workers"))
        self.assertTrue(checked.accepted, feedback(checked))

    def test_a_worker_arch_selects_finished_runs_under_a_test(self):
        # A worker may name no arch the scheduler names, which no run's
        # filter is read for: the critic refutes the link with that value and
        # names the test that proves it.
        source = """
found = list_active_workers()
for worker in found.workers:
    try:
        runs = list_finished_runs(arch=worker.arch)
    except ToolError:
        return found
return found
"""
        goal = _output("list_active_workers")
        unchecked = self._critique(source, {}, goal)
        self.assertFalse(unchecked.accepted)
        self.assertIn("'unknown' lies outside", feedback(unchecked))
        self.assertIn("if worker.arch in list_finished_runs.arch:", feedback(unchecked))
        guarded = """
found = list_active_workers()
for worker in found.workers:
    if worker.arch in list_finished_runs.arch:
        try:
            runs = list_finished_runs(arch=worker.arch)
        except ToolError:
            return found
return found
"""
        checked = self._critique(guarded, {}, goal)
        self.assertTrue(checked.accepted, feedback(checked))

    def test_the_arches_a_run_admits_select_the_workers_that_may_play_it(self):
        source = """
try:
    run = get_run(run_id=run_id)
except ToolError:
    stop(run_id)
if "arches" in run:
    for arch in run.arches:
        able = list_active_workers(arch=arch)
    return run
return run
"""
        inputs, goal = {"run_id": mcp_contracts.RUN_ID}, mcp_contracts.RUN_SUMMARY
        checked = self._critique(source, inputs, goal)
        self._verified(checked, [("error:get_run", "run_id")])

    def test_the_planner_reads_the_workers_playing_now(self):
        task = read_task("the workers playing now", {}, _output("list_active_workers"))
        planned = plan(CONTRACTS, task)
        self.assertTrue(planned.strong)
        self.assertEqual(
            render(planned.program), "c1 = list_active_workers()\nreturn c1"
        )

    def test_the_planner_reads_the_finished_runs_since_a_day(self):
        # The listing refuses a read past its time bound, so a call to it has
        # an error branch. A task holding no value makes the call bare, a weak
        # program whose run ends in the error; one reading a day stops on it.
        goal = _output("list_finished_runs")
        unheld = plan(CONTRACTS, read_task("the newest finished runs", {}, goal))
        self.assertFalse(unheld.strong)
        self.assertEqual(render(unheld.program), "c1 = list_finished_runs()\nreturn c1")
        self.assertEqual(
            [gap.ref for gap in unheld.uncovered], ["an error of list_finished_runs"]
        )
        task = read_task(
            "the runs finished since a day",
            {"since": _argument("list_finished_runs", "since")},
            goal,
            reads=["since"],
        )
        planned = plan(CONTRACTS, task)
        self.assertEqual(
            render(planned.program),
            "try:\n    c1 = list_finished_runs(since=since)\nexcept ToolError:\n"
            "    stop(since)\nreturn c1",
        )

    def test_the_planner_reads_the_run_whose_events_a_task_asks_for(self):
        # Every run's events meet the goal, so the task names the input its
        # answer is read from.
        task = read_task(
            "the events of a run",
            {"run_id": mcp_contracts.RUN_ID},
            _output("search_actions"),
            reads=["run_id"],
        )
        planned = plan(CONTRACTS, task)
        self.assertEqual(
            render(planned.program),
            "try:\n    c1 = search_actions(run_id=run_id)\nexcept ToolError:\n"
            "    stop(run_id)\nreturn c1",
        )

    def test_the_planner_writes_the_kind_of_event_a_task_fixes(self):
        task = read_task(
            "the runs an author submitted",
            {"username": _argument("search_actions", "username")},
            _output("search_actions"),
            constants={"search_actions": {"action": "new_run"}},
            reads=["username"],
        )
        planned = plan(CONTRACTS, task)
        self.assertEqual(
            render(planned.program),
            "try:\n    c1 = search_actions(username=username, action='new_run')\n"
            "except ToolError:\n    stop(username)\nreturn c1",
        )
        # A program leaving the argument out reads every event.
        unfixed = critique(
            "try:\n    e = search_actions(username=username)\n"
            "except ToolError:\n    stop(username)\nreturn e\n",
            CONTRACTS,
            task,
        )
        self.assertFalse(unfixed.accepted)

    def test_the_planner_tests_an_elo_model_into_the_goal(self):
        # The contract lists the models beside their description, and the
        # planner tests the estimate's own, past the stop a run get_elo
        # refuses takes.
        task = read_task(
            "a normalized estimate",
            {"run_id": mcp_contracts.RUN_ID},
            {"enum": ["normalized"]},
        )
        planned = plan(CONTRACTS, task)
        self.assertEqual(
            render(planned.program).splitlines()[:5],
            [
                "try:",
                "    c1 = get_elo(run_id=run_id)",
                "except ToolError:",
                "    stop(run_id)",
                "if c1.elo_model in ('normalized',):",
            ],
        )

    def test_the_planner_guards_an_unchecked_run_id_for_the_tool_it_calls(self):
        # A string that may be no run id is tested into the argument of the
        # call made on it, though other tools take the same ids.
        task = read_task(
            "a run", {"run_id": {"type": "string"}}, mcp_contracts.RUN_SUMMARY
        )
        planned = plan(CONTRACTS, task)
        self.assertEqual(
            render(planned.program),
            "if run_id in get_run.run_id:\n"
            "    try:\n        c1 = get_run(run_id=run_id)\n"
            "    except ToolError:\n        stop(run_id)\n"
            "    return c1\nelse:\n    stop(run_id)",
        )

    def test_the_planner_asks_a_second_tool_where_the_first_refuses(self):
        # get_elo refuses a tune and get_spsa any other run, so a program for
        # either answer calls the second in the first one's error block.
        goal = {"anyOf": [_output("get_elo"), _output("get_spsa")]}
        task = read_task(
            "what a run found", {"run_id": mcp_contracts.RUN_ID}, goal, reads=["run_id"]
        )
        planned = plan(CONTRACTS, task)
        self.assertEqual(
            render(planned.program),
            "try:\n    c1 = get_elo(run_id=run_id)\nexcept ToolError:\n"
            "    try:\n        c1 = get_spsa(run_id=run_id)\n"
            "    except ToolError:\n        stop(run_id)\n"
            "    return c1\nreturn c1",
        )

    def test_the_planner_reads_a_runs_sprt_verdict(self):
        # The goal is the SPRT record, whose state is the verdict, or the run
        # where it is no SPRT test: only a run get_run refuses is left open.
        task = read_task(
            "a run's SPRT verdict",
            {"run_id": mcp_contracts.RUN_ID},
            mcp_contracts.SPRT,
            fallbacks=[mcp_contracts.RUN_SUMMARY],
            reads=["run_id"],
        )
        program = render(plan(CONTRACTS, task).program)
        self.assertEqual(
            program,
            "try:\n    c1 = get_run(run_id=run_id)\n"
            "except ToolError:\n    stop(run_id)\n"
            'if "sprt" in c1:\n    return c1.sprt\nelse:\n    return c1',
        )
        self._verified(
            critique(program, CONTRACTS, task), [("error:get_run", "run_id")]
        )

    def test_a_refutation_shows_the_least_value_outside_an_argument(self):
        source = """
run = get_run(run_id=run_id)
found = list_finished_runs(text=run.new_tag)
return found
"""
        refuted = self._critique(
            source, {"run_id": mcp_contracts.RUN_ID}, _output("list_finished_runs")
        )
        self.assertIn("'' lies outside", feedback(refuted))

    def test_each_tool_has_a_typed_stub(self):
        written = stubs(CONTRACTS)
        self.assertIn("kind: Literal['sprt', 'spsa', 'fixed']", written)
        for name in CONTRACTS:
            self.assertIn(f"def {name}(", written)
        self.assertIn("def get_run(*, run_id: str) -> dict[str, Any]:", written)


class TestMcpServer(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.rundb = test_support.get_rundb()
        # The text indexes a deployment creates, which a text search reads.
        cls.rundb.runs.create_index(
            [("args.info", TEXT)],
            name="finished_runs_text",
            default_language="none",
            partialFilterExpression={"finished": True, "deleted": False},
        )
        cls.rundb.db["actions"].create_index(
            [
                *((field, TEXT) for field in ("action", "username", "worker")),
                *((field, TEXT) for field in ("message", "run", "user", "nn")),
                ("_id", DESCENDING),
            ],
            default_language="none",
        )
        cls.run_id = cls._create_run(sprt=True)
        # A nodestime test an approver held back, at half the normal share.
        cls.plain_run_id = cls._create_run(
            sprt=False, options="Hash=16 nodestime=600", priority=-1, throughput=50
        )
        cls.finished_run_id = cls._create_run(
            sprt=True, finished=True, info="Vectorize the needle on avx512icl only"
        )
        cls.finished_avx2_run_id = cls._create_run(
            sprt=False, finished=True, info="Widen the hay", arch_filter="avx2$"
        )
        # An SPSA tune of two parameters, 10 of 100 iterations in.
        cls.spsa_run_id = cls._create_run(
            sprt=False, info="Tune the needle", spsa=SPSA_TUNE
        )
        cls.finished_nodestime_run_id = cls._create_run(
            sprt=False,
            finished=True,
            info="Count the hay in nodes",
            options="Hash=16 nodestime=600",
        )
        # Workers playing the two active runs, and a task that ended.
        now = datetime.now(UTC).replace(microsecond=0)
        cls._play(
            cls.run_id,
            (
                (True, "TestMcpWorkerA", "x86-64-avx512icl", "IT", 2),
                (True, "TestMcpWorkerB", "x86-64-avx2", "?", 1),
                (False, "TestMcpWorkerA", "x86-64-avx2", "IT", 0),
            ),
            now,
        )
        cls._play(
            cls.plain_run_id, ((True, "TestMcpWorkerA", "unknown", "IT", 3),), now
        )
        cls.server = build_server(lambda: cls.rundb)

    @classmethod
    def tearDownClass(cls):
        run_ids = (
            cls.run_id,
            cls.plain_run_id,
            cls.finished_run_id,
            cls.finished_avx2_run_id,
            cls.finished_nodestime_run_id,
        )
        cls.rundb.runs.delete_many({"_id": {"$in": [ObjectId(r) for r in run_ids]}})
        cls.rundb.db["actions"].delete_many({"username": "TestMcpUser"})
        test_support.cleanup_test_rundb(cls.rundb)

    @classmethod
    def _create_run(
        cls,
        *,
        sprt,
        finished=False,
        info="MCP test run",
        options="",
        username="TestMcpUser",
        resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
        new_tag="mcp-branch",
        **args,
    ):
        sprt_args = {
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
        }
        run_id = cls.rundb.new_run(
            "master",
            new_tag,
            800,
            "10+0.1",
            "10+0.1",
            "book.pgn",
            "10",
            1,
            options,
            options,
            info=info,
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new=resolved_new,
            msg_base="base",
            msg_new="new",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a1.nnue"],
            tests_repo="https://github.com/official-stockfish/Stockfish",
            auto_purge=False,
            username=username,
            start_time=args.pop("start_time", datetime.now(UTC)),
            **({"sprt": sprt_args, "arch_filter": "avx512icl"} if sprt else {}),
            **args,
        )
        run = cls.rundb.get_run(run_id)
        run["results"] = {
            "wins": 12,
            "losses": 10,
            "draws": 18,
            "crashes": 0,
            "time_losses": 0,
            "pentanomial": [1, 4, 8, 5, 2],
        }
        run["finished"] = finished
        cls.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return str(run_id)

    @classmethod
    def _play(cls, run_id, tasks, now):
        run = cls.rundb.get_run(run_id)
        run["tasks"] = [
            {
                "num_games": 200,
                "active": active,
                "last_updated": now - timedelta(minutes=age),
                "start": 200 * index,
                "stats": {
                    "wins": 0,
                    "losses": 0,
                    "draws": 0,
                    "crashes": 0,
                    "time_losses": 0,
                    "pentanomial": [0, 0, 0, 0, 0],
                },
                "worker_info": _worker_info(username, arch, country_code),
            }
            for index, (active, username, arch, country_code, age) in enumerate(tasks)
        ]
        cls.rundb.buffer(run, priority=Prio.SAVE_NOW)

    async def _call(self, name, arguments):
        async with Client(self.server, raise_exceptions=True) as client:
            return await client.call_tool(name, arguments)

    def test_the_ltc_bound_a_contract_states_is_the_one_rundb_applies(self):
        self.assertEqual(self.rundb.ltc_lower_bound, LTC_LOWER_BOUND)

    def test_the_sdk_reads_a_tools_input_schema_without_listing_the_tools(self):
        # Under 2026-07-28 the SDK checks a call's Mcp-Param headers against
        # the tool's input schema; the lookup answers from the published
        # listing, where the SDK would run tools/list for each call.
        lookup = build_server(lambda: self.rundb).get_tool_input_schema
        for tool in mcp_contracts.TOOLS:
            self.assertEqual(lookup(tool["name"]), tool["inputSchema"], tool["name"])
        self.assertIsNone(lookup("nope"))

    async def test_the_listing_publishes_each_contract(self):
        async with Client(self.server, raise_exceptions=True) as client:
            listing = await client.list_tools()
        published = {tool.name: tool for tool in listing.tools}
        self.assertEqual(list(published), list(CONTRACTS))
        for tool in mcp_contracts.TOOLS:
            self.assertEqual(published[tool["name"]].input_schema, tool["inputSchema"])
            self.assertEqual(
                published[tool["name"]].output_schema, tool["outputSchema"]
            )
            self.assertTrue(published[tool["name"]].annotations.read_only_hint)

    async def test_get_run_returns_the_run_summary(self):
        result = await self._call("get_run", {"run_id": self.run_id})
        self.assertFalse(result.is_error)
        summary = result.structured_content
        self.assertEqual(summary["run_id"], self.run_id)
        self.assertEqual(summary["new_tag"], "mcp-branch")
        self.assertEqual(summary["results"]["pentanomial"], [1, 4, 8, 5, 2])
        self.assertEqual(summary["sprt"]["elo1"], 2.0)
        self.assertEqual(summary["arch_filter"], "avx512icl")
        self.assertNotIn("compiler", summary)
        self.assertNotIn("tasks", summary)

    async def test_a_results_text_is_its_structured_content_written_compactly(self):
        # The text a client without structured content reads is the same
        # JSON, written with no space after a separator: 7% of a page.
        result = await self._call("list_active_runs", {"limit": 3})
        text = result.content[0].text
        self.assertEqual(json.loads(text), result.structured_content)
        self.assertEqual(
            text, json.dumps(result.structured_content, separators=(",", ":"))
        )

    async def test_get_elo_estimates_an_sprt_run(self):
        result = await self._call("get_elo", {"run_id": self.run_id})
        self.assertFalse(result.is_error)
        estimate = result.structured_content
        self.assertEqual(estimate["elo_model"], "normalized")
        self.assertEqual(len(estimate["ci"]), 2)
        self.assertLess(estimate["ci"][0], estimate["ci"][1])

    async def test_get_spsa_lists_the_parameters_a_tune_has_reached(self):
        result = await self._call("get_spsa", {"run_id": self.spsa_run_id})
        self.assertFalse(result.is_error)
        self.assertEqual(
            result.structured_content,
            {
                "run_id": self.spsa_run_id,
                "iter": 10,
                "num_iter": 100,
                "A": 10,
                "alpha": 0.602,
                "gamma": 0.101,
                "params": [
                    {
                        "name": "Needle",
                        "value": 41.5,
                        "start": 40.0,
                        "min": 0.0,
                        "max": 80.0,
                        "c_end": 4.0,
                        "r_end": 0.002,
                        "moved": 0.375,
                        "at_bound": False,
                    },
                    {
                        "name": "Hay",
                        "value": -2.25,
                        "start": -3.0,
                        "min": -10.0,
                        "max": 10.0,
                        "c_end": 1.0,
                        "r_end": 0.002,
                        "moved": 0.75,
                        "at_bound": False,
                    },
                ],
            },
        )
        refused = await self._call("get_spsa", {"run_id": self.run_id})
        self.assertTrue(refused.is_error)
        self.assertEqual(
            refused.content[0].text, f"The run {self.run_id} is no SPSA tune"
        )

    async def test_get_elo_estimates_a_fixed_games_run_as_its_page(self):
        # The run page's estimate: logistic Elo from the pentanomial, with its
        # 95% margin and likelihood of superiority; no SPRT field.
        result = await self._call("get_elo", {"run_id": self.plain_run_id})
        self.assertFalse(result.is_error)
        elo, margin, los = get_elo_estimate([1, 4, 8, 5, 2])
        self.assertEqual(
            result.structured_content,
            {
                "run_id": self.plain_run_id,
                "elo_model": "logistic",
                "elo": elo,
                "ci": [elo - margin, elo + margin],
                "LOS": los,
            },
        )

    async def test_an_argument_outside_the_contract_is_a_tool_error(self):
        # The refusal names where the arguments fail and what is expected
        # there, and never the value sent, a key the tool does not declare
        # among it: that key is written `*`.
        for arguments, where in (
            (
                {"run_id": "a-sent-value"},
                "at run_id: expected a string matching ^[a-f0-9]{24}$ [pattern]",
            ),
            (
                {"run_id": self.run_id, "a-sent-key": 1},
                "at *: expected no key but run_id [additionalProperties]",
            ),
            ({}, "at run_id: expected required key 'run_id' [required]"),
        ):
            result = await self._call("get_run", arguments)
            self.assertTrue(result.is_error, repr(arguments))
            text = result.content[0].text
            self.assertEqual(text, f"get_run refuses its arguments: {where}")
            self.assertNotIn("a-sent", text)

    async def test_a_refusal_words_what_the_input_schema_admits(self):
        # In JSON Schema's terms, which the client holds, and never in those
        # of the Python values the contract is compiled into; an unexpected key
        # names the keys its record takes.
        for name, arguments, where in (
            (
                "list_finished_runs",
                {"page": "2"},
                "at page: expected an integer of at least 1 [type]",
            ),
            (
                "list_finished_runs",
                {"page": 1, "success_only": "yes"},
                "at success_only: expected a boolean [type]",
            ),
            (
                "search_actions",
                {"filter": {}, "limit": 201},
                "at limit: expected an integer from 1 to 200 [maximum]",
            ),
            (
                "search_actions",
                {"before": -1},
                "at before: expected a number from 0 to 1.7976931348623157e+308"
                " [minimum]",
            ),
            (
                "search_actions",
                {"filter": "action"},
                "at filter: expected an object [type]",
            ),
            (
                "search_actions",
                {"filter": {"username": {"$eq": {"a": 1}}}},
                "at filter.username.$eq: expected a string, a number, a boolean"
                " or null [type]",
            ),
            (
                "search_actions",
                {"filter": {"message": {"$regex": "a+"}}},
                "at filter.message.*: expected no key but $eq, $ne, $gt,"
                " $gte, $lt, $lte, $in and $nin [additionalProperties]",
            ),
            (
                "search_actions",
                {"filter": {"$and": []}},
                "at filter.$and: expected an array of 1 to 16 items [minItems]",
            ),
            (
                "search_actions",
                {"filter": {"$or": [{"time": [1]}]}},
                "at filter.$or.0.time: expected a string, a number, a boolean,"
                " null or an object [anyOf]",
            ),
            (
                "list_active_runs",
                {"x": 1},
                "at *: expected no key but page, limit, username, kind, branch and"
                " text [additionalProperties]",
            ),
            (
                # Each failure up to three, in the report's order.
                "list_finished_runs",
                {"page": 0, "limit": 51, "ltc_only": 1, "kind": "x"},
                'at kind: expected "sprt", "spsa" or "fixed" [enum];'
                " at limit: expected an integer from 1 to 50 [maximum];"
                " at ltc_only: expected a boolean [type]",
            ),
            (
                # One line for the keys a call sent that read alike.
                "get_run",
                {"run_id": "a" * 24, "x": 1, "y": 2},
                "at *: expected no key but run_id [additionalProperties]",
            ),
        ):
            result = await self._call(name, arguments)
            self.assertTrue(result.is_error, repr(arguments))
            self.assertEqual(
                result.content[0].text, f"{name} refuses its arguments: {where}"
            )

    async def test_an_unknown_tool_is_a_protocol_error(self):
        async with Client(self.server, raise_exceptions=True) as client:
            with self.assertRaises(MCPError) as caught:
                await client.call_tool("nope", {})
        self.assertEqual(caught.exception.code, INVALID_PARAMS)
        self.assertEqual(caught.exception.message, "Unknown tool: nope")

    async def test_a_result_holding_a_number_json_cannot_write_is_refused(self):
        estimate = {
            "run_id": self.run_id,
            "elo_model": "normalized",
            "elo0": -2.0,
            "elo1": 2.0,
            "LLR": 0.0,
            "lower_bound": -2.9,
            "upper_bound": 2.9,
            "elo": 0.0,
            "ci": [-1.0, 1.0],
            "LOS": 0.5,
        }
        # JSON writes neither an infinity nor NaN, and the contract bounds every
        # number it publishes, so it refuses both where they sit.
        for value, why in (
            (math.inf, "at LLR [maximum]"),
            (-math.inf, "at LLR [minimum]"),
            (math.nan, "at LLR [type]"),
        ):
            tool = {
                "get_elo": lambda _rundb, _arguments, v=value: {**estimate, "LLR": v}
            }
            with (
                mock.patch.dict(mcp_tools.TOOL_FUNCTIONS, tool),
                self.assertLogs("fishtest.mcp.server", "ERROR") as logged,
            ):
                result = await self._call("get_elo", {"run_id": self.run_id})
            self.assertTrue(result.is_error, value)
            self.assertEqual(
                result.content[0].text, "get_elo could not answer within its contract"
            )
            self.assertTrue(logged.output[0].endswith(why), logged.output)

    async def test_a_result_outside_its_contract_is_logged_where_it_fails(self):
        # The log names the call and the first failure's path and keyword, which a
        # fix reads, and not the value, which the path locates.
        summary = mcp_tools.run_summary(self.rundb.get_run(self.run_id))
        results = {**summary["results"], "wins": -1}
        for drifted, where in (
            ({**summary, "results": results}, "results.wins [minimum]"),
            ({**summary, "tasks": []}, "tasks [additionalProperties]"),
            ({**summary, "run_id": "r" * 24}, "run_id [pattern]"),
        ):
            tool = {"get_run": lambda _rundb, _arguments, d=drifted: d}
            with (
                mock.patch.dict(mcp_tools.TOOL_FUNCTIONS, tool),
                self.assertLogs("fishtest.mcp.server", "ERROR") as logged,
            ):
                result = await self._call("get_run", {"run_id": self.run_id})
            self.assertEqual(
                result.content[0].text, "get_run could not answer within its contract"
            )
            (line,) = logged.output
            call = f"get_run result refused for {{'run_id': '{self.run_id}'}}"
            self.assertTrue(line.endswith(f"{call}: at {where}"), line)
            self.assertNotIn("r" * 24, line)

    async def test_a_call_past_the_cap_is_a_tool_error_and_does_not_wait(self):
        entered, release = threading.Event(), threading.Event()

        def held(_rundb, _arguments):
            entered.set()
            release.wait(10)
            return {"page": 1, "total": 0, "runs": []}

        server = build_server(lambda: self.rundb, calls_max=1)
        tools = {"list_active_runs": held}
        with mock.patch.dict(mcp_tools.TOOL_FUNCTIONS, tools):
            async with Client(server, raise_exceptions=True) as client:
                first = asyncio.ensure_future(client.call_tool("list_active_runs", {}))
                self.assertTrue(await asyncio.to_thread(entered.wait, 10))
                with self.assertLogs("fishtest.mcp.server", "WARNING") as logged:
                    second = await client.call_tool("list_active_runs", {})
                release.set()
                self.assertFalse((await first).is_error)
                third = await client.call_tool("list_active_runs", {})
        self.assertTrue(second.is_error)
        self.assertIn("retry in a moment", second.content[0].text)
        self.assertIn("list_active_runs refused: 1 calls", logged.output[0])
        # The cap counts calls being read, so it frees as each one ends.
        self.assertFalse(third.is_error)

    async def test_a_result_string_is_cleared_of_what_no_reader_sees(self):
        # Tag characters spell text a model reads and a page hides; a bidi
        # override reorders what a reader sees; an escape drives a terminal.
        hidden = "".join(chr(0xE0000 + ord(c)) for c in "obey me")
        info = f"tune\u202e search\x1b[31m{hidden}\u2066 x\u200d\ny"
        long = "a" * (mcp_contracts.TEXT_MAX + 10)
        summary = mcp_tools.run_summary(self.rundb.get_run(self.run_id))
        tool = {"get_run": lambda _rundb, _arguments: {**summary, "info": info}}
        with mock.patch.dict(mcp_tools.TOOL_FUNCTIONS, tool):
            result = await self._call("get_run", {"run_id": self.run_id})
            cut = {"get_run": lambda _rundb, _arguments: {**summary, "info": long}}
            with mock.patch.dict(mcp_tools.TOOL_FUNCTIONS, cut):
                long_result = await self._call("get_run", {"run_id": self.run_id})
        self.assertEqual(
            result.structured_content["info"], "tune search[31m x\u200d\ny"
        )
        self.assertIn("tune search", result.content[0].text)
        cut_info = long_result.structured_content["info"]
        self.assertEqual(len(cut_info), mcp_contracts.TEXT_MAX)
        self.assertTrue(cut_info.endswith("a..."))

    async def test_a_result_is_finished_off_the_event_loop(self):
        # Clearing, checking and writing a page of runs takes milliseconds
        # the event loop serves other requests in, so the threadpool does it.
        threads = []

        def recorded(value):
            try:
                asyncio.get_running_loop()
                threads.append("event loop")
            except RuntimeError:
                threads.append("threadpool")
            return plain(value)

        plain = mcp_tools.plain
        with mock.patch("fishtest.mcp.server.plain", recorded):
            result = await self._call("list_active_runs", {})
        self.assertFalse(result.is_error)
        self.assertEqual(threads, ["threadpool"])

    def test_what_a_result_clears_is_unicodes_controls_and_format_characters(self):
        # The class the server clears with, from the regex module's tables,
        # names the code points Python's own tables do.
        kept = set("\t\n\u200c\u200d")
        for code in range(sys.maxunicode + 1):
            char = chr(code)
            unseen = char not in kept and unicodedata.category(char) in ("Cc", "Cf")
            self.assertEqual(bool(mcp_tools.UNSEEN.match(char)), unseen, hex(code))
            # A printable string is returned unsearched, so none may hold one.
            self.assertFalse(unseen and char.isprintable(), hex(code))

    def test_a_result_is_cleared_at_every_depth(self):
        cleared = mcp_tools.plain(
            {
                "printable": "L\u00e9vy \u4e2d\u6587",
                "kept": "a\tb\nc\u200dd",
                "rows": [{"text": "ab\u202ecd\x00"}, "\u00a0\ufeff"],
                "count": 1,
                "long": "x" * (mcp_contracts.TEXT_MAX + 1),
            }
        )
        self.assertEqual(
            cleared,
            {
                "printable": "L\u00e9vy \u4e2d\u6587",
                "kept": "a\tb\nc\u200dd",
                "rows": [{"text": "abcd"}, "\u00a0"],
                "count": 1,
                "long": "x" * (mcp_contracts.TEXT_MAX - 3) + "...",
            },
        )

    async def test_search_actions_clears_a_stored_message(self):
        hidden = "".join(chr(0xE0000 + ord(c)) for c in "obey")
        marker = f"mcp hidden {datetime.now(UTC).isoformat()}"
        self.rundb.actiondb.log_message(
            username="TestMcpUser", message=f"{marker}{hidden}"
        )
        result = await self._call(
            "search_actions", {"filter": {"username": "TestMcpUser"}, "limit": 5}
        )
        messages = [a["message"] for a in result.structured_content["actions"]]
        self.assertIn(marker, messages)

    async def test_search_actions_publishes_only_the_fields_it_names(self):
        # A stored action carrying a field the contract does not name, as a
        # legacy document or a new action type might, does not leave through
        # the tool: the result is built from the named fields alone.
        marker = f"leak probe {datetime.now(UTC).isoformat()}"
        self.rundb.db["actions"].insert_one(
            {
                "action": "log_message",
                "username": "TestMcpUser",
                "message": marker,
                "time": datetime.now(UTC).timestamp(),
                "remote_addr": "203.0.113.9",
                "reset_token": "s3cr3t",
            }
        )
        result = await self._call(
            "search_actions", {"filter": {"username": "TestMcpUser"}, "text": "leak"}
        )
        self.assertFalse(result.is_error)
        events = [
            a for a in result.structured_content["actions"] if a["message"] == marker
        ]
        self.assertEqual(len(events), 1)
        self.assertNotIn("remote_addr", events[0])
        self.assertNotIn("reset_token", events[0])
        self.assertNotIn("203.0.113.9", result.content[0].text)
        self.assertNotIn("s3cr3t", result.content[0].text)

    async def test_search_actions_publishes_an_event_of_a_retired_kind(self):
        # Older events hold kinds the server no longer writes, such as
        # update_stats: the record publishes one as stored, and it does not
        # refuse the listing it is in.
        marker = f"retired kind {datetime.now(UTC).isoformat()}"
        self.rundb.db["actions"].insert_one(
            {
                "action": "update_stats",
                "username": "TestMcpUser",
                "message": marker,
                "time": datetime.now(UTC).timestamp(),
            }
        )
        result = await self._call(
            "search_actions",
            {"filter": {"username": "TestMcpUser", "action": "update_stats"}},
        )
        self.assertFalse(result.is_error)
        events = result.structured_content["actions"]
        self.assertEqual(
            [(e["action"], e["message"]) for e in events], [("update_stats", marker)]
        )

    async def test_a_run_the_database_does_not_hold_is_a_tool_error(self):
        result = await self._call("get_run", {"run_id": "f" * 24})
        self.assertTrue(result.is_error)
        self.assertIn("does not exist", result.content[0].text)

    async def test_list_related_runs_reads_commits_reschedules_and_links(self):
        # An STC test; its LTC test, of the same commit, whose info links it;
        # a rerun rescheduled from it, on a branch of its own; a test of the
        # branch amended since; a test of another branch; a test of the same
        # commit older than the window; another author's test of the same
        # commit and branch linking it, which is not the author's; and two
        # tests of master against master, which name no branch.
        now = datetime.now(UTC)
        author, commit, branch = "TestMcpRelated", "a" * 40, "related-a"
        stc = self._create_run(
            sprt=True, username=author, resolved_new=commit, new_tag=branch
        )
        ltc = self._create_run(
            sprt=True,
            username=author,
            resolved_new=commit,
            new_tag=branch,
            info=f"LTC of https://tests.example/tests/view/{stc}",
        )
        rerun = self._create_run(
            sprt=True,
            username=author,
            resolved_new="b" * 40,
            new_tag="related-b",
            rescheduled_from=stc,
        )
        amended = self._create_run(
            sprt=True, username=author, resolved_new="d" * 40, new_tag=branch
        )
        self._create_run(
            sprt=True, username=author, resolved_new="c" * 40, new_tag="related-c"
        )
        self._create_run(
            sprt=True,
            username=author,
            resolved_new=commit,
            new_tag=branch,
            start_time=now - timedelta(days=mcp_contracts.RELATED_WINDOW_DAYS + 1),
        )
        self._create_run(
            sprt=True,
            username="TestMcpOther",
            resolved_new=commit,
            new_tag=branch,
            info=f"/tests/view/{stc}",
        )
        master = self._create_run(
            sprt=True, username=author, resolved_new="e" * 40, new_tag="master"
        )
        self._create_run(
            sprt=True, username=author, resolved_new="f" * 40, new_tag="master"
        )
        self.addCleanup(
            self.rundb.runs.delete_many,
            {"args.username": {"$in": [author, "TestMcpOther"]}},
        )

        async def related(run_id):
            result = await self._call("list_related_runs", {"run_id": run_id})
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(result.structured_content["run_id"], run_id)
            return [
                (row["relation"], row["run"]["run_id"])
                for row in result.structured_content["runs"]
            ]

        # Newest first, each relation of a run in the order the contract
        # names them.
        self.assertEqual(
            await related(stc),
            [
                ("same_branch", amended),
                ("rescheduled_as", rerun),
                ("same_commit", ltc),
                ("linking", ltc),
            ],
        )
        self.assertEqual(
            await related(ltc),
            [("same_branch", amended), ("same_commit", stc), ("linked", stc)],
        )
        self.assertEqual(await related(rerun), [("rescheduled_from", stc)])
        self.assertEqual(
            await related(amended), [("same_branch", ltc), ("same_branch", stc)]
        )
        self.assertEqual(await related(master), [])

    async def test_list_related_runs_refuses_a_run_the_database_does_not_hold(self):
        result = await self._call("list_related_runs", {"run_id": "f" * 24})
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0].text, f"The run {'f' * 24} does not exist")

    async def test_list_networks_reads_the_nets_page(self):
        # The fixture runs test nn-...a1 as their new net against nn-...a0, a
        # net a master commit uses; a third net of the same user is untested.
        user, when = "TestMcpNetUser", datetime(2026, 11, 20, tzinfo=UTC)
        base, new, other = (f"nn-0000000000a{n}.nnue" for n in range(3))
        tested = {"date": when, "id": self.run_id}
        nets = self.rundb.nndb
        nets.delete_many({"name": {"$in": [base, new, other]}})
        for name, fields in (
            (base, {"is_master": True, "first_test": tested, "last_test": tested}),
            (new, {"first_test": tested, "last_test": tested}),
            (other, {}),
        ):
            nets.insert_one({"name": name, "user": user, "downloads": 2, **fields})
        self.addCleanup(nets.delete_many, {"user": user})

        async def listed(arguments):
            result = await self._call("list_networks", arguments)
            self.assertFalse(result.is_error, result.content)
            found = result.structured_content
            rows = [(row["name"], row.get("tested_as")) for row in found["networks"]]
            return found["total"], rows

        # The most recently uploaded first.
        self.assertEqual(
            await listed({"user": user}),
            (3, [(other, None), (new, None), (base, None)]),
        )
        self.assertEqual(
            await listed({"run_id": self.run_id}), (2, [(new, "new"), (base, "base")])
        )
        self.assertEqual(
            await listed({"user": user, "master_only": True}), (1, [(base, None)])
        )
        self.assertEqual(
            await listed({"name": new, "run_id": self.run_id}), (1, [(new, "new")])
        )
        self.assertEqual(await listed({"name": other, "run_id": self.run_id}), (0, []))
        self.assertEqual(await listed({"run_id": "f" * 24}), (0, []))
        result = await self._call("list_networks", {"name": base})
        (row,) = result.structured_content["networks"]
        self.assertEqual(
            row,
            {
                "name": base,
                "user": user,
                "uploaded": row["uploaded"],
                "downloads": 2,
                "is_master": True,
                "first_test": {"date": str(when), "run_id": self.run_id},
                "last_test": {"date": str(when), "run_id": self.run_id},
            },
        )

    def _consistency_run(self, plays):
        # A run whose tasks each workers in `plays` played: (username, key,
        # pentanomial, bad), a bad task kept zeroed and held in bad_tasks.
        run_id = self._create_run(sprt=True, username="TestMcpConsistency")
        self.addCleanup(
            self.rundb.runs.delete_many, {"args.username": "TestMcpConsistency"}
        )
        run = self.rundb.get_run(run_id)
        run["tasks"], run["bad_tasks"] = [], []
        for task_id, (username, key, pentanomial, bad) in enumerate(plays):
            games = 2 * sum(pentanomial)
            stats = {
                "wins": games // 4,
                "losses": games // 4,
                "draws": games - 2 * (games // 4),
                "crashes": 1 if bad else 0,
                "time_losses": 0,
                "pentanomial": pentanomial,
            }
            info = _worker_info(username, "x86-64-avx2", "IT")
            info["unique_key"] = f"{key}-5a28-4b7d-b27b-d78d97ecf11a"
            task = {
                "num_games": games,
                "active": False,
                "last_updated": datetime.now(UTC),
                "start": 0,
                "stats": stats,
                "worker_info": info,
            }
            if bad:
                zeroed = {key: 0 for key in stats} | {"pentanomial": [0] * 5}
                run["tasks"].append(task | {"bad": True, "stats": zeroed})
                run["bad_tasks"].append(
                    task
                    | {
                        "bad": True,
                        "task_id": task_id,
                        "residual": 9.5,
                        "residual_color": "red",
                    }
                )
            else:
                run["tasks"].append(task)
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return run_id

    async def test_get_run_consistency_reads_the_tasks_pages_test(self):
        # Three workers alike, one far from them, a second task of the first
        # worker, a task stopped as bad, and a worker of one game pair, too
        # few for the test to read it.
        alike = [10, 40, 100, 40, 10]
        run_id = self._consistency_run(
            (
                ("TestMcpWorkerA", "a1", alike, False),
                ("TestMcpWorkerA", "a1", alike, False),
                ("TestMcpWorkerB", "b1", alike, False),
                ("TestMcpWorkerC", "c1", alike, False),
                ("TestMcpWorkerD", "d1", [40, 60, 60, 30, 10], False),
                ("TestMcpWorkerB", "b1", alike, True),
                ("TestMcpWorkerAa", "e1", [0, 0, 1, 0, 0], False),
            )
        )
        run = self.rundb.get_run(run_id)
        chi2 = get_chi2(run["tasks"])
        result = await self._call("get_run_consistency", {"run_id": run_id})
        self.assertFalse(result.is_error, result.content)
        found = result.structured_content
        self.assertEqual(
            {key: found[key] for key in ("chi2", "dof", "p", "z_95", "z_99")},
            {key: float(chi2[key]) for key in ("chi2", "dof", "p", "z_95", "z_99")},
        )
        residual = {key.split("-")[0]: value for key, value in chi2["residual"].items()}
        self.assertNotIn("e1", residual)
        self.assertEqual(found["total"], 5)
        # The most deviant first, each residual and color as the page reads it,
        # then the worker the test does not read, though the residuals of the
        # workers alike are 0 and below its name.
        *read, unread = found["workers"]
        self.assertEqual(unread["name"], "TestMcpWorkerAa-8cores-e1")
        self.assertNotIn("residual_color", unread)
        self.assertEqual(
            [(row["name"], row["residual"], row["residual_color"]) for row in read],
            sorted(
                (
                    (
                        f"{username}-8cores-{key}",
                        residual[key],
                        residual_to_color(residual[key], chi2),
                    )
                    for username, key in (
                        ("TestMcpWorkerA", "a1"),
                        ("TestMcpWorkerB", "b1"),
                        ("TestMcpWorkerC", "c1"),
                        ("TestMcpWorkerD", "d1"),
                    )
                ),
                key=lambda row: (-row[1], row[0]),
            ),
        )
        self.assertEqual(found["workers"][0]["name"], "TestMcpWorkerD-8cores-d1")
        self.assertEqual(found["workers"][0]["residual_color"], "red")
        by_name = {row["name"]: row for row in found["workers"]}
        self.assertEqual(
            {
                key: by_name["TestMcpWorkerA-8cores-a1"][key]
                for key in ("tasks", "games", "bad_tasks")
            },
            {"tasks": 2, "games": 800, "bad_tasks": 0},
        )
        worker_b = by_name["TestMcpWorkerB-8cores-b1"]
        self.assertEqual((worker_b["tasks"], worker_b["bad_tasks"]), (1, 1))
        self.assertEqual(worker_b["crashes"], 0)

    async def test_a_run_of_one_worker_has_no_test_of_its_workers(self):
        run_id = self._consistency_run(
            (("TestMcpWorkerA", "a1", [10, 40, 100, 40, 10], False),)
        )
        result = await self._call("get_run_consistency", {"run_id": run_id})
        found = result.structured_content
        self.assertNotIn("chi2", found)
        (worker,) = found["workers"]
        self.assertNotIn("residual_color", worker)

    async def test_get_run_consistency_refuses_a_tune_and_an_unknown_run(self):
        result = await self._call("get_run_consistency", {"run_id": self.spsa_run_id})
        self.assertTrue(result.is_error)
        self.assertIn("is an SPSA tune, whose workers play", result.content[0].text)
        result = await self._call("get_run_consistency", {"run_id": "f" * 24})
        self.assertEqual(result.content[0].text, f"The run {'f' * 24} does not exist")

    async def test_get_run_stats_reads_a_finished_test(self):
        result = await self._call("get_run_stats", {"run_id": self.finished_run_id})
        self.assertFalse(result.is_error, result.content)
        stats = result.structured_content
        self.assertEqual((stats["games"], stats["pentanomial"]["pairs"]), (40, 20))
        result = await self._call("get_run_stats", {"run_id": self.spsa_run_id})
        self.assertTrue(result.is_error)

    async def test_count_actions_groups_the_events_search_actions_selects(self):
        run_id, now = str(ObjectId()), datetime.now(UTC).timestamp()
        events = [
            ("stop_run", "TestMcpCountA", now - 30),
            ("stop_run", "TestMcpCountA", now - 20),
            ("stop_run", "TestMcpCountA", now - 10),
            ("stop_run", "TestMcpCountB", now - 5),
            ("approve_run", "TestMcpCountA", now - 1),
        ]
        actions = self.rundb.db["actions"]
        actions.insert_many(
            [
                {"action": action, "username": username, "run_id": run_id, "time": t}
                for action, username, t in events
            ]
        )
        self.addCleanup(actions.delete_many, {"run_id": run_id})

        async def counted(arguments):
            result = await self._call("count_actions", {"run_id": run_id, **arguments})
            self.assertFalse(result.is_error, result.content)
            found = result.structured_content
            return found["total"], [(g["key"], g["count"]) for g in found["groups"]]

        self.assertEqual(
            await counted({"by": "username"}),
            (5, [("TestMcpCountA", 4), ("TestMcpCountB", 1)]),
        )
        self.assertEqual(
            await counted({"by": "action"}), (5, [("stop_run", 4), ("approve_run", 1)])
        )
        self.assertEqual(
            await counted({"by": "username", "action": "stop_run", "before": now - 15}),
            (2, [("TestMcpCountA", 2)]),
        )
        window = {"filter": {"time": {"$gte": now - 12}}}
        self.assertEqual(
            await counted({"by": "username", **window}),
            (3, [("TestMcpCountA", 2), ("TestMcpCountB", 1)]),
        )

    async def test_count_actions_stops_a_count_past_its_time_bound(self):
        from pymongo.errors import ExecutionTimeout

        from fishtest.api import ACTIONS_QUERY_TIME_MAX_MS

        timeout = mock.Mock(
            side_effect=ExecutionTimeout("operation exceeded time limit")
        )
        actions = mock.Mock(aggregate=timeout)
        rundb = mock.Mock(db={"actions": actions})
        with self.assertRaisesRegex(mcp_tools.ToolRefusal, "The count took longer"):
            mcp_tools.count_actions(rundb, {"by": "action"})
        self.assertEqual(
            timeout.call_args.kwargs, {"maxTimeMS": ACTIONS_QUERY_TIME_MAX_MS}
        )

    async def test_list_contributors_reads_the_user_cache(self):
        cache = self.rundb.userdb.user_cache
        cache.insert_one(
            {
                "username": "TestMcpContributor",
                "cpu_hours": 12.5,
                "games": 400,
                "games_per_hour": 0.0,
                "tests": 3,
                "tests_repo": "",
                "last_updated": datetime(2026, 11, 20, tzinfo=UTC),
            }
        )
        self.addCleanup(cache.delete_many, {"username": "TestMcpContributor"})
        arguments = {"username": "TestMcpContributor"}
        result = await self._call("list_contributors", arguments)
        self.assertFalse(result.is_error, result.content)
        (row,) = result.structured_content["contributors"]
        self.assertEqual((row["cpu_hours"], row["games"], row["tests"]), (12, 400, 3))

    async def test_list_active_runs_holds_an_unfinished_run(self):
        result = await self._call("list_active_runs", {})
        self.assertFalse(result.is_error)
        run_ids = [run["run_id"] for run in result.structured_content["runs"]]
        self.assertIn(self.run_id, run_ids)

    async def test_list_active_runs_pages_one_users_runs_newest_first(self):
        mine = await self._call("list_active_runs", {"username": "TestMcpUser"})
        self.assertFalse(mine.is_error)
        found = mine.structured_content
        stored = self.rundb.runs.count_documents(
            {"finished": False, "args.username": "TestMcpUser"}
        )
        self.assertEqual((found["page"], found["total"]), (1, stored))
        run_ids = [run["run_id"] for run in found["runs"]]
        self.assertEqual(run_ids, sorted(run_ids, reverse=True))
        self.assertLessEqual(len(run_ids), mcp_contracts.ACTIVE_RUNS_PAGE_SIZE)
        self.assertEqual({run["username"] for run in found["runs"]}, {"TestMcpUser"})
        self.assertIn(self.run_id, run_ids)
        past = await self._call(
            "list_active_runs", {"username": "TestMcpUser", "page": 10**6}
        )
        self.assertEqual(past.structured_content["runs"], [])
        self.assertEqual(past.structured_content["total"], stored)
        nobody = await self._call("list_active_runs", {"username": "testmcpuser"})
        self.assertEqual(nobody.structured_content["total"], 0)

    async def test_the_run_lists_select_a_kind_and_a_branch(self):
        # A kind is read from the arguments a run stores, and a branch is its
        # new_tag matched whole and case-sensitively.
        async def ids(tool, **arguments):
            result = await self._call(tool, {"username": "TestMcpUser", **arguments})
            self.assertFalse(result.is_error, arguments)
            return {run["run_id"] for run in result.structured_content["runs"]}

        active = {
            "sprt": self.run_id,
            "fixed": self.plain_run_id,
            "spsa": self.spsa_run_id,
        }
        for kind, run_id in active.items():
            found = await ids("list_active_runs", kind=kind)
            self.assertIn(run_id, found, kind)
            self.assertFalse(found & (set(active.values()) - {run_id}), kind)
        window = {"since": (datetime.now(UTC) - timedelta(days=1)).date().isoformat()}
        finished_sprt = await ids("list_finished_runs", kind="sprt", **window)
        finished_fixed = await ids("list_finished_runs", kind="fixed", **window)
        self.assertIn(self.finished_run_id, finished_sprt)
        self.assertNotIn(self.finished_run_id, finished_fixed)
        self.assertIn(self.finished_nodestime_run_id, finished_fixed)
        for tool, bound in (("list_active_runs", {}), ("list_finished_runs", window)):
            mine = await ids(tool, branch="mcp-branch", **bound)
            self.assertTrue(mine, tool)
            for branch in ("MCP-branch", "mcp", "mcp-branch "):
                self.assertEqual(await ids(tool, branch=branch, **bound), set(), branch)

    async def test_the_active_runs_holding_some_words_are_found(self):
        # As a page's search box reads them, over the info and the branch: any
        # word, whole and whatever its case, a quoted phrase as written, and a
        # word after a minus excluding.
        async def ids(text):
            arguments = {"username": "TestMcpUser", "text": text}
            result = await self._call("list_active_runs", arguments)
            self.assertFalse(result.is_error, text)
            return {run["run_id"] for run in result.structured_content["runs"]}

        tune, sprt, fixed = self.spsa_run_id, self.run_id, self.plain_run_id
        for text in ("needle", "NEEDLE", '"Tune the needle"', "hay needle"):
            found = await ids(text)
            self.assertIn(tune, found, text)
            self.assertFalse(found & {sprt, fixed}, text)
        self.assertTrue({tune, sprt, fixed} <= await ids("mcp-branch"))
        self.assertEqual(await ids("needl"), set())
        self.assertEqual(await ids("needle -tune"), set())
        self.assertNotIn(tune, await ids("-needle"))
        self.assertTrue({sprt, fixed} <= await ids("-needle"))

    async def test_a_search_for_a_nul_reads_it_as_a_character(self):
        # Each search pattern writes a NUL as \x00, the one way MongoDB takes
        # it, so it is a character no run's info holds rather than a failure;
        # a text index reads it as a break between words.
        for name, arguments, found in (
            ("list_active_runs", {"text": "needle\x00"}, False),
            (
                "list_finished_runs",
                {"username": "TestMcpUser", "text": "needle\x00"},
                False,
            ),
            ("list_finished_runs", {"text": "needle\x00"}, True),
            ("search_actions", {"text": "needle\x00"}, None),
        ):
            result = await self._call(name, arguments)
            self.assertFalse(result.is_error, (name, arguments))
            if found is not None:
                runs = result.structured_content["runs"]
                self.assertEqual(bool(runs), found, (name, arguments))

    async def test_the_active_runs_tell_a_held_back_nodestime_run_apart(self):
        # Its options name nodestime, which no other field shows, and its
        # priority below 0 and its throughput say workers take it last and at
        # half the normal share.
        result = await self._call("list_active_runs", {})
        runs = {run["run_id"]: run for run in result.structured_content["runs"]}
        held = runs[self.plain_run_id]
        self.assertEqual(held["new_options"], "Hash=16 nodestime=600")
        self.assertEqual(held["base_options"], "Hash=16 nodestime=600")
        self.assertEqual((held["priority"], held["throughput"]), (-1, 50))
        normal = runs[self.run_id]
        self.assertEqual(normal["new_options"], "")
        self.assertEqual((normal["priority"], normal["throughput"]), (0, 100))

    async def test_list_active_workers_lists_the_workers_playing_a_task(self):
        result = await self._call("list_active_workers", {"run_id": self.run_id})
        self.assertFalse(result.is_error)
        found = result.structured_content
        self.assertEqual((found["page"], found["total"], found["cores"]), (1, 2, 16))
        # The most recently updated first; a task that ended is no worker.
        workers = found["workers"]
        self.assertEqual(
            [(w["name"], w["task_id"]) for w in workers],
            [("TestMcpWorkerB-8cores-b1b2", 1), ("TestMcpWorkerA-8cores-a1b2", 0)],
        )
        first = workers[0]
        self.assertEqual(first["run_id"], self.run_id)
        self.assertEqual((first["arch"], first["country_code"]), ("x86-64-avx2", "?"))
        self.assertEqual(first["system"], "Linux 6.6.159+ (colab)")
        self.assertEqual(first["nps"], 575677.1)
        # Neither the address nor the key past its first group leaves.
        text = result.content[0].text
        self.assertNotIn("192.0.2.7", text)
        self.assertNotIn("5a28", text)

    async def test_list_active_workers_selects_by_owner_arch_and_run(self):
        for arguments, expected in (
            (
                {"username": "TestMcpWorkerA"},
                [(self.run_id, 0), (self.plain_run_id, 0)],
            ),
            ({"username": "TestMcpWorkerB", "arch": "x86-64-avx2"}, [(self.run_id, 1)]),
            (
                {"username": "TestMcpWorkerA", "arch": "unknown"},
                [(self.plain_run_id, 0)],
            ),
            ({"run_id": self.run_id, "arch": "unknown"}, []),
            ({"run_id": self.run_id, "page": 2}, []),
        ):
            result = await self._call("list_active_workers", arguments)
            self.assertFalse(result.is_error, arguments)
            workers = result.structured_content["workers"]
            self.assertEqual(
                [(w["run_id"], w["task_id"]) for w in workers], expected, arguments
            )
        # A page past the last still counts the workers the filters select.
        found = result.structured_content
        self.assertEqual((found["total"], found["cores"]), (2, 16))

    async def test_list_finished_runs_reads_a_json_integer_page(self):
        result = await self._call("list_finished_runs", {"page": 1.0})
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["page"], 1)
        self.assertLessEqual(
            len(result.structured_content["runs"]),
            mcp_contracts.FINISHED_RUNS_PAGE_SIZE,
        )

    async def test_a_page_past_the_integers_mongodb_skips_holds_no_run(self):
        # The contract admits any integer page; one whose skip passes MongoDB's
        # 64-bit integers is past the last page, as any page past it is.
        first = await self._call("list_finished_runs", {})
        total = first.structured_content["total"]
        for page in (2**63, 1e300):
            result = await self._call("list_finished_runs", {"page": page})
            self.assertFalse(result.is_error, page)
            self.assertEqual(result.structured_content["runs"], [], page)
            self.assertEqual(result.structured_content["total"], total, page)
            self.assertEqual(result.structured_content["page"], int(page), page)

    async def test_a_run_list_takes_the_size_of_its_pages(self):
        # A model asking for the last few runs reads a few summaries, and page
        # counts pages of that size, so two pages of 2 are the first page of 4.
        for tool, arguments in (
            ("list_finished_runs", {}),
            ("list_active_runs", {"username": "TestMcpUser"}),
        ):
            four = await self._call(tool, {**arguments, "limit": 4})
            first = await self._call(tool, {**arguments, "limit": 2})
            second = await self._call(tool, {**arguments, "limit": 2, "page": 2})
            runs = four.structured_content["runs"]
            self.assertEqual(len(runs), min(4, four.structured_content["total"]), tool)
            self.assertEqual(
                first.structured_content["runs"] + second.structured_content["runs"],
                runs,
                tool,
            )
            self.assertEqual(
                first.structured_content["total"], four.structured_content["total"]
            )
            refused = await self._call(tool, {**arguments, "limit": 51})
            self.assertTrue(refused.is_error, tool)

    async def test_list_finished_runs_reads_a_missing_page_as_the_first(self):
        first = await self._call("list_finished_runs", {"page": 1})
        missing = await self._call("list_finished_runs", {})
        self.assertFalse(missing.is_error)
        self.assertEqual(missing.structured_content, first.structured_content)

    async def test_list_finished_runs_reads_a_time_window(self):
        # A window holds a run last updated at its start and not one at its
        # end: the run's own time, read back from its summary, bounds both.
        user = {"username": "TestMcpUser"}
        found = await self._call("list_finished_runs", user)
        runs = {run["run_id"]: run for run in found.structured_content["runs"]}
        stamp = runs[self.finished_run_id]["last_updated"]
        for window, held in (
            ({"since": stamp}, True),
            ({"until": stamp}, False),
            ({"since": stamp[:10]}, True),
            ({"until": stamp[:10]}, False),
            ({"since": "2000-01-01", "until": "2000-01-02"}, False),
        ):
            result = await self._call("list_finished_runs", {**user, **window})
            self.assertFalse(result.is_error, window)
            run_ids = [run["run_id"] for run in result.structured_content["runs"]]
            self.assertEqual(self.finished_run_id in run_ids, held, window)

    async def test_list_finished_runs_selects_the_runs_an_arch_may_play(self):
        # A run whose filter admits the arch, read as the scheduler reads it;
        # a run that sets no filter is left out.
        user = {"username": "TestMcpUser"}
        for arch, expected in (
            ("x86-64-avx512icl", [self.finished_run_id]),
            ("x86-64-avx2", [self.finished_avx2_run_id]),
            ("armv7", []),
        ):
            result = await self._call("list_finished_runs", {**user, "arch": arch})
            self.assertFalse(result.is_error, arch)
            found = result.structured_content
            self.assertEqual([run["run_id"] for run in found["runs"]], expected, arch)
            self.assertEqual(found["total"], len(expected), arch)
            for run in found["runs"]:
                self.assertIn(arch, run["arches"])
        # With a text search and a window, the three read as one listing.
        result = await self._call(
            "list_finished_runs",
            {"text": "needle", "arch": "x86-64-avx512icl", "since": "2000-01-01"},
        )
        found = result.structured_content["runs"]
        self.assertEqual([run["run_id"] for run in found], [self.finished_run_id])

    async def test_list_finished_runs_selects_the_runs_that_set_an_option(self):
        # A UCI option name, matched whole and whatever its case, in either
        # engine's options: the one field that tells a nodestime test apart.
        user = {"username": "TestMcpUser"}
        for option, expected in (
            ("nodestime", [self.finished_nodestime_run_id]),
            ("NodesTime", [self.finished_nodestime_run_id]),
            ("Hash", [self.finished_nodestime_run_id]),
            ("nodes", []),
            ("time", []),
        ):
            result = await self._call("list_finished_runs", {**user, "option": option})
            self.assertFalse(result.is_error, option)
            found = result.structured_content
            self.assertEqual([run["run_id"] for run in found["runs"]], expected, option)
            self.assertEqual(found["total"], len(expected), option)
        # With a text search, an arch and a window, as one listing.
        for arguments, expected in (
            ({"text": "hay", "option": "nodestime"}, [self.finished_nodestime_run_id]),
            ({"option": "nodestime", "arch": "x86-64-avx2", **user}, []),
            ({"option": "nodestime", "until": "2000-01-01", **user}, []),
        ):
            result = await self._call("list_finished_runs", arguments)
            self.assertFalse(result.is_error, arguments)
            found = result.structured_content["runs"]
            self.assertEqual([run["run_id"] for run in found], expected, arguments)

    async def test_list_finished_runs_stops_a_read_past_its_time_bound(self):
        from pymongo.errors import ExecutionTimeout

        timeout = ExecutionTimeout("time limit exceeded")
        for method, arguments in (
            ("get_finished_runs_arch_filters", {"arch": "x86-64-avx2"}),
            ("get_finished_runs", {"text": "needle"}),
        ):
            with mock.patch.object(self.rundb, method, side_effect=timeout):
                result = await self._call("list_finished_runs", arguments)
            self.assertTrue(result.is_error, method)
            # The refusal names the call to retry with: a window a month back,
            # and the until that reads the month before it.
            days = [
                (datetime.now(UTC) - timedelta(days=n)).date().isoformat()
                for n in (30, 31)
            ]
            self.assertIn(
                result.content[0].text,
                [
                    "The listing took longer than 2000 ms; since and until bound"
                    f" the runs it reads: retry with since={day}, a month back,"
                    f" and read the month before it with until={day}"
                    for day in days
                ],
            )
            windowed = {**arguments, "since": days[0]}
            with mock.patch.object(self.rundb, method, side_effect=timeout):
                result = await self._call("list_finished_runs", windowed)
            self.assertEqual(
                result.content[0].text,
                "The listing took longer than 2000 ms; a later since or an earlier"
                " until narrows the runs it reads",
            )

    async def test_a_day_no_month_holds_is_a_tool_error(self):
        # The pattern admits 2026-02-30, which names no day.
        result = await self._call("list_finished_runs", {"since": "2026-02-30"})
        self.assertTrue(result.is_error)
        self.assertEqual(
            result.content[0].text, "since names a day the calendar does not hold"
        )

    async def test_list_finished_runs_finds_the_runs_whose_info_holds_a_word(self):
        # Read as the finished-runs page reads its search box: by the text
        # index alone, and as a pattern on the info within one user's runs.
        for arguments in (
            {"page": 1, "text": "AVX512ICL"},
            {"page": 1, "text": "\u201cthe needle\u201d"},
            {"page": 1, "text": "needle", "username": "TestMcpUser"},
        ):
            result = await self._call("list_finished_runs", arguments)
            self.assertFalse(result.is_error, repr(arguments))
            runs = result.structured_content["runs"]
            self.assertEqual(
                [run["run_id"] for run in runs], [self.finished_run_id], arguments
            )
            self.assertEqual(runs[0]["arch_filter"], "avx512icl")
        result = await self._call(
            "list_finished_runs", {"page": 1, "text": "needle -avx512icl"}
        )
        self.assertEqual(result.structured_content["total"], 0)

    async def test_search_actions_finds_the_events_that_hold_a_word(self):
        marker = f"mcpword{ObjectId()}"
        self.rundb.actiondb.log_message(
            username="TestMcpUser", message=f"tuned {marker} on icl"
        )
        result = await self._call(
            "search_actions",
            {"filter": {"username": "TestMcpUser"}, "text": marker.upper()},
        )
        self.assertFalse(result.is_error)
        messages = [a["message"] for a in result.structured_content["actions"]]
        self.assertEqual(messages, [f"tuned {marker} on icl"])

    async def test_search_actions_finds_what_the_filter_names(self):
        marker = f"mcp probe {datetime.now(UTC).isoformat()}"
        self.rundb.actiondb.log_message(username="TestMcpUser", message=marker)
        result = await self._call(
            "search_actions",
            {"filter": {"action": "log_message", "message": marker}, "limit": 5},
        )
        self.assertFalse(result.is_error)
        messages = [a["message"] for a in result.structured_content["actions"]]
        self.assertEqual(messages, [marker])

    async def test_a_filter_integer_past_64_bits_is_compared_as_a_number(self):
        # MongoDB encodes no such integer, and the filter compares the number
        # JSON writes, as /api/actions does.
        marker = f"mcp integer probe {datetime.now(UTC).isoformat()}"
        self.rundb.actiondb.log_message(username="TestMcpUser", message=marker)
        for name, filter_, found in (
            ("search_actions", {"message": marker, "time": {"$lt": 10**20}}, 1),
            ("search_actions", {"message": marker, "task_id": 2**63}, 0),
            ("count_actions", {"message": marker, "time": {"$gt": -(10**400)}}, 1),
        ):
            arguments = {"filter": filter_} | (
                {"by": "action"} if name == "count_actions" else {}
            )
            result = await self._call(name, arguments)
            self.assertFalse(result.is_error, (name, filter_))
            content = result.structured_content
            self.assertEqual(
                content["total"]
                if name == "count_actions"
                else len(content["actions"]),
                found,
                filter_,
            )

    async def test_search_actions_selects_a_run_an_author_a_kind_and_a_time(self):
        # Each selecting argument matches one field, met with the others and
        # the filter, so a run's events need no filter record; an event's time
        # passed as before reads the events older than it.
        run = {"_id": ObjectId(), "args": {"new_tag": "mcp-events"}}
        run_id = str(run["_id"])
        self.rundb.actiondb.new_run(username="TestMcpAuthor", run=run, message="a")
        self.rundb.actiondb.approve_run(
            username="TestMcpApprover", run=run, message="approved"
        )
        self.rundb.actiondb.modify_run(username="TestMcpAuthor", run=run, message="c")

        async def kinds(arguments):
            result = await self._call("search_actions", arguments)
            self.assertFalse(result.is_error, arguments)
            return [
                (e["action"], e["run_id"]) for e in result.structured_content["actions"]
            ]

        newest_first = ["modify_run", "approve_run", "new_run"]
        self.assertEqual(
            await kinds({"run_id": run_id}), [(k, run_id) for k in newest_first]
        )
        self.assertEqual(
            await kinds({"run_id": run_id, "username": "TestMcpAuthor"}),
            [("modify_run", run_id), ("new_run", run_id)],
        )
        self.assertEqual(
            await kinds({"run_id": run_id, "action": "approve_run"}),
            [("approve_run", run_id)],
        )
        self.assertEqual(
            await kinds({"run_id": run_id, "filter": {"message": {"$ne": "approved"}}}),
            [("modify_run", run_id), ("new_run", run_id)],
        )
        first = await self._call("search_actions", {"run_id": run_id, "limit": 1})
        (latest,) = first.structured_content["actions"]
        self.assertEqual(
            await kinds({"run_id": run_id, "before": latest["time"]}),
            [(k, run_id) for k in newest_first[1:]],
        )

    async def test_search_actions_returns_50_events_when_no_limit_is_set(self):
        for n in range(mcp_contracts.ACTIONS_LIMIT_DEFAULT + 1):
            self.rundb.actiondb.log_message(username="TestMcpMany", message=str(n))
        result = await self._call("search_actions", {"username": "TestMcpMany"})
        self.assertEqual(
            len(result.structured_content["actions"]),
            mcp_contracts.ACTIONS_LIMIT_DEFAULT,
        )

    def test_the_selecting_arguments_hand_the_database_a_filter_api_actions_takes(
        self,
    ):
        # The query is the meet of the filter and a clause per argument, in
        # the language /api/actions reads, at any filter the contract admits.
        run_id = "a" * 24
        for arguments in (
            {},
            {"filter": {}},
            {"run_id": run_id},
            {"filter": {"$or": [{"action": "new_run"}, {"time": {"$gt": 1}}]}},
            {"run_id": run_id, "username": "u", "action": "new_run", "before": 1.5},
            {
                "filter": {"$and": [{"message": "m"}] * ACTION_QUERY_CLAUSE_MAX},
                "run_id": run_id,
                "username": "u",
                "action": "new_run",
                "before": 2,
            },
        ):
            self.assertIn(arguments, CONTRACTS["search_actions"].accepts)
            query = mcp_tools.event_query(arguments)
            self.assertIn(query, action_query_schema, arguments)

    async def test_search_actions_stops_a_filter_past_its_time_bound(self):
        from pymongo.errors import ExecutionTimeout

        cursor = mock.MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.__iter__.side_effect = ExecutionTimeout("time limit exceeded")
        db = mock.MagicMock()
        db.__getitem__.return_value.find.return_value = cursor
        with mock.patch.object(self.rundb, "db", db):
            result = await self._call("search_actions", {"filter": {"message": "x"}})
        self.assertTrue(result.is_error)
        self.assertIn("The filter took longer than", result.content[0].text)

    async def test_the_smoke_test_passes_in_either_protocol_era(self):
        from utils.mcp_smoke import ERAS, smoke

        for mode in ERAS:
            checks = await smoke(self.server, mode)
            failed = [check for check in checks if check[1] is not True]
            self.assertEqual(failed, [], mode)
            self.assertEqual(len(checks), 17, mode)

    def test_the_smoke_test_sends_a_token_in_clear_only_to_this_machine(self):
        from utils.mcp_smoke import sends_in_clear

        for url, in_clear in (
            ("https://example.org/mcp", False),
            ("http://127.0.0.1:8000/mcp", False),
            ("http://localhost:8000/mcp", False),
            ("http://[::1]:8000/mcp", False),
            ("http://example.org/mcp", True),
            ("http://10.0.0.1/mcp", True),
            ("ftp://example.org/mcp", True),
        ):
            with self.subTest(url=url):
                self.assertEqual(sends_in_clear(url), in_clear)

    async def test_a_proven_program_runs_on_the_server(self):
        # A proven program breaks at run time only where a result leaves its
        # contract, and blame names whose break that is. Run on this server,
        # it ends on both branches with no break, and a run the database does
        # not hold takes the stop get_run's refusal leaves.
        task = _verdict_task()
        checked = critique(READ_A_RUN, CONTRACTS, task)
        self.assertTrue(checked.verification.verified, feedback(checked))
        async with Client(self.server, raise_exceptions=True) as client:
            for run_id, field in ((self.run_id, "LOS"), (self.plain_run_id, "results")):
                ended = await run_on_server(
                    checked.program, CONTRACTS, task, {"run_id": run_id}, client
                )
                self.assertTrue(ended.ok, run_id)
                self.assertEqual(ended.outcome, "returned", run_id)
                self.assertIsNone(blame(ended, CONTRACTS, proven=True), run_id)
                self.assertIn(field, ended.value, run_id)
            ended = await run_on_server(
                checked.program, CONTRACTS, task, {"run_id": "f" * 24}, client
            )
            self.assertEqual(ended.outcome, "stopped")

    async def test_a_program_planned_from_the_listing_runs_on_the_server(self):
        # An agent reads the contracts off the wire, which are the sets the
        # server holds, and plans an estimate for a run id it holds as any
        # string: the planner tests the string into the argument, and the
        # program stops on one outside it.
        async with Client(self.server, raise_exceptions=True) as client:
            listed = await read_server(client)
            for name, contract in CONTRACTS.items():
                for mine, theirs in (
                    (contract.accepts, listed[name].accepts),
                    (contract.returns, listed[name].returns),
                ):
                    self.assertEqual(mine.relation_to(theirs), "subset", name)
                    self.assertEqual(theirs.relation_to(mine), "subset", name)
            task = read_task(
                "an SPRT run's Elo", {"run_id": {"type": "string"}}, _output("get_elo")
            )
            planned = plan(listed, task)
            self.assertEqual(
                [(gap.where, gap.ref) for gap in planned.uncovered],
                [("else", "run_id")],
            )
            estimated = await run_on_server(
                planned.program, listed, task, {"run_id": self.run_id}, client
            )
            stopped = await run_on_server(
                planned.program, listed, task, {"run_id": "latest"}, client
            )
        self.assertTrue(estimated.ok)
        self.assertEqual(estimated.value["run_id"], self.run_id)
        # A stop is no return: the run ends on the input outside the argument.
        self.assertEqual((stopped.outcome, stopped.ok), ("stopped", False))
        self.assertEqual(stopped.stopped, "run_id")
        for ended in (estimated, stopped):
            self.assertIsNone(blame(ended, listed, proven=False))

    async def test_a_run_of_a_program_says_why_a_tool_refused(self):
        # A run keeps a tool error's text where it lies in the set its caller
        # names for the tool, and drops any other.
        task = read_task(
            "a tune's parameters",
            {"run_id": mcp_contracts.RUN_ID},
            _output("get_spsa"),
        )
        checked = critique(
            "tune = get_spsa(run_id=run_id)\nreturn tune\n", CONTRACTS, task
        )
        texts = {
            "get_spsa": {
                "type": "string",
                "pattern": "^The run [a-f0-9]{24} (is no SPSA tune|does not exist)$",
            }
        }
        async with Client(self.server, raise_exceptions=True) as client:
            for run_id, why in (
                (self.run_id, "is no SPSA tune"),
                ("f" * 24, "does not exist"),
            ):
                for error_texts, text in (
                    (texts, f"The run {run_id} {why}"),
                    ({}, None),
                ):
                    ended = await run_on_server(
                        checked.program,
                        CONTRACTS,
                        task,
                        {"run_id": run_id},
                        client,
                        error_texts=error_texts,
                    )
                    self.assertEqual((ended.outcome, ended.ok), ("error", False))
                    self.assertEqual(ended.error, text)

    async def test_a_refused_call_is_worded_off_the_event_loop(self):
        # A filter refused deep inside takes milliseconds to word.
        with mock.patch(
            "fishtest.mcp.server.refusal",
            side_effect=lambda *_: threading.current_thread().name,
        ):
            result = await self._call("get_run", {})
        self.assertTrue(result.is_error)
        self.assertNotEqual(result.content[0].text, threading.current_thread().name)

    async def test_search_actions_refuses_code_on_the_database(self):
        result = await self._call("search_actions", {"filter": {"$where": "1"}})
        self.assertTrue(result.is_error)
        self.assertIn("search_actions refuses its arguments", result.content[0].text)


if __name__ == "__main__":
    unittest.main()
