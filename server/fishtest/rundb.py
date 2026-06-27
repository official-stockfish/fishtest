import copy
import heapq
import math
import os
import random
import re
import textwrap
import threading
import time
from collections import defaultdict
from datetime import UTC, datetime

import regex
from bson.codec_options import CodecOptions
from bson.objectid import ObjectId
from pymongo import DESCENDING, MongoClient
from pymongo.errors import ExecutionTimeout, OperationFailure
from valgebra import ValidationError

import fishtest.github_api as gh
import fishtest.run_cache
import fishtest.spsa_handler
import fishtest.stats.stat_util
from fishtest.actiondb import ActionDb
from fishtest.http.settings import TASK_SEMAPHORE_SIZE
from fishtest.kvstore import KeyValueStore
from fishtest.lru_cache import lru_cache
from fishtest.run_cache import Prio
from fishtest.scheduler import Scheduler
from fishtest.schemas import (
    REPORT_LIMIT,
    RUN_VERSION,
    book_fields,
    books_download_schema,
    books_schema,
    compute_committed_games,
    compute_cores,
    compute_flags,
    compute_results,
    compute_total_games,
    compute_workers,
    connections_counter_schema,
    is_undecided,
    nn_schema,
    pgns_schema,
    runs_schema,
    unfinished_runs_schema,
    worker_runs_schema,
    wtt_map_schema,
)
from fishtest.stats.stat_util import SPRT_elo
from fishtest.userdb import UserDb
from fishtest.util import (
    FISHTEST,
    GeneratorAsFileReader,
    count_games,
    crash_or_time,
    estimate_game_duration,
    get_bad_workers,
    get_chi2,
    get_hash,
    get_tc_ratio,
    remaining_hours,
    residual_to_color,
    worker_name,
)
from fishtest.workerdb import WorkerDb

_UNFINISHED_RUNS_LIGHTWEIGHT_PROJECTION = {
    "_id": 1,
    "tasks": 0,
    "bad_tasks": 0,
    "args.spsa.param_history": 0,
}

_UNFINISHED_RUNS_STATS_PROJECTION = {
    "_id": 1,
    "args.username": 1,
    "args.tc": 1,
    "args.threads": 1,
    "tasks.worker_info.username": 1,
    "tasks.last_updated": 1,
    "tasks.num_games": 1,
    "tasks.stats": 1,
}

# The time a run's arch filter may take to search a worker's arch: a bound
# against a pattern that backtracks without end, which no legitimate arch
# string reaches. A search past it gives the run to the worker.
# See https://github.com/official-stockfish/fishtest/pull/2428#issuecomment-3715147268
ARCH_SEARCH_TIMEOUT = 0.1

# The kinds of test a run is, by the arguments it stores: an SPRT test, an
# SPSA tune, or a test of a fixed number of games. No index holds them.
RUN_KINDS = {
    "sprt": {"args.sprt": {"$exists": True}},
    "spsa": {"args.spsa": {"$exists": True}},
    "fixed": {"args.sprt": {"$exists": False}, "args.spsa": {"$exists": False}},
}


ACTIVE_RUNS_FEED_TTL_S = 5


class RunDb:
    def __init__(self, db_name=FISHTEST, port=-1, is_primary_instance=True):
        # MongoDB server is assumed to be on the same machine, if not user should
        # use ssh with port forwarding to access the remote host.
        self.conn = MongoClient("localhost")
        codec_options = CodecOptions(tz_aware=True, tzinfo=UTC)
        self.db = self.conn[db_name].with_options(codec_options=codec_options)
        self.userdb = UserDb(self.db)
        self.actiondb = ActionDb(self.db)
        self.workerdb = WorkerDb(self.db)
        self.pgndb = self.db["pgns"]
        self.nndb = self.db["nns"]
        self.runs = self.db["runs"]
        self.deltas = self.db["deltas"]
        self.kvstore = KeyValueStore(self.db)
        self.port = port
        self.unfinished_runs = set()
        self.unfinished_runs_lock = threading.Lock()
        self.wtt_map = {}
        self.wtt_lock = threading.RLock()

        self.connections_counter = {}
        self.connections_lock = threading.Lock()

        self.books = self.kvstore.get("books", {})
        self.worker_runs = self.kvstore.get("worker_runs", {})

        self.task_duration = 1800  # 30 minutes
        self.ltc_lower_bound = 40  # Beware: this is used as a filter in an index!
        self.pt_info = {
            "pt_version": "SF_19",
            "pt_branch": "edb0d9db6731067ec50ce619ff372b463bc4dd5d",
            "pt_bench": 2497913,
        }

        if self.port >= 0:
            self.actiondb.system_event(message=f"start fishtest@{self.port}")

        self.__is_primary_instance = is_primary_instance

        self.run_cache = fishtest.run_cache.RunCache(self.runs)
        self.active_run_lock = self.run_cache.active_run_lock
        if is_primary_instance:
            self.buffer = self.run_cache.buffer
        url = os.getenv("FISHTEST_URL")
        self.base_url = url.rstrip("/") if url else "http://127.0.0.1"
        self._base_url_set = bool(url)

        self.worker_runs_lock = threading.Lock()

        self.request_task_lock = threading.Lock()
        self.scheduler = None
        self._shutdown = False

        self.spsa_handler = fishtest.spsa_handler.SPSAHandler(self)

    @lru_cache(maxsize=1, expiration=30, refresh=False)
    def get_runs_index_names(self):
        return set(self.runs.index_information())

    @lru_cache(maxsize=1000)
    def compile_regex(self, pattern):
        # pattern is already known to compile
        return regex.compile(pattern)

    def get_run(self, run_id):
        if self.__is_primary_instance:
            return self.run_cache.get_run(run_id)
        else:
            return self.runs.find_one({"_id": ObjectId(run_id)})

    def schedule_tasks(self):
        if self.scheduler is None:
            self.scheduler = Scheduler(jitter=0.05)
        self.scheduler.create_task(1.0, self.run_cache.flush_buffers, min_delay=1.0)
        self.scheduler.create_task(60.0, self.run_cache.clean_cache)
        self.scheduler.create_task(60.0, self.scavenge_dead_tasks)
        self.scheduler.create_task(60.0, self.update_itp)
        # short initial delay to make testing more pleasant
        self.scheduler.create_task(180.0, self.validate_random_run, initial_delay=60.0)
        self.scheduler.create_task(180.0, self.clean_wtt_map, initial_delay=60.0)
        self.scheduler.create_task(
            900.0, self.validate_data_structures, initial_delay=60.0
        )
        self.scheduler.create_task(60.0, self.update_nps_gpm)
        self.scheduler.create_task(300.0, self.clean_worker_runs, initial_delay=60.0)
        self.scheduler.create_task(
            900.0, self.update_books, initial_delay=60.0, background=True
        )
        self.scheduler.create_task(
            900.0, gh.update_official_master_sha, initial_delay=60.0, background=True
        )

    def clean_worker_runs(self):
        with self.worker_runs_lock:
            for v in self.worker_runs.values():
                run_ids = copy.copy(v)
                for run_id in run_ids:
                    if run_id != "last_run" and run_id not in self.unfinished_runs:
                        del v[run_id]

            wr = copy.copy(self.worker_runs)
            for k, v in wr.items():
                if len(v) == 1 and v["last_run"] not in self.unfinished_runs:
                    del self.worker_runs[k]

        self.kvstore["worker_runs"] = self.worker_runs

    def update_books(self):
        books = None
        try:
            # books.json is third-party input, so it is parsed and checked in
            # one pass before it reaches the database. A book may carry fields
            # this server does not read, and the stored copy keeps the declared
            # ones. Keeping the previous metadata beats storing a document
            # nothing here can read.
            downloaded = books_download_schema.load(
                gh.download_from_github(
                    "books.json", repo="books", ignore_rate_limit=True
                ),
                limit=REPORT_LIMIT,
            )
            books = {
                name: {field: book[field] for field in book_fields}
                for name, book in downloaded.items()
            }
        except ValidationError as e:
            print(f"The book metadata from GitHub does not validate: {e!s}", flush=True)
        except Exception as e:
            print(f"Unable to download book metadata from GitHub: {str(e)}", flush=True)
        if books is not None:
            self.kvstore["books"] = books
        else:
            books = self.kvstore.get("books", {})
            if books == {}:
                print("Unable to initialize metadata for books", flush=True)

        self.books = books

    def update_nps_gpm(self):
        with self.unfinished_runs_lock:
            unfinished_runs = [self.get_run(run_id) for run_id in self.unfinished_runs]
        for run in unfinished_runs:
            nps = 0.0
            games_per_minute = 0.0
            # excess of caution
            run_id = str(run["_id"])
            with self.active_run_lock(run_id):
                tasks = copy.copy(run["tasks"])
            for task in tasks:
                if task["active"]:
                    concurrency = task["worker_info"]["concurrency"]
                    nps += concurrency * float(task["worker_info"]["nps"])
                    if task["worker_info"]["nps"] != 0:
                        games_per_minute += (
                            (task["worker_info"]["nps"] / 672000)
                            * (60.0 / estimate_game_duration(run["args"]["tc"]))
                            * (
                                int(task["worker_info"]["concurrency"])
                                // run["args"].get("threads", 1)
                            )
                        )
            with self.active_run_lock(run_id):
                # the run may finish during the time the lock is released
                if not run["finished"]:
                    run["nps"] = nps
                    run["games_per_minute"] = games_per_minute
                    self.buffer(run)

    def validate_data_structures(self):
        # The main purpose of task is to ensure that the schemas
        # in schemas.py are kept up-to-date.
        print(
            "Validate_data_structures: validating Fishtest's internal data structures...",
            flush=True,
        )
        try:
            self.run_cache.validate()
            with self.wtt_lock:
                wtt_map_schema.validate(self.wtt_map, limit=REPORT_LIMIT)
            with self.connections_lock:
                connections_counter_schema.validate(
                    self.connections_counter, limit=REPORT_LIMIT
                )
            with self.unfinished_runs_lock:
                unfinished_runs_schema.validate(
                    self.unfinished_runs, limit=REPORT_LIMIT
                )
            with self.worker_runs_lock:
                worker_runs_schema.validate(self.worker_runs, limit=REPORT_LIMIT)
            books_schema.validate(self.books, limit=REPORT_LIMIT)
        except ValidationError as e:
            message = f"Validation of internal data structures failed: {str(e)}"
            print(message, flush=True)
            self.actiondb.log_message(
                username="fishtest.system",
                message=message,
            )

    def update_itp(self):
        """Update itp for every run, enforce a per-user hard cap, auto-unpause runs up to the cap"""
        with self.unfinished_runs_lock:
            unfinished_runs = [self.get_run(run_id) for run_id in self.unfinished_runs]

        # {username: List[Tuple(priority, start_time, id, run)]}
        users_runs = defaultdict(list)
        for run in unfinished_runs:
            if username := run["args"].get("username"):
                users_runs[username].append(
                    (
                        run["args"]["priority"],
                        run["start_time"],
                        run["_id"],
                        run,
                    )
                )

        # Hard cap the number of p=0 runs per user. Offending runs are reduced in priority.
        max_user_tests = 2
        for username, user_runs in users_runs.items():
            normal_tests = abnormal_tests = 0
            # Sort by (prio, start_time, _id), so newer runs are paused.
            # _id breaks ties so as to not compare `run` dicts, which would be a TypeError.
            user_runs.sort()
            for prio, start_time, _, run in user_runs:
                if run["workers"] > 0:
                    p = round(prio)
                    if p == 0:
                        normal_tests += 1
                        if normal_tests > max_user_tests:
                            run["args"]["priority"] = -1
                    elif (
                        p < 0
                    ):  # In edge cases, maybe some "paused" tests have workers;
                        # they don't count against the cap but they count against auto-unpausing.
                        abnormal_tests += 1
            # After counting running tests, now auto-unpause by start_time
            # (also buffer all runs)
            todo = max_user_tests - normal_tests - abnormal_tests
            for prio, start_time, _, run in user_runs:
                if todo > 0 and round(prio) in (-1, -2):
                    run["args"]["priority"] = 0
                    todo -= 1
                self.calc_itp(run)
                self.buffer(run)

    def clean_wtt_map(self):
        with self.wtt_lock:
            for short_worker_name in list(self.wtt_map):
                run_id, task_id = self.wtt_map[short_worker_name]
                run = self.get_run(run_id)
                task = run["tasks"][task_id]
                if not task["active"]:
                    del self.wtt_map[short_worker_name]
        print(f"Clean_wtt_map: {len(self.wtt_map)} active workers...", flush=True)

    # Do not use this while holding an active_run_lock!
    def insert_in_wtt_map(self, run_id, task_id):
        run = self.get_run(run_id)
        task = run["tasks"][task_id]
        if not task["active"]:
            return
        short_worker_name = worker_name(task["worker_info"], short=True)
        with self.wtt_lock:
            if short_worker_name in self.wtt_map:
                wtt_run_id, wtt_task_id = self.wtt_map[short_worker_name]
                wtt_run = self.get_run(wtt_run_id)
                wtt_task = wtt_run["tasks"][wtt_task_id]
                with self.active_run_lock(wtt_run_id):
                    if wtt_task["active"]:
                        self.failed_task(
                            wtt_run_id, wtt_task_id, message="Stale active task"
                        )
            self.wtt_map[short_worker_name] = run_id, task_id

    def validate_random_run(self):
        with self.unfinished_runs_lock:
            if len(self.unfinished_runs) == 0:
                return
            run_id = random.choice(list(self.unfinished_runs))

        run = self.get_run(run_id)
        try:
            with self.active_run_lock(run_id):
                print(f"Validating random run {run_id}...")
                runs_schema.validate(run, limit=REPORT_LIMIT)
        except ValidationError as e:
            message = f"The run object {run_id} does not validate: {str(e)}"
            if "version" in run and run["version"] >= RUN_VERSION:
                print(message, flush=True)
                self.actiondb.log_message(
                    username="fishtest.system",
                    message=message,
                )
            else:
                print(
                    f"{message} (this is likely not an error as the run object has an older version)",
                    flush=True,
                )

    def set_inactive_run(self, run):
        run_id = str(run["_id"])
        with self.active_run_lock(run_id):
            for task_id in range(len(run["tasks"])):
                self.set_inactive_task(task_id, run)
            self.unfinished_runs.discard(run_id)
            run["finished"] = True
            run["nps"] = 0.0
            run["games_per_minute"] = 0.0
            flags = compute_flags(run)
            run.update(flags)
        self.buffer(run, priority=Prio.SAVE_NOW)

    def set_active_run(self, run):
        run_id = str(run["_id"])
        with self.active_run_lock(run_id):
            self.unfinished_runs.add(run_id)
            run["deleted"] = False
            run["failed"] = False
            run["is_green"] = False
            run["is_yellow"] = False
            run["finished"] = False
        self.buffer(run, priority=Prio.SAVE_NOW)

    def set_inactive_task(self, task_id, run):
        run_id = run["_id"]
        with self.active_run_lock(run_id):
            task = run["tasks"][task_id]
            if task["active"]:
                run["workers"] -= 1
                run["cores"] -= task["worker_info"]["concurrency"]
                stats = task["stats"]
                run["committed_games"] += (
                    -task["num_games"]
                    + stats["wins"]
                    + stats["losses"]
                    + stats["draws"]
                )
                task["last_updated"] = datetime.now(UTC)
                if "spsa_params" in task:
                    del task["spsa_params"]
                task["active"] = False
                with self.connections_lock:
                    try:
                        remote_addr = task["worker_info"]["remote_addr"]
                        self.connections_counter[remote_addr] -= 1
                        if self.connections_counter[remote_addr] == 0:
                            del self.connections_counter[remote_addr]
                    except Exception as e:
                        message = f"Error while deleting connection: {str(e)}"
                        print(message, flush=True)
                        self.actiondb.log_message(
                            username="fishtest.system",
                            message=message,
                        )

        self.buffer(run, priority=Prio.MEDIUM)

    def set_bad_task(self, task_id, run, residual=None, residual_color=None):
        zero_stats = {
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "crashes": 0,
            "time_losses": 0,
            "pentanomial": 5 * [0],
        }
        run_id = str(run["_id"])
        with self.active_run_lock(run_id):
            task = run["tasks"][task_id]
            if "bad" in task:
                return
            self.set_inactive_task(task_id, run)

            if "bad_tasks" not in run:
                run["bad_tasks"] = []
            bad_task = copy.deepcopy(task)
            run["bad_tasks"].append(bad_task)
            bad_task["task_id"] = task_id
            bad_task["bad"] = True

            if residual is not None:
                bad_task["residual"] = residual
            if residual_color is not None:
                bad_task["residual_color"] = residual_color

            stats = task["stats"]
            run["committed_games"] -= stats["wins"] + stats["losses"] + stats["draws"]

            # Rather than removing the task, we mark
            # it as bad.
            # In this way the numbering of tasks
            # does not change.
            # For safety we also set the stats
            # to zero.
            task["bad"] = True
            task["stats"] = copy.deepcopy(zero_stats)
            self.buffer(run, priority=Prio.MEDIUM)

    # Do not run two copies of this function in parallel!
    def update_aggregated_data(self):
        with self.wtt_lock:
            self.wtt_map = {}
        with self.connections_lock:
            self.connections_counter = {}
        with self.unfinished_runs_lock:
            self.unfinished_runs = set()

        for r in self.get_unfinished_runs_id():
            run_id = str(r["_id"])
            run = self.get_run(run_id)
            changed = False
            with self.active_run_lock(run_id):
                results = compute_results(run)
                if results != run["results"]:
                    print(
                        f"Warning: correcting results for {run_id}",
                        f"db: {run['results']} computed:{results}",
                        flush=True,
                    )
                    run["results"] = results
                    changed = True
                cores = compute_cores(run)
                if cores != run["cores"]:
                    print(
                        f"Warning: correcting cores for {run_id}",
                        f"db: {run['cores']} computed:{cores}",
                        flush=True,
                    )
                    run["cores"] = cores
                    changed = True
                workers = compute_workers(run)
                if workers != run["workers"]:
                    print(
                        f"Warning: correcting workers for {run_id}",
                        f"db: {run['workers']} computed:{workers}",
                        flush=True,
                    )
                    run["workers"] = workers
                    changed = True
                committed_games = compute_committed_games(run)
                committed_games_run = run.get("committed_games", None)
                if committed_games != committed_games_run:
                    print(
                        f"Warning: correcting committed_games for {run_id}",
                        f"db: {committed_games_run} computed:{committed_games}",
                        flush=True,
                    )
                    run["committed_games"] = committed_games
                    changed = True
                total_games = compute_total_games(run)
                total_games_run = run.get("total_games", None)
                if total_games != total_games_run:
                    print(
                        f"Warning: correcting total_games for {run_id}",
                        f"db: {total_games_run} computed:{total_games}",
                        flush=True,
                    )
                    run["total_games"] = total_games
                    changed = True
                flags = compute_flags(run)
                flags_run = {"is_green": run["is_green"], "is_yellow": run["is_yellow"]}
                if flags != flags_run:
                    print(
                        f"Warning: correcting flags for {run_id}",
                        f"db: {flags_run} computed:{flags}",
                        flush=True,
                    )
                    run.update(flags)
                    changed = True

                with self.unfinished_runs_lock:
                    self.unfinished_runs.add(run_id)

                for task_id, task in enumerate(run["tasks"]):
                    if task["active"]:
                        with self.connections_lock:
                            remote_addr = task["worker_info"]["remote_addr"]
                            if remote_addr in self.connections_counter:
                                self.connections_counter[remote_addr] += 1
                            else:
                                self.connections_counter[remote_addr] = 1

                if not is_undecided(run):
                    print(
                        f"Warning: unfinished run {run_id} is already decided...",
                        "corrected!",
                        flush=True,
                    )
                    changed = True
                    self.set_inactive_run(run)

            if changed:
                self.buffer(run)

            with self.wtt_lock:
                for task_id in range(len(run["tasks"])):
                    self.insert_in_wtt_map(run_id, task_id)

        self.update_itp()
        self.update_nps_gpm()
        self.update_books()

    def new_run(
        self,
        base_tag,
        new_tag,
        num_games,
        tc,
        new_tc,
        book,
        book_depth,
        threads,
        base_options,
        new_options,
        info="",
        resolved_base="",
        resolved_new="",
        msg_base="",
        msg_new="",
        base_signature="",
        new_signature="",
        base_nets=None,
        new_nets=None,
        rescheduled_from=None,
        start_time=None,
        sprt=None,
        spsa=None,
        username=None,
        tests_repo=None,
        master_repo=None,
        auto_purge=False,
        throughput=100,
        priority=0,
        adjudication=True,
        arch_filter=None,
        compiler=None,
    ):
        if start_time is None:
            start_time = datetime.now(UTC)

        run_args = {
            "base_tag": base_tag,
            "new_tag": new_tag,
            "base_nets": base_nets,
            "new_nets": new_nets,
            "num_games": num_games,
            "tc": tc,
            "new_tc": new_tc,
            "book": book,
            "book_depth": book_depth,
            "threads": threads,
            "resolved_base": resolved_base,
            "resolved_new": resolved_new,
            "msg_base": msg_base,
            "msg_new": msg_new,
            "base_options": base_options,
            "new_options": new_options,
            "info": info,
            "base_signature": base_signature,
            "new_signature": new_signature,
            "username": username,
            "tests_repo": gh.canonicalize_repo_url(tests_repo),
            "auto_purge": auto_purge,
            "throughput": throughput,
            "itp": 100.0,  # internal throughput
            "priority": priority,
            "adjudication": adjudication,
        }

        if master_repo is not None:
            run_args["master_repo"] = gh.canonicalize_repo_url(master_repo)

        if arch_filter is not None:
            run_args["arch_filter"] = arch_filter

        if compiler is not None:
            run_args["compiler"] = compiler

        if sprt is not None:
            run_args["sprt"] = sprt

        if spsa is not None:
            run_args["spsa"] = spsa

        tc_base = re.search(r"^(\d+(\.\d+)?)", tc)
        if tc_base:
            tc_base = float(tc_base.group(1))
        new_run = {
            "_id": ObjectId(),
            "version": RUN_VERSION,
            "args": run_args,
            "start_time": start_time,
            "last_updated": start_time,
            # This tc_base is redundant,
            # but it is used for an index.
            "tc_base": tc_base,
            # Will be filled in by tasks, indexed by task-id.
            # Starts as an empty list.
            "tasks": [],
            "approved": False,
            "approver": "",
            "bad_tasks": [],
            # Aggregated results
            "results": {
                "wins": 0,
                "losses": 0,
                "draws": 0,
                "crashes": 0,
                "time_losses": 0,
                "pentanomial": 5 * [0],
            },
            "workers": 0,
            "cores": 0,
            "committed_games": 0,
            "total_games": 0,
            "nps": 0.0,
            "games_per_minute": 0.0,
        }

        # Administrative flags/data
        # If the following comments are incorrect then that's a bug!

        # set in set_inactive_run()
        # cleared in set_active_run()
        new_run["finished"] = False

        # "deleted"
        # set in /tests/delete
        # cleared in set_active_run()
        new_run["deleted"] = False

        # "failed"
        # set in /api/stop_run
        # cleared in set_active_run()
        new_run["failed"] = False

        # "failures"
        # incremented in /api/stop_run
        new_run["failures"] = 0

        # "is_green"
        # set in stop_run(), purge_run()
        # cleared in purge_run(), set_active_run()
        new_run["is_green"] = False

        # "is_yellow"
        # set in stop_run(), purge_run()
        # cleared in purge_run(), set_active_run()
        new_run["is_yellow"] = False

        if rescheduled_from:
            new_run["rescheduled_from"] = rescheduled_from

        try:
            runs_schema.validate(new_run, limit=REPORT_LIMIT)
        except ValidationError as e:
            message = f"The new run object does not validate: {str(e)}"
            print(message, flush=True)
            raise Exception(message)

        self.buffer(new_run, priority=Prio.SAVE_NOW, create=True)

        run_id = str(new_run["_id"])
        with self.unfinished_runs_lock:
            self.unfinished_runs.add(run_id)
        return run_id

    def is_primary_instance(self):
        return self.__is_primary_instance

    def upload_pgn(self, run_id, pgn_zip):
        record = {"run_id": run_id, "pgn_zip": pgn_zip, "size": len(pgn_zip)}
        try:
            pgns_schema.validate(record)
        except ValidationError as e:
            message = f"Internal Error. Pgn record has the wrong format: {str(e)}"
            print(message, flush=True)
            self.actiondb.log_message(
                username="fishtest.system",
                message=message,
            )
        self.pgndb.insert_one(
            record,
        )
        return {}

    def get_pgn(self, run_id):
        pgn = self.pgndb.find_one({"run_id": run_id})
        return (pgn["pgn_zip"], pgn["size"]) if pgn else (None, 0)

    def has_run_pgns(self, run_id: str) -> bool:
        # Covered by the run_id index: the projection keeps only indexed fields,
        # so no PGN document is fetched.
        return (
            self.pgndb.find_one(
                {"run_id": {"$regex": f"^{run_id}-\\d+"}},
                {"_id": 0, "run_id": 1},
            )
            is not None
        )

    def get_run_pgns(self, run_id):
        # Compute the total size using MongoDB's aggregation framework
        pgns_query = {"run_id": {"$regex": f"^{run_id}-\\d+"}}
        total_size_agg = self.pgndb.aggregate(
            [
                {"$match": pgns_query},
                {"$project": {"size": 1, "_id": 0}},
                {"$group": {"_id": None, "totalSize": {"$sum": "$size"}}},
            ]
        )
        total_size = total_size_agg.next()["totalSize"] if total_size_agg.alive else 0

        if total_size > 0:
            # Create a file reader from a generator that yields each pgn.gz file sorted for task_id
            pipeline = [
                {"$match": pgns_query},
                {
                    "$set": {
                        "task_id": {
                            "$toInt": {
                                "$arrayElemAt": [{"$split": ["$run_id", "-"]}, 1]
                            }
                        }
                    }
                },
                {"$sort": {"task_id": 1}},
                {"$project": {"pgn_zip": 1, "_id": 0}},
            ]
            pgns = self.pgndb.aggregate(pipeline)
            pgns_reader = GeneratorAsFileReader(pgn["pgn_zip"] for pgn in pgns)
        else:
            pgns_reader = None

        return pgns_reader, total_size

    def write_nn(self, net):
        nn_schema.validate(net)
        self.nndb.replace_one({"name": net["name"]}, net, upsert=True)

    def get_nn(self, name):
        return self.nndb.find_one({"name": name}, {"nn": 0})

    def upload_nn(self, userid, name):
        self.write_nn({"user": userid, "name": name, "downloads": 0})

    def update_nn(self, net):
        net = copy.copy(net)  # avoid side effects
        net.pop("downloads", None)
        old_net = self.get_nn(net["name"])
        old_net.update(net)
        self.write_nn(old_net)

    def increment_nn_downloads(self, name):
        net = self.get_nn(name)
        net["downloads"] += 1
        self.write_nn(net)

    def get_nns(self, user="", network_name="", master_only=False, limit=0, skip=0):
        q = {}
        if user:
            q["user"] = {
                "$regex": f".*{re.escape(user)}.*",
                "$options": "i",
            }
        if network_name:
            q["name"] = {
                "$regex": f".*{re.escape(network_name)}.*",
                "$options": "i",
            }
        if master_only:
            q["is_master"] = True

        count = self.nndb.count_documents(q)
        nns_list = (
            dict(n, time=n["_id"].generation_time)
            for n in self.nndb.find(
                q, {"nn": 0}, limit=limit, skip=skip, sort=[("_id", DESCENDING)]
            )
        )
        return nns_list, count

    def save_persistent_data(self):
        self.kvstore["books"] = self.books
        self.kvstore["worker_runs"] = self.worker_runs
        gh.save()

    def scavenge_dead_tasks(self):
        with self.unfinished_runs_lock:
            unfinished_runs = [
                (run_id, self.get_run(run_id)) for run_id in self.unfinished_runs
            ]
        now = time.time()
        dead_tasks = []
        for run_id, run in unfinished_runs:
            with self.active_run_lock(run_id):
                for task_id, task in enumerate(run["tasks"]):
                    if task["active"] and task["last_updated"].timestamp() < now - 360:
                        dead_tasks.append((task_id, task, run))

        for task_id, task, run in dead_tasks:
            print(
                "dead task: run: {}/tests/view/{} task_id: {} worker: {}".format(
                    self.base_url,
                    run["_id"],
                    task_id,
                    worker_name(task["worker_info"]),
                ),
                flush=True,
            )
            self.handle_crash_or_time(run, task_id)
            self.actiondb.dead_task(
                username=task["worker_info"]["username"],
                run=run,
                task_id=task_id,
            )
            self.set_inactive_task(task_id, run)

    @lru_cache(maxsize=1, expiration=ACTIVE_RUNS_FEED_TTL_S, refresh=False)
    def active_runs_feed(self):
        """Return the public feed of unfinished runs, keyed by run id.

        The route is public and has no proof-of-work, so one read serves every
        client for a few seconds.
        """
        runs = self.runs.find(
            {"finished": False},
            {"tasks": 0, "bad_tasks": 0, "args.spsa.param_history": 0},
        )
        active = {}
        for run in runs:
            # some string conversions
            for key in ("_id", "start_time", "last_updated"):
                run[key] = str(run[key])
            active[str(run["_id"])] = run
        return active

    def get_unfinished_runs_id(self):
        unfinished_runs = self.runs.find(
            {"finished": False}, {"_id": 1}, sort=[("last_updated", DESCENDING)]
        )
        return unfinished_runs

    @staticmethod
    def _get_unfinished_runs_query(username=None):
        unfinished_runs_query = {"finished": False}
        if username:
            unfinished_runs_query["args.username"] = username
        return unfinished_runs_query

    def get_unfinished_runs(self, username=None):
        # Note: the result can be only used once.

        unfinished_runs = self.runs.find(
            self._get_unfinished_runs_query(username),
            _UNFINISHED_RUNS_LIGHTWEIGHT_PROJECTION,
        )
        return unfinished_runs

    def get_unfinished_runs_for_stats(self, username=None):
        # Note: the result can be only used once.

        unfinished_runs = self.runs.find(
            self._get_unfinished_runs_query(username),
            _UNFINISHED_RUNS_STATS_PROJECTION,
        )
        return unfinished_runs

    @lru_cache(maxsize=1, expiration=5, refresh=False)
    def _get_machine_runs_from_db(self):
        return list(self.runs.find({"finished": False}, {"tasks": 1, "args": 1}))

    def get_machines(self):
        if self.__is_primary_instance:
            with self.unfinished_runs_lock:
                run_ids = list(self.unfinished_runs)

            active_runs = []
            for run_id in run_ids:
                run = self.get_run(run_id)
                if run is None:
                    continue
                with self.active_run_lock(run_id):
                    active_runs.append(
                        {
                            "_id": run["_id"],
                            "args": copy.copy(run["args"]),
                            "tasks": copy.copy(run["tasks"]),
                        }
                    )
        else:
            active_runs = self._get_machine_runs_from_db()

        machines = []
        for run in active_runs:
            if not any(task["active"] for task in reversed(run["tasks"])):
                continue
            for task_id, task in enumerate(run["tasks"]):
                if task["active"]:
                    machines.append(
                        task["worker_info"]
                        | {
                            "last_updated": (
                                task["last_updated"]
                                if task.get("last_updated")
                                else None
                            ),
                            "run": run,
                            "task_id": task_id,
                        }
                    )
        return machines

    def aggregate_unfinished_runs(self, username=None):
        # The global stats are computed for the homepage, i.e. when username is Falsy, and are 0 otherwise
        unfinished_runs = self.get_unfinished_runs(username=username)
        runs = {"pending": [], "active": []}
        for run in unfinished_runs:
            state = "active" if run["workers"] > 0 else "pending"
            runs[state].append(run)
        runs["pending"].sort(
            key=lambda run: (
                run["args"]["priority"],
                run["args"]["itp"] if "itp" in run["args"] else 100.0,
            )
        )
        runs["active"].sort(
            reverse=True,
            key=lambda run: (
                "sprt" in run["args"],
                run["args"].get("sprt", {}).get("llr", 0),
                "spsa" not in run["args"],
                run["results"]["wins"]
                + run["results"]["draws"]
                + run["results"]["losses"],
            ),
        )

        cores = 0
        machines_count = 0
        nps = 0.0
        games_per_minute = 0.0
        pending_hours = 0
        if not username:  # Only the homepage gets global stats
            for run in runs["active"]:
                machines_count += run["workers"]
                cores += run["cores"]
                nps += run.get("nps", 0.0)
                games_per_minute += run.get("games_per_minute", 0.0)
            if cores > 0:
                for run in runs["pending"] + runs["active"]:
                    eta = remaining_hours(run) / cores
                    pending_hours += eta
                # started-but-paused tests rarely finish, but unstarted probably will
                for run in runs["pending"]:
                    if count_games(run["results"]) == 0:
                        eta = remaining_hours(run) / cores
                        pending_hours += eta

        return (
            runs,
            pending_hours,
            cores,
            nps,
            games_per_minute,
            machines_count,
        )

    def get_finished_runs(
        self,
        skip=0,
        limit=None,
        username="",
        usernames=None,
        text="",
        success_only=False,
        yellow_only=False,
        ltc_only=False,
        last_updated=None,
        max_count=None,
        until=None,
        arch_filters=None,
        option="",
        kind=None,
        branch="",
        max_time_ms=None,
    ):
        if limit is not None and limit <= 0:
            raise ValueError("limit must be None or a positive integer")

        projection = {"tasks": 0, "bad_tasks": 0, "args.spsa.param_history": 0}

        # The per-user merge reads the filters the finished-runs page sets.
        if (
            usernames is not None
            and len(usernames) > 1
            and not text
            and limit is not None
            and arch_filters is None
            and not option
            and kind is None
            and not branch
            and max_time_ms is None
        ):
            merge_window = max(skip + limit, 1)
            fanout_budget = len(usernames) * merge_window
            if fanout_budget <= 600:
                return self._get_finished_runs_multi_username_hot_path(
                    usernames=usernames,
                    skip=skip,
                    limit=limit,
                    projection=projection,
                    success_only=success_only,
                    yellow_only=yellow_only,
                    ltc_only=ltc_only,
                    last_updated=last_updated,
                    until=until,
                    max_count=max_count,
                )

        q = self._build_finished_runs_query(
            username=username,
            usernames=usernames,
            text=text,
            success_only=success_only,
            yellow_only=yellow_only,
            ltc_only=ltc_only,
            last_updated=last_updated,
            until=until,
            arch_filters=arch_filters,
            option=option,
            kind=kind,
            branch=branch,
        )
        hint = self._finished_runs_hint_name(
            username=username,
            usernames=usernames,
            text=text,
            success_only=success_only,
            yellow_only=yellow_only,
            ltc_only=ltc_only,
        )

        # Optimization: when a username filter is present, replace $text
        # with $regex on args.info so MongoDB can use the sorted compound
        # "finished_user_runs" index for both count and find.  This avoids
        # the expensive in-memory sort that $text requires.
        #
        # For text-only queries (no username) this optimisation is NOT
        # applied: the "finished_runs" index ({finished, last_updated})
        # does not cover args.info, so $regex would force a full
        # collection scan.  The $text inverted index is far faster in
        # that case because it accesses only matching documents.
        has_username_filter = bool(username) or (
            usernames is not None and len(usernames) > 0
        )
        if text and has_username_filter:
            info_regex = self._text_search_to_info_regex(text)
            if info_regex is not None:
                q = self._build_finished_runs_query(
                    username=username,
                    usernames=usernames,
                    text="",
                    success_only=success_only,
                    yellow_only=yellow_only,
                    ltc_only=ltc_only,
                    last_updated=last_updated,
                    until=until,
                    arch_filters=arch_filters,
                    option=option,
                    kind=kind,
                    branch=branch,
                )
                q["args.info"] = {"$regex": info_regex, "$options": "i"}
                hint = self._finished_runs_hint_name(
                    username=username,
                    usernames=usernames,
                    text="",
                    success_only=success_only,
                    yellow_only=yellow_only,
                    ltc_only=ltc_only,
                )

        return self._find_finished_runs_with_query(
            q,
            skip=skip,
            limit=limit,
            projection=projection,
            hint=hint,
            max_count=max_count,
            max_time_ms=max_time_ms,
        )

    def get_finished_runs_arch_filters(
        self,
        *,
        username="",
        text="",
        success_only=False,
        yellow_only=False,
        ltc_only=False,
        last_updated=None,
        until=None,
        option="",
        kind=None,
        branch="",
        max_time_ms=None,
    ):
        """Return the distinct arch filters the finished runs the filters select set.

        A run that sets none, and so admits every worker, adds none. No index
        holds the filters, so MongoDB reads each selected run.
        """
        q = self._build_finished_runs_query(
            username=username,
            text=text,
            success_only=success_only,
            yellow_only=yellow_only,
            ltc_only=ltc_only,
            last_updated=last_updated,
            until=until,
            option=option,
            kind=kind,
            branch=branch,
        )
        q["args.arch_filter"] = {"$gt": ""}
        kwargs = {} if max_time_ms is None else {"maxTimeMS": max_time_ms}
        return self.runs.distinct("args.arch_filter", q, **kwargs)

    @staticmethod
    def _text_search_to_info_regex(text):
        """Convert a $text search string to a $regex pattern for args.info.

        Returns a regex pattern string suitable for MongoDB's $regex
        operator, or None if the text contains negation which cannot be
        efficiently expressed as a single regex.
        """
        if not text or not text.strip():
            return None

        tokens = []
        for match in re.finditer(r'-?"[^"]*"|-?\S+', text.strip()):
            raw = match.group()
            if raw.startswith("-"):
                return None
            if raw.startswith('"') and raw.endswith('"') and len(raw) > 1:
                phrase = raw[1:-1].strip()
                if phrase:
                    tokens.append(re.escape(phrase))
            else:
                tokens.append(r"\b" + re.escape(raw) + r"\b")

        if not tokens:
            return None

        # re.escape leaves a NUL as it is, which MongoDB refuses in a pattern,
        # and matches one written as \x00.
        return "|".join(tokens).replace("\x00", r"\x00")

    def _build_finished_runs_query(
        self,
        *,
        username="",
        usernames=None,
        text="",
        success_only=False,
        yellow_only=False,
        ltc_only=False,
        last_updated=None,
        until=None,
        arch_filters=None,
        option="",
        kind=None,
        branch="",
    ):
        q: dict[str, object] = {"finished": True, "deleted": False}
        if usernames is not None:
            if len(usernames) == 1:
                q["args.username"] = usernames[0]
            else:
                q["args.username"] = {"$in": usernames}
        elif username:
            q["args.username"] = username
        if text:
            q["$text"] = {"$search": text}
        if ltc_only:
            q["tc_base"] = {"$gte": self.ltc_lower_bound}
        if success_only:
            q["is_green"] = True
        if yellow_only:
            q["is_yellow"] = True
        # A run last updated at `last_updated` or after, and before `until`.
        window = {}
        if last_updated is not None:
            window["$gte"] = last_updated
        if until is not None:
            window["$lt"] = until
        if window:
            q["last_updated"] = window
        if arch_filters is not None:
            q["args.arch_filter"] = {"$in": list(arch_filters)}
        if option:
            # A run whose engines start with the UCI option set: `Name=Value`
            # pairs separated by spaces, the name matched whole and whatever
            # its case, as UCI reads it. No index holds the options.
            name = {"$regex": f"(^| ){re.escape(option)}=", "$options": "i"}
            q["$or"] = [{"args.new_options": name}, {"args.base_options": name}]
        if kind is not None:
            q.update(RUN_KINDS[kind])
        if branch:
            # The branch or commit under test, matched whole. No index holds it.
            q["args.new_tag"] = branch
        return q

    def _finished_runs_hint_name(
        self,
        *,
        username="",
        usernames=None,
        text="",
        success_only=False,
        yellow_only=False,
        ltc_only=False,
    ):
        if text:
            return None
        if usernames is not None or username:
            return "finished_user_runs"
        elif success_only:
            return "finished_green_runs"
        elif yellow_only:
            return "finished_yellow_runs"
        elif ltc_only:
            return "finished_ltc_runs"
        return "finished_runs"

    def _find_finished_runs_rows(
        self, q, *, skip, limit, projection, hint, max_time_ms=None
    ):
        if hint not in self.get_runs_index_names():
            hint = None

        find_kwargs = {
            "skip": skip,
            "sort": [("last_updated", DESCENDING)],
            "projection": projection,
        }
        if limit is not None:
            find_kwargs["limit"] = limit
        if max_time_ms is not None:
            find_kwargs["max_time_ms"] = max_time_ms
        if hint:
            find_kwargs["hint"] = hint

        try:
            c = self.runs.find(q, **find_kwargs)
        except OperationFailure as e:
            print(
                f"RunDb.get_finished_runs: hint={hint!r} failed ({e}); retrying without hint",
                flush=True,
            )
            find_kwargs.pop("hint", None)
            c = self.runs.find(q, **find_kwargs)

        return list(c)

    def _find_finished_runs_with_query(
        self,
        q,
        *,
        skip,
        limit,
        projection,
        hint,
        max_count=None,
        max_time_ms=None,
    ):
        count_hint = hint if hint in self.get_runs_index_names() else None
        count_kwargs = {}
        if count_hint:
            count_kwargs["hint"] = count_hint
        if max_count is not None:
            count_kwargs["limit"] = max_count
        if max_time_ms is not None:
            count_kwargs["maxTimeMS"] = max_time_ms

        try:
            count = self.runs.count_documents(q, **count_kwargs)
        except ExecutionTimeout:
            # A count past its time bound is past it with any index.
            raise
        except OperationFailure as e:
            print(
                f"RunDb.get_finished_runs: hint={hint!r} failed ({e}); retrying without hint",
                flush=True,
            )
            count_kwargs.pop("hint", None)
            count = self.runs.count_documents(q, **count_kwargs)

        if max_count is not None and skip >= max_count:
            return [[], count]

        effective_limit = limit
        if max_count is not None:
            remaining = max(max_count - skip, 0)
            effective_limit = remaining if limit is None else min(limit, remaining)

        # Never hand Mongo a zero limit for capped paging.
        if max_count is not None and effective_limit <= 0:
            return [[], count]

        rows = self._find_finished_runs_rows(
            q,
            skip=skip,
            limit=effective_limit,
            projection=projection,
            hint=hint,
            max_time_ms=max_time_ms,
        )
        return [rows, count]

    @staticmethod
    def _finished_run_last_updated_sort_value(run):
        last_updated = run.get("last_updated")
        if isinstance(last_updated, datetime):
            return last_updated.timestamp()
        if isinstance(last_updated, int | float):
            return float(last_updated)
        return 0.0

    def _get_finished_runs_multi_username_hot_path(
        self,
        *,
        usernames,
        skip,
        limit,
        projection,
        success_only,
        yellow_only,
        ltc_only,
        last_updated,
        until,
        max_count,
    ):
        merge_window = max(skip + limit, 1)
        total_count = 0
        heap = []
        per_user_rows = []

        for username in usernames:
            q = self._build_finished_runs_query(
                username=username,
                success_only=success_only,
                yellow_only=yellow_only,
                ltc_only=ltc_only,
                last_updated=last_updated,
                until=until,
            )
            remaining_cap = None
            if max_count is not None:
                remaining_cap = max(max_count - total_count, 0)
                if remaining_cap == 0:
                    break
            rows, count = self._find_finished_runs_with_query(
                q,
                skip=0,
                limit=merge_window,
                projection=projection,
                hint="finished_user_runs",
                max_count=remaining_cap,
            )
            total_count += count
            if max_count is not None:
                total_count = min(total_count, max_count)
            if rows:
                per_user_rows.append(rows)
                row = rows[0]
                heapq.heappush(
                    heap,
                    (
                        -self._finished_run_last_updated_sort_value(row),
                        str(row.get("_id", "")),
                        len(per_user_rows) - 1,
                        0,
                    ),
                )

        merged_rows = []
        needed = skip + limit
        while heap and len(merged_rows) < needed:
            _, _, list_idx, row_idx = heapq.heappop(heap)
            row = per_user_rows[list_idx][row_idx]
            merged_rows.append(row)
            next_idx = row_idx + 1
            if next_idx < len(per_user_rows[list_idx]):
                next_row = per_user_rows[list_idx][next_idx]
                heapq.heappush(
                    heap,
                    (
                        -self._finished_run_last_updated_sort_value(next_row),
                        str(next_row.get("_id", "")),
                        list_idx,
                        next_idx,
                    ),
                )

        return [merged_rows[skip : skip + limit], total_count]

    def calc_itp(self, run):
        # Tests default to 100% base throughput, but we have several adjustments behind the scenes to get internal throughput.
        base_tp = run["args"]["throughput"]
        itp = base_tp = max(min(base_tp, 500), 1)  # Sanity check

        # The primary adjustment is derived from a power law of test TC relative to STC,
        # so that long TCs compromise between worse latency and chewing too many cores.
        tc_ratio = get_tc_ratio(run["args"]["tc"], run["args"]["threads"])
        if tc_ratio > 1:  # Don't boost VSTC tests
            # LTC/STC tc_ratio = 6, target latency ratio = 3/2,
            # --> LTC itp = 4 --> power = log(4)/log(6) ~ 0.774
            itp *= tc_ratio**0.774

        # Latency focus: max +100% bonus at 200k games
        # (At current default bounds, 200k games is a typical neutral-elo duration)
        add_bonus = min(count_games(run["results"]) / 200_000, 1.0)

        # Small bonus for high LLR (more for strong-gainer bounds)
        if sprt := run["args"].get("sprt"):
            if sprt.get("llr", 0.0) > 2.0:
                add_bonus += 0.1 + 0.1 * (sprt.get("elo0", 0.0) > 0.0)

        run["args"]["itp"] = itp * (1.0 + add_bonus)

    # Caps concurrent /api/request_task threadpool usage to
    # TASK_SEMAPHORE_SIZE (5) out of THREADPOOL_TOKENS (200).
    # Only 1 thread is active inside request_task_lock; the other 4
    # absorb arrival jitter.  195 tokens stay free for beat/update_task.
    # Derivation: docs/threading-model.md "Task scheduling throttle".
    task_semaphore = threading.Semaphore(TASK_SEMAPHORE_SIZE)

    def worker_cap(self, run, worker_info):
        # Estimate how many games a worker will be able to run
        # during the time interval determined by "self.task_duration".
        # Make sure the result is properly quantized and not zero.

        game_time = estimate_game_duration(run["args"]["tc"])
        concurrency = worker_info["concurrency"] // run["args"]["threads"]
        assert concurrency >= 1
        games = self.task_duration / game_time * concurrency
        if "sprt" in run["args"]:
            batch_size = 2 * run["args"]["sprt"].get("batch_size", 1)
            games = max(batch_size, batch_size * int(games / batch_size + 1 / 2))
        else:
            games = max(2, 2 * int(games / 2 + 1 / 2))
        return games

    def blocked_worker_message(self, worker_name, message, host_url):
        wrapped_message = textwrap.fill("Message: " + message, width=70)
        return f"""

**********************************************************************
Request_task: This worker has been blocked!
{wrapped_message}
You may possibly find more information at
{host_url}/actions?text=%22{worker_name}%22.
If you require help, feel free to contact the #fishtest-dev channel on
the Stockfish Discord server: https://discord.com/invite/awnh2qZfTT.
After fixing the issues you can unblock the worker at
{host_url}/workers/{worker_name}.
**********************************************************************
"""

    def request_task(self, worker_info):
        if self.task_semaphore.acquire(False):
            try:
                with self.request_task_lock:
                    return self.sync_request_task(worker_info)
            finally:
                self.task_semaphore.release()
        else:
            message = "Request_task: the server is currently too busy..."
            print(message, flush=True)
            return {"task_waiting": False, "info": message}

    def sync_request_task(self, worker_info):
        # We check if the worker has not been blocked.
        my_name = worker_name(worker_info, short=True)
        host_url = worker_info.get("host_url", "<host_url>")
        w = self.workerdb.get_worker(my_name)
        if w["blocked"]:
            # updates last_updated
            self.workerdb.update_worker(
                my_name, blocked=w["blocked"], message=w["message"]
            )
            error = self.blocked_worker_message(my_name, w["message"], host_url)
            return {"task_waiting": False, "error": error}
        # do not waste space in the db but also avoid side effects!
        worker_info = copy.copy(worker_info)
        worker_info.pop("host_url", None)

        # Now we see if a worker with the same name is already connected.
        now = datetime.now(UTC)
        my_name_long = worker_name(worker_info)
        unique_key = worker_info["unique_key"]
        with self.wtt_lock:
            if my_name in self.wtt_map:
                wtt_run_id, wtt_task_id = self.wtt_map[my_name]
                wtt_run = self.get_run(wtt_run_id)
                wtt_task = wtt_run["tasks"][wtt_task_id]
                if wtt_task["active"]:
                    task_name_long = worker_name(wtt_task["worker_info"])
                    wtt_task_unique_key = wtt_task["worker_info"]["unique_key"]
                    if unique_key != wtt_task_unique_key:
                        last_update = (now - wtt_task["last_updated"]).seconds
                        if last_update <= 120:
                            error = (
                                f'Request_task: There is already a worker running with name "{task_name_long}" '
                                f"which {last_update} seconds ago sent an update for task {str(wtt_run['_id'])}/{wtt_task_id} "
                                f'(my name is "{my_name_long}")'
                            )
                            print(error, flush=True)
                            return {"task_waiting": False, "error": error}

        # We see if the worker has reached the number of allowed connections from the same ip
        # address.
        with self.connections_lock:
            connections_limit = self.userdb.get_machine_limit(worker_info["username"])
            connections = self.connections_counter.get(worker_info["remote_addr"], 0)
            if connections >= connections_limit:
                error = "Request_task: Machine limit reached for user {}".format(
                    worker_info["username"]
                )
                print(error, flush=True)
                return {"task_waiting": False, "error": error}

        # Collect some data about the worker that will be used below.
        max_threads = int(worker_info["concurrency"])
        min_threads = int(worker_info.get("min_threads", 1))
        max_memory = int(worker_info.get("max_memory", 0))
        near_github_api_limit = worker_info["near_github_api_limit"]
        worker_arch = worker_info["worker_arch"]
        worker_compiler = worker_info["compiler"]

        # Now we sort the list of unfinished runs according to priority.
        last_run_id = self.worker_runs.get(my_name, {}).get("last_run", None)

        def priority(run):
            # We re-add the number of cores that were freed by this worker when the previous
            # task on this run finished. If we don't do this then this worker is likely to pick
            # up this run again, especially if it has many cores.
            adjusted_cores = run["cores"] + (
                max_threads if str(run["_id"]) == last_run_id else 0
            )

            # lower is better
            return (
                # Always consider the higher priority runs first
                -run["args"]["priority"],
                # Make sure all runs at this priority level get _some_ cores
                adjusted_cores > 0,
                # Try to match run["args"]["itp"].
                # The added term max_threads/2 is to mitigate granularity issues with large core workers.
                (adjusted_cores + max_threads / 2) / run["args"]["itp"],
            )

        # Use a local copy of (the sorted) unfinished runs list so that it does
        # not change under our nose.
        with self.unfinished_runs_lock:
            unfinished_runs = [self.get_run(run_id) for run_id in self.unfinished_runs]
        unfinished_runs = sorted(unfinished_runs, key=priority)

        # Now go through the sorted list of unfinished runs.
        # We will add a task to the first run that is suitable.

        run_found = False

        for run in unfinished_runs:
            run_id = str(run["_id"])

            if run["finished"]:
                continue

            if not run["approved"]:
                continue

            if run["args"]["threads"] > max_threads:
                continue

            if run["args"]["threads"] < min_threads:
                continue

            # Check if there aren't already enough workers
            # working on this run.
            committed_games = run["committed_games"]

            remaining = run["args"]["num_games"] - committed_games
            if remaining <= 0:
                continue

            # We check if the worker has reserved enough memory
            need_tt = 0
            need_tt += get_hash(run["args"]["new_options"])
            need_tt += get_hash(run["args"]["base_options"])
            need_tt *= max_threads // run["args"]["threads"]
            # Needed for fastchess with the fairly large UHO_Lichess_4852_v1.epd opening book
            need_base = 220
            # Needed for binaries
            need_base += 2 * 80
            # Needed for python
            need_base += 64
            # estimate another 12 per process, 16MB per thread, and 133+6MB for large and small net
            # Note that changes here need the corresponding worker change to STC_memory, which limits concurrency
            need_base += (
                2
                * (max_threads // run["args"]["threads"])
                * (12 + 139 + 31 * run["args"]["threads"])
            )

            if need_base + need_tt > max_memory:
                continue

            # GitHub API limit...
            if near_github_api_limit:
                have_binary = (
                    my_name in self.worker_runs and run_id in self.worker_runs[my_name]
                )
                if not have_binary:
                    continue

            # Limit the number of cores.
            # Currently this is only done for spsa.
            if "spsa" in run["args"]:
                limit_cores = 200000 / math.sqrt(len(run["args"]["spsa"]["params"]))
            else:
                limit_cores = 1000000  # infinity

            if run["cores"] > limit_cores:
                continue

            # check if we satisfy the arch filter
            arch_filter = run["args"].get("arch_filter", "")
            if arch_filter != "":
                arch_filter_re = self.compile_regex(arch_filter)
                try:
                    found = arch_filter_re.search(
                        worker_arch, timeout=ARCH_SEARCH_TIMEOUT
                    )
                    if found is None:
                        continue
                except Exception as e:
                    message = (
                        f"Matching {worker_arch} against {arch_filter} failed: {e}"
                    )
                    self.actiondb.log_message(
                        username="fishtest.system",
                        message=message,
                    )
                    print(
                        message,
                        flush=True,
                    )

            # check if we have the correct compiler
            compiler = run["args"].get("compiler", "")
            if compiler != "" and compiler != worker_compiler:
                continue

            # If we make it here, it means we have found a run
            # suitable for a new task.
            run_found = True
            break

        # If there is no suitable run, tell the worker.
        if not run_found:
            return {"task_waiting": False}

        # Now we create a new task for this run.
        run_id = str(run["_id"])
        with self.active_run_lock(run_id):
            # It may happen that the run we have selected is now finished or
            # has enough games.
            # Since this is very rare we just return instead of cluttering the
            # code with remedial actions.

            # First recompute "remaining" because the value computed above was not
            # synchronized.
            remaining = run["args"]["num_games"] - run["committed_games"]

            if run["finished"] or remaining <= 0:
                info = (
                    f"Request_task: alas the run {run_id} corresponding to the "
                    "assigned task no longer needs games. Please try again..."
                )
                print(info, flush=True)
                return {"task_waiting": False, "info": info}

            opening_offset = run["total_games"]

            if "sprt" in run["args"]:
                sprt_batch_size_games = 2 * run["args"]["sprt"]["batch_size"]
                remaining = sprt_batch_size_games * math.ceil(
                    remaining / sprt_batch_size_games
                )

            task_size = min(self.worker_cap(run, worker_info), remaining)
            task = {
                "num_games": task_size,
                "active": True,
                "worker_info": worker_info,
                "last_updated": datetime.now(UTC),
                "start": opening_offset,
                "stats": {
                    "wins": 0,
                    "losses": 0,
                    "draws": 0,
                    "crashes": 0,
                    "time_losses": 0,
                    "pentanomial": 5 * [0],
                },
            }
            run["tasks"].append(task)

            with self.connections_lock:
                remote_addr = worker_info["remote_addr"]
                if remote_addr in self.connections_counter:
                    self.connections_counter[remote_addr] += 1
                else:
                    self.connections_counter[remote_addr] = 1

            task_id = len(run["tasks"]) - 1

            run["workers"] += 1
            run["cores"] += task["worker_info"]["concurrency"]
            run["committed_games"] += task["num_games"]
            run["total_games"] += task["num_games"]

        # We give up the lock to avoid deadlock

        self.insert_in_wtt_map(run_id, task_id)

        self.buffer(run, priority=Prio.HIGH)

        # Cache some data. Currently we record the id's
        # the worker has seen, as well as the last id that was seen.
        with self.worker_runs_lock:
            if my_name not in self.worker_runs:
                self.worker_runs[my_name] = {}
            self.worker_runs[my_name][run_id] = True
            self.worker_runs[my_name]["last_run"] = run_id

        return {"run": run, "task_id": task_id}

    def finished_run_message(self, run):
        if "spsa" in run["args"]:
            return "SPSA tune finished"
        result = "unknown"
        if "sprt" in run["args"]:
            sprt = run["args"]["sprt"]
            result = sprt.get("state", "")
            elo_model = sprt["elo_model"]
            alpha = sprt["alpha"]
            beta = sprt["beta"]
            elo0 = sprt["elo0"]
            elo1 = sprt["elo1"]
            results = run["results"]
            a = SPRT_elo(
                results,
                alpha=alpha,
                beta=beta,
                elo0=elo0,
                elo1=elo1,
                elo_model=elo_model,
            )
            ret = f"Result:{result}"
            ret += f" Elo:{a['elo']:.2f}[{a['ci'][0]:.2f},{a['ci'][1]:.2f}]"
            ret += f" LOS:{a['LOS']:.0%}"
        else:
            results = run["results"]
            if "pentanomial" in results:
                elo, elo95, los = fishtest.stats.stat_util.get_elo(
                    results["pentanomial"]
                )
            else:
                WLD = [results["wins"], results["losses"], results["draws"]]
                elo, elo95, los = fishtest.stats.stat_util.get_elo(
                    [WLD[1], WLD[2], WLD[0]]
                )
            if run["is_green"]:
                result = "accepted"
            else:
                result = "rejected"

            ret = f"Result:{result}"
            ret += f" Elo:{elo:.2f}[{elo - elo95:.2f},{elo + elo95:.2f}]"
            ret += f" LOS:{los:.0%}"

        results = run["results"]
        pentanomial = results["pentanomial"]
        total = 2 * sum(pentanomial)
        ret += f" Games:{total} Ptnml:{str(pentanomial).replace(' ', '')}"
        return ret

    def handle_crash_or_time(self, run, task_id):
        task = run["tasks"][task_id]
        if crash_or_time(task):
            stats = task.get("stats", {})
            total = (
                stats.get("wins", 0) + stats.get("losses", 0) + stats.get("draws", 0)
            )
            if not total:
                return
            crashes = stats.get("crashes", 0)
            time_losses = stats.get("time_losses", 0)
            message = f"Time losses:{time_losses}({time_losses / total:.1%}) Crashes:{crashes}({crashes / total:.1%})"
            self.actiondb.crash_or_time(
                username=task["worker_info"]["username"],
                run=run,
                task_id=task_id,
                message=message,
            )

    def update_task(self, worker_info, run_id, task_id, stats, spsa_results):
        lock = self.active_run_lock(run_id)
        with lock:
            return self.sync_update_task(
                worker_info, run_id, task_id, stats, spsa_results
            )

    def sync_update_task(self, worker_info, run_id, task_id, stats, spsa_results):
        run = self.get_run(run_id)
        task = run["tasks"][task_id]
        update_time = datetime.now(UTC)

        error = ""

        num_games = count_games(stats)
        old_num_games = count_games(task["stats"]) if "stats" in task else 0
        spsa_games = count_games(spsa_results) if "spsa" in run["args"] else 0

        # First some sanity checks on the update
        # If something is wrong we return early.

        # task["active"]=True means that a worker should be working on this task.
        # Tasks are created as "active" and become "not active" when they
        # are finished, or when the worker goes offline.

        if not task["active"]:
            info = "Update_task: task {}/{} is not active".format(run_id, task_id)
            # Only log the case where the run is not yet finished,
            # otherwise it is expected behavior
            if not run["finished"]:
                print(info, flush=True)
            return {"task_alive": False, "info": info}

        # Guard against incorrect results

        if (
            num_games < old_num_games
            or (spsa_games > 0 and num_games <= 0)
            or (spsa_games > 0 and "stats" in task and num_games <= old_num_games)
        ) and error == "":
            error = "Update_task: task {}/{} has incompatible stats. ".format(
                run_id, task_id
            ) + "Before {}. Now {}. SPSA_games {}.".format(
                old_num_games, num_games, spsa_games
            )
        elif (
            num_games - old_num_games
        ) % 2 != 0 and error == "":  # the worker should only return game pairs
            error = "Update_task: odd number of games received for task {}/{}. Before {}. Now {}.".format(
                run_id, task_id, old_num_games, num_games
            )
        elif "sprt" in run["args"] and error == "":
            batch_size = 2 * run["args"]["sprt"].get("batch_size", 1)
            if num_games % batch_size != 0:
                error = "Update_task: the number of games received for task {}/{} is incompatible with the SPRT batch size".format(
                    run_id, task_id
                )

        if error != "":
            print(error, flush=True)
            self.set_inactive_task(task_id, run)
            return {"task_alive": False, "error": error}

        # The update seems fine.

        # Increment run results before overwriting task["stats"]

        for key, value in stats.items():
            if key == "pentanomial":
                run["results"][key] = [
                    x + y - z
                    for x, y, z in zip(
                        run["results"][key], value, task["stats"].get(key, [0] * 5)
                    )
                ]
            else:
                run["results"][key] += value - task["stats"].get(key, 0)

        # Update run["tasks"][task_id] (=task).

        task["stats"] = stats
        task["last_updated"] = update_time
        task["worker_info"] = worker_info  # updates rate, ARCH, nps

        if "spsa" in run["args"] and spsa_games == spsa_results["num_games"]:
            self.spsa_handler.update_spsa_data(run_id, task_id, spsa_results)

        if num_games >= task["num_games"]:
            self.set_inactive_task(task_id, run)
            # Record tasks with an excessive amount of crashes or time losses in the event log
            self.handle_crash_or_time(run, task_id)

        # Now update the current run.

        run["last_updated"] = update_time

        if "sprt" in run["args"]:
            sprt = run["args"]["sprt"]
            fishtest.stats.stat_util.update_SPRT(run["results"], sprt)

        # Stop the run if finished.

        if not is_undecided(run):
            self.stop_run(run_id)
            # stop run may not actually stop a run because of autopurging!
            if run["finished"]:
                self.actiondb.finished_run(
                    username=run["args"]["username"],
                    run=run,
                    message=self.finished_run_message(run),
                )
            # No need to update the db since it was already
            # done by stop_run.
            ret = {"task_alive": False}
        else:
            self.buffer(run)
            ret = {"task_alive": task["active"]}

        return ret

    def failed_task(self, run_id, task_id, message="Unknown reason"):
        run = self.get_run(run_id)
        task = run["tasks"][task_id]
        # Check if the worker is still working on this task.
        if not task["active"]:
            info = "Failed_task: task {}/{} is not active".format(run_id, task_id)
            print(info, flush=True)
            return {"task_alive": False, "info": info}
        # Mark the task as inactive.
        self.set_inactive_task(task_id, run)
        self.handle_crash_or_time(run, task_id)
        print(
            "Failed_task: failure for: {}/tests/view/{}, "
            "task_id: {}, worker: {}, reason: '{}'".format(
                self.base_url,
                run_id,
                task_id,
                worker_name(task["worker_info"]),
                message,
            ),
            flush=True,
        )
        self.actiondb.failed_task(
            username=task["worker_info"]["username"],
            run=run,
            task_id=task_id,
            message=message,
        )
        return {}

    def stop_run(self, run_id):
        """Stops a run and runs auto-purge if it was enabled
        - Used by the website and API for manually stopping runs
        - Called during /api/update_task:
          - for stopping SPRT runs if the test is accepted or rejected
          - for stopping a run after all games are finished
        """
        run = self.get_run(run_id)
        self.set_inactive_run(run)

        try:
            runs_schema.validate(run, limit=REPORT_LIMIT)
        except ValidationError as e:
            message = f"The run object {run_id} does not validate: {str(e)}"
            if "version" in run and run["version"] >= RUN_VERSION:
                print(message, flush=True)
                self.actiondb.log_message(
                    username="fishtest.system",
                    message=message,
                )
            else:
                print(
                    f"{message} (this is likely not an error as the run object has an older version)",
                    flush=True,
                )

        # Auto-purge runs here. This may revive the run.
        if run["args"].get("auto_purge", False) and "spsa" not in run["args"]:
            message = self.purge_run(run)
            self.actiondb.purge_run(
                username=run["args"]["username"],
                run=run,
                message=(
                    f"Auto purge (not performed): {message}"
                    if message
                    else "Auto purge"
                ),
            )
            if message == "":
                print("Run {} was auto-purged".format(str(run_id)), flush=True)
            else:
                print(
                    "Run {} was not auto-purged. Message: {}.".format(
                        str(run_id), message
                    ),
                    flush=True,
                )

    def approve_run(self, run_id, approver):
        run = self.get_run(run_id)
        if run is None:
            return None, f"Run {str(run_id)} not found!"
        # Can't self approve
        if run["args"]["username"] == approver:
            return None, f"Run {str(run_id)}: Self approval is disabled!"
        # Only one approval per run
        with self.active_run_lock(run_id):
            if not run["approved"]:
                run["approved"] = True
                run["approver"] = approver
                self.buffer(run, priority=Prio.SAVE_NOW)
                return run, f"Run {str(run_id)} approved"
            else:
                return None, f"Run {str(run_id)} already approved!"

    def purge_run(self, run, p=0.001, res=7.0, iters=1):
        # Only purge finished runs
        if not run["finished"]:
            return "Can only purge completed run"

        now = datetime.now(UTC)
        if "start_time" not in run or (now - run["start_time"]).days > 30:
            return "Run too old to be purged"
        # Do not revive failed runs
        if run.get("failed", False):
            return "You cannot purge a failed run"
        message = "No bad workers"

        tasks = copy.copy(run["tasks"])

        for task_id, task in enumerate(tasks):
            if "bad" in task:
                continue
            # Special cases: crashes or time losses.
            if crash_or_time(task):
                message = ""
                # The residual or residual color may not have been set yet
                self.set_bad_task(task_id, run, residual=10.0, residual_color="red")

        chi2 = get_chi2(run["tasks"])
        bad_workers = get_bad_workers(
            run["tasks"],
            cached_chi2=chi2,
            p=p,
            res=res,
            iters=iters - 1 if message == "" else iters,
        )
        tasks = copy.copy(run["tasks"])
        for task_id, task in enumerate(tasks):
            if "bad" in task:
                continue
            if task["worker_info"]["unique_key"] in bad_workers:
                message = ""
                residual = chi2["residual"].get(
                    task["worker_info"]["unique_key"], float("inf")
                )
                residual_color = residual_to_color(residual, chi2)
                self.set_bad_task(
                    task_id, run, residual=residual, residual_color=residual_color
                )
        if message == "":
            results = compute_results(run)
            run["results"] = results
            if "sprt" in run["args"] and "state" in run["args"]["sprt"]:
                fishtest.stats.stat_util.update_SPRT(results, run["args"]["sprt"])

            if is_undecided(run):
                self.set_active_run(run)
            else:
                flags = compute_flags(run)
                run.update(flags)
                self.buffer(run, priority=Prio.SAVE_NOW)
        return message
