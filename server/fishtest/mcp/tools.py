"""What each MCP tool reads: one function per tool over `RunDb`.

Each function takes the run database and the tool's arguments, already checked
against the tool's contract, and returns the structured result the contract
describes. The server runs them in the threadpool, as every blocking `rundb`
read runs. A run the arguments name and the database does not hold is a
`ToolRefusal`, which the server answers as a tool error, as `/api/get_run`
answers 404.

The arguments are JSON values: an integer argument may arrive as `1.0`, which
JSON Schema counts as an integer, so a page number is read with `int()`.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

import regex
from bson import ObjectId
from pymongo import DESCENDING
from pymongo.errors import ExecutionTimeout

from fishtest.api import ACTIONS_QUERY_TIME_MAX_MS
from fishtest.constants import supported_arches
from fishtest.http.template_helpers import (
    build_contributors_summary,
    game_statistics,
)
from fishtest.mcp.contracts import (
    ACTION_FIELDS,
    ACTION_GROUPS_MAX,
    ACTIONS_LIMIT_DEFAULT,
    ACTIVE_RUNS_PAGE_SIZE,
    CONTRIBUTORS_PAGE_SIZE,
    FINISHED_RUNS_PAGE_SIZE,
    NETWORKS_PAGE_SIZE,
    RELATED_RUNS_MAX,
    RELATED_WINDOW_DAYS,
    RELATIONS,
    TEXT_MAX,
    THROUGHPUT_SHARE_SINCE,
    WORKERS_PAGE_SIZE,
)
from fishtest.rundb import ARCH_SEARCH_TIMEOUT, RUN_KINDS
from fishtest.schemas import bson_numbers
from fishtest.stats.LLRcalc import regularize
from fishtest.stats.stat_util import SPRT_elo, bayeselo_to_elo, draw_elo_calc
from fishtest.stats.stat_util import get_elo as get_elo_estimate
from fishtest.util import get_chi2, residual_to_color, worker_name
from fishtest.views import sort_contributors
from fishtest.views_helpers import sanitize_quotation_marks

# The largest skip MongoDB reads, a signed 64-bit integer: a page past it is
# past the last page, as any page past the last is.
SKIP_MAX = 2**63 - 1


class ToolRefusal(Exception):
    """A call its contract admits that names something the server does not hold."""


_RUN_ARGS = (
    "username",
    "new_tag",
    "base_tag",
    "tc",
    "new_tc",
    "threads",
    "book",
    "new_options",
    "base_options",
    "num_games",
    "info",
    "tests_repo",
    "resolved_new",
    "resolved_base",
    "arch_filter",
    "compiler",
    "priority",
)
_RUN_FIELDS = (
    "approved",
    "finished",
    "deleted",
    "failed",
    "is_green",
    "is_yellow",
    "workers",
    "cores",
)
_RESULT_FIELDS = ("wins", "losses", "draws", "crashes", "time_losses")
_SPRT_FIELDS = (
    "elo0",
    "elo1",
    "elo_model",
    "state",
    "llr",
    "lower_bound",
    "upper_bound",
)
RUN_PROJECTION = {"tasks": 0, "bad_tasks": 0, "args.spsa.param_history": 0}


def _count(value: Any) -> int | None:
    # A count stored as a string of digits, as runs of 2013 hold it, is that
    # count; a negative one, as the worker counters an accounting drift left on
    # runs of 2024, is no count at all.
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


# The first time every run stores its throughput as a share of cores.
_SHARE_SINCE = datetime.fromisoformat(THROUGHPUT_SHARE_SINCE).replace(tzinfo=UTC)


def _share(run: dict[str, Any]) -> int | None:
    # A run's throughput as the share of cores it asks for: a run started
    # before the share replaced games per hour stores that unit, and a
    # negative value is no share.
    if run["start_time"] < _SHARE_SINCE:
        return None
    return _count(run["args"].get("throughput"))


def _commit(value: Any) -> str | None:
    # A resolved commit stored as a one-element list, as runs of 2013 hold it,
    # is that commit.
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value if isinstance(value, str) else None


def _set(value: Any) -> str | None:
    # A worker restriction stored empty restricts nothing.
    return value if isinstance(value, str) and value else None


# The arguments of `search_actions` that select events by one indexed field.
EVENT_FIELDS = ("run_id", "username", "action")


# How a stored field is read where runs written over the years differ.
_READERS = {
    "threads": _count,
    "num_games": _count,
    "workers": _count,
    "cores": _count,
    "resolved_new": _commit,
    "resolved_base": _commit,
    "arch_filter": _set,
    "compiler": _set,
}


def _published(document: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    # A field a reader cannot read is left out: an optional one, so the run is
    # published without it, or a required one, so the contract refuses the run.
    fields = {}
    for key in keys:
        if key in document:
            value = _READERS.get(key, lambda stored: stored)(document[key])
            if value is not None:
                fields[key] = value
    return fields


@lru_cache(maxsize=1000)
def admitted_arches(arch_filter: str) -> tuple[str, ...] | None:
    """Return the supported arches `arch_filter` admits, as the scheduler reads it.

    The scheduler searches a run's filter in a worker's arch and skips the
    run only where the search finds nothing, so an arch whose search runs past
    `ARCH_SEARCH_TIMEOUT` is admitted. None for a filter `regex` does not
    compile. Runs share a few filters, so each one is searched once.
    """
    try:
        pattern = regex.compile(arch_filter)
    except regex.error:
        return None
    admitted = []
    for arch in supported_arches:
        try:
            found = pattern.search(arch, timeout=ARCH_SEARCH_TIMEOUT) is not None
        except TimeoutError:
            found = True
        if found:
            admitted.append(arch)
    return tuple(admitted)


def run_summary(run: dict[str, Any]) -> dict[str, Any]:
    """Return what the `get_run` contract publishes of a run document."""
    args = run["args"]
    results = run["results"]
    summary = {
        "run_id": str(run["_id"]),
        **_published(args, _RUN_ARGS),
        "start_time": str(run["start_time"]),
        "last_updated": str(run["last_updated"]),
        **_published(run, _RUN_FIELDS),
        "results": {key: results[key] for key in _RESULT_FIELDS if key in results},
    }
    share = _share(run)
    if share is not None:
        summary["throughput"] = share
    if "arch_filter" in summary:
        arches = admitted_arches(summary["arch_filter"])
        if arches is not None:
            summary["arches"] = list(arches)
    if "pentanomial" in results:
        summary["results"]["pentanomial"] = list(results["pentanomial"])
    if "sprt" in args:
        sprt = args["sprt"]
        summary["sprt"] = {key: sprt[key] for key in _SPRT_FIELDS if key in sprt}
    if "spsa" in args:
        spsa = args["spsa"]
        summary["spsa"] = {
            "iter": spsa["iter"],
            "num_iter": spsa["num_iter"],
            "params": len(spsa["params"]),
        }
    return summary


def _held_run(rundb: Any, run_id: str) -> dict[str, Any]:
    run = rundb.get_run(run_id)
    if run is None:
        msg = f"The run {run_id} does not exist"
        raise ToolRefusal(msg)
    return run


def get_run(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    return run_summary(_held_run(rundb, arguments["run_id"]))


# A run page a run's info links, as the run page's own address ends.
_RUN_LINK = regex.compile(r"tests/view/([a-f0-9]{24})")
# The runs a run's info links that are read: a few, as a test names its STC
# test or the test it reruns.
LINKS_READ = 20


def _branch(args: dict[str, Any]) -> str | None:
    # The branch a run tests, where it is not the run's base: a test of
    # master against master names no branch of its own.
    branch = args.get("new_tag")
    if not isinstance(branch, str) or branch == args.get("base_tag"):
        return None
    return branch


def _relations(run: dict[str, Any], other: dict[str, Any]) -> list[str]:
    # What `other` is to `run`, in the order RELATIONS names them; the
    # relations read among the author's runs hold for the author's alone.
    run_id, other_id = str(run["_id"]), str(other["_id"])
    args, other_args = run["args"], other["args"]
    own = other_args.get("username") == args.get("username")
    commit = _commit(args.get("resolved_new"))
    branch = _branch(args)
    same_commit = (
        own and commit is not None and _commit(other_args.get("resolved_new")) == commit
    )
    held = {
        "same_commit": same_commit,
        "same_branch": own
        and not same_commit
        and branch is not None
        and other_args.get("new_tag") == branch,
        "rescheduled_from": run.get("rescheduled_from") == other_id,
        "rescheduled_as": own and other.get("rescheduled_from") == run_id,
        "linked": other_id in _RUN_LINK.findall(args.get("info", "")),
        "linking": own and run_id in _RUN_LINK.findall(other_args.get("info", "")),
    }
    return [relation for relation in RELATIONS if held[relation]]


def list_related_runs(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    run_id = arguments["run_id"]
    run = _held_run(rundb, run_id)
    args = run["args"]
    # The runs a reschedule or a link names, by id, whoever wrote them.
    named = list(dict.fromkeys(_RUN_LINK.findall(args.get("info", ""))))[:LINKS_READ]
    if "rescheduled_from" in run:
        named.append(run["rescheduled_from"])
    named_ids = [ObjectId(other) for other in named if other != run_id]
    # The author's runs within the window: the index on an author's runs
    # reads that range alone, and each clause selects among it.
    window = timedelta(days=RELATED_WINDOW_DAYS)
    clauses: list[dict[str, Any]] = [
        {"rescheduled_from": run_id},
        {"args.info": {"$regex": f"tests/view/{run_id}"}},
    ]
    commit = _commit(args.get("resolved_new"))
    if commit is not None:
        clauses.append({"args.resolved_new": commit})
    branch = _branch(args)
    if branch is not None:
        clauses.append({"args.new_tag": branch})
    authored = {
        "args.username": args["username"],
        "last_updated": {
            "$gte": run["start_time"] - window,
            "$lt": run["start_time"] + window,
        },
        "_id": {"$ne": run["_id"]},
        "$or": clauses,
    }
    found: dict[str, dict[str, Any]] = {}
    try:
        for query in ({"_id": {"$in": named_ids}}, authored):
            for other in rundb.runs.find(
                query, RUN_PROJECTION, max_time_ms=ACTIONS_QUERY_TIME_MAX_MS
            ):
                found[str(other["_id"])] = other
    except ExecutionTimeout as e:
        msg = (
            f"Reading the runs related to {run_id} took longer than"
            f" {ACTIONS_QUERY_TIME_MAX_MS} ms"
        )
        raise ToolRefusal(msg) from e
    rows = [
        {"relation": relation, "run": run_summary(other)}
        for other in sorted(found.values(), key=lambda r: r["_id"], reverse=True)
        for relation in _relations(run, other)
    ]
    return {"run_id": run_id, "runs": rows[:RELATED_RUNS_MAX]}


# A word, or a phrase in double quotes, each after an optional minus.
_SEARCH_TERM = regex.compile(r'-?"[^"]*"|-?\S+')


def words_query(text: str, fields: tuple[str, ...]) -> dict[str, Any]:
    """Return the MongoDB filter of the documents `text` finds in `fields`.

    Read as a page's search box reads it: a document matches where a field
    holds any of the words, whole and whatever their case, or a phrase in
    double quotes, typographic ones included, as written; a word or a phrase
    after a minus excludes what holds it. No index is read, so the caller
    bounds the documents first.
    """
    wanted, unwanted = [], []
    for term in _SEARCH_TERM.findall(sanitize_quotation_marks(text)):
        negated = term.startswith("-")
        term = term.removeprefix("-")
        if len(term) > 1 and term.startswith('"') and term.endswith('"'):
            pattern = regex.escape(term[1:-1].strip())
        else:
            # Whole: neither preceded nor followed by a word character, which
            # also holds a word that starts or ends with punctuation.
            pattern = rf"(?<!\w){regex.escape(term)}(?!\w)" if term else ""
        if pattern:
            (unwanted if negated else wanted).append(pattern)

    def held(pattern: str) -> list[dict[str, Any]]:
        # An escape leaves a NUL as it is, which MongoDB refuses in a pattern,
        # and matches one written as \x00.
        pattern = pattern.replace("\x00", r"\x00")
        return [{field: {"$regex": pattern, "$options": "i"}} for field in fields]

    query: dict[str, Any] = {}
    if wanted:
        query["$or"] = [clause for pattern in wanted for clause in held(pattern)]
    if unwanted:
        query["$nor"] = [clause for pattern in unwanted for clause in held(pattern)]
    return query


def list_active_runs(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # Newest first by id, an order no update moves, so a page holds the runs
    # it held a moment before, less those that finished.
    query: dict[str, Any] = {"finished": False}
    if "username" in arguments:
        query["args.username"] = arguments["username"]
    if "kind" in arguments:
        query.update(RUN_KINDS[arguments["kind"]])
    if "branch" in arguments:
        query["args.new_tag"] = arguments["branch"]
    if "text" in arguments:
        query |= words_query(arguments["text"], ("args.info", "args.new_tag"))
    page = int(arguments.get("page", 1))
    size = int(arguments.get("limit", ACTIVE_RUNS_PAGE_SIZE))
    runs = (
        rundb.runs.find(query, RUN_PROJECTION)
        .sort("_id", DESCENDING)
        .skip(min((page - 1) * size, SKIP_MAX))
        .limit(size)
    )
    return {
        "page": page,
        "total": rundb.runs.count_documents(query),
        "runs": [run_summary(run) for run in runs],
    }


def _moment(arguments: dict[str, Any], key: str) -> datetime | None:
    # A time the contract admits, read in UTC where it names no offset. The
    # pattern admits a day no month holds, such as 2026-02-30.
    if key not in arguments:
        return None
    try:
        moment = datetime.fromisoformat(arguments[key])
    except ValueError as e:
        msg = f"{key} names a day the calendar does not hold"
        raise ToolRefusal(msg) from e
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def list_finished_runs(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    page = int(arguments.get("page", 1))
    size = int(arguments.get("limit", FINISHED_RUNS_PAGE_SIZE))
    filters = {
        "username": arguments.get("username", ""),
        # Read as the finished-runs page reads its search box.
        "text": sanitize_quotation_marks(arguments.get("text", "")),
        "success_only": arguments.get("success_only", False),
        "yellow_only": arguments.get("yellow_only", False),
        "ltc_only": arguments.get("ltc_only", False),
        # A window on the time each index sorts the runs by.
        "last_updated": _moment(arguments, "since"),
        "until": _moment(arguments, "until"),
        "option": arguments.get("option", ""),
        "kind": arguments.get("kind"),
        "branch": arguments.get("branch", ""),
    }
    bound = {"max_time_ms": ACTIONS_QUERY_TIME_MAX_MS}
    try:
        arch_filters = None
        if "arch" in arguments:
            # Each filter the window's runs set is searched once, as the
            # scheduler searches it, and MongoDB pages the runs that set one
            # admitting the arch.
            stored = rundb.get_finished_runs_arch_filters(**filters, **bound)
            arch_filters = [
                arch_filter
                for arch_filter in stored
                if arguments["arch"] in (admitted_arches(arch_filter) or ())
            ]
            if not arch_filters:
                return {"page": page, "total": 0, "runs": []}
        runs, total = rundb.get_finished_runs(
            skip=min((page - 1) * size, SKIP_MAX),
            limit=size,
            arch_filters=arch_filters,
            **filters,
            **bound,
        )
    except ExecutionTimeout as e:
        raise ToolRefusal(_past_time_bound(arguments)) from e
    return {"page": page, "total": total, "runs": [run_summary(run) for run in runs]}


# The window a listing past its time bound names. An arch, option or text
# filter reads every run the window holds, and on DEV's 170,000 runs a month
# of them reads within the bound with any of the three.
RETRY_WINDOW = timedelta(days=30)


def _past_time_bound(arguments: dict[str, Any]) -> str:
    # A window to retry with, and how to read the runs before it: a client
    # retries a refusal that names its next call.
    bound = f"The listing took longer than {ACTIONS_QUERY_TIME_MAX_MS} ms"
    if "since" in arguments:
        return f"{bound}; a later since or an earlier until narrows the runs it reads"
    since = (datetime.now(UTC) - RETRY_WINDOW).date().isoformat()
    return (
        f"{bound}; since and until bound the runs it reads: retry with"
        f" since={since}, a month back, and read the month before it with"
        f" until={since}"
    )


def _version(value: Any) -> str | None:
    # A version stored as a list of numbers, written with dots.
    if isinstance(value, list) and value and all(isinstance(n, int) for n in value):
        return ".".join(map(str, value))
    return None


def worker_row(machine: dict[str, Any]) -> dict[str, Any]:
    """Return what `list_active_workers` publishes of a worker playing a task.

    `machine` is a row of `RunDb.get_machines`: the worker's info, the task's
    run, index and last update. A field left unset is left out.
    """
    last_updated = machine["last_updated"]
    row = {
        "name": worker_name(machine, short=True),
        "username": machine["username"],
        "country_code": machine.get("country_code"),
        "cores": machine["concurrency"],
        "nps": machine.get("nps"),
        "max_memory": machine.get("max_memory"),
        "system": machine.get("uname"),
        "arch": machine.get("worker_arch"),
        "compiler": machine.get("compiler"),
        "compiler_version": _version(machine.get("gcc_version")),
        "python_version": _version(machine.get("python_version")),
        "version": machine.get("version"),
        "modified": machine.get("modified"),
        "run_id": str(machine["run"]["_id"]),
        "task_id": machine["task_id"],
        "last_updated": None if last_updated is None else str(last_updated),
    }
    return {key: value for key, value in row.items() if value is not None}


def list_active_workers(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # The machines page's own read: on a secondary instance, every unfinished
    # run's tasks, cached for a few seconds, so the page and the calls made
    # within those seconds share one query.
    machines = sorted(
        rundb.get_machines(), key=lambda m: (str(m["run"]["_id"]), m["task_id"])
    )
    # The most recently updated first, a task never updated last.
    machines.sort(
        key=lambda m: (m["last_updated"] is not None, m["last_updated"] or 0),
        reverse=True,
    )
    rows = [worker_row(machine) for machine in machines]
    for key in ("username", "arch", "run_id"):
        if key in arguments:
            rows = [row for row in rows if row.get(key) == arguments[key]]
    page = int(arguments.get("page", 1))
    start = (page - 1) * WORKERS_PAGE_SIZE
    return {
        "page": page,
        "total": len(rows),
        "cores": sum(row["cores"] for row in rows),
        "workers": rows[start : start + WORKERS_PAGE_SIZE],
    }


def network_row(net: dict[str, Any]) -> dict[str, Any]:
    """Return what `list_networks` publishes of a stored net.

    Its upload time is its id's, as the nets page shows it, and a net no
    master commit uses is published as such.
    """
    row = {
        "name": net["name"],
        "user": net["user"],
        "uploaded": str(net["_id"].generation_time),
        "downloads": net["downloads"],
        "is_master": net.get("is_master", False),
    }
    for key in ("first_test", "last_test"):
        if key in net:
            row[key] = {"date": str(net[key]["date"]), "run_id": net[key]["id"]}
    return row


def _tested_as(args: dict[str, Any]) -> dict[str, str]:
    # Each net a run tests, as its new net, its base net, or both.
    new, base = set(args.get("new_nets", ())), set(args.get("base_nets", ()))
    return {
        name: "both"
        if name in new and name in base
        else "new"
        if name in new
        else "base"
        for name in new | base
    }


def list_networks(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    query: dict[str, Any] = {}
    tested: dict[str, str] = {}
    if "run_id" in arguments:
        run = rundb.get_run(arguments["run_id"])
        tested = {} if run is None else _tested_as(run["args"])
        query["name"] = {"$in": sorted(tested)}
    if "name" in arguments:
        names = [arguments["name"]]
        if "run_id" in arguments:
            names = [name for name in names if name in tested]
        query["name"] = {"$in": names}
    if "user" in arguments:
        query["user"] = arguments["user"]
    if arguments.get("master_only", False):
        query["is_master"] = True
    page = int(arguments.get("page", 1))
    nets = (
        rundb.nndb.find(query, {"nn": 0})
        .sort("_id", DESCENDING)
        .skip(min((page - 1) * NETWORKS_PAGE_SIZE, SKIP_MAX))
        .limit(NETWORKS_PAGE_SIZE)
    )
    rows = []
    for net in nets:
        row = network_row(net)
        if net["name"] in tested:
            row["tested_as"] = tested[net["name"]]
        rows.append(row)
    return {"page": page, "total": rundb.nndb.count_documents(query), "networks": rows}


def _finite(value: Any) -> float | None:
    # A statistic JSON can write: neither NaN nor infinite.
    value = float(value)
    return value if math.isfinite(value) else None


def _names_worker(task: dict[str, Any]) -> bool:
    # Whether a task's worker info holds what a worker's name is made of.
    info = task.get("worker_info", {})
    return all(key in info for key in ("username", "concurrency", "unique_key"))


def run_consistency(run: dict[str, Any]) -> dict[str, Any]:
    """Return the chi-squared test of a run's workers and each worker's row.

    The test is the tasks page's, `util.get_chi2` over the tasks a worker
    played and kept, each worker keyed by its unique key; a task stopped as
    bad counts in `bad_tasks` alone. A task whose worker info lacks what
    names the worker is passed over. The workers are ordered the most deviant
    first: by residual, an infinite one first, then those the test does not
    read, by name.
    """
    tasks = [
        task for task in run.get("tasks", []) if _names_worker(task) and "stats" in task
    ]
    chi2 = get_chi2(tasks)
    workers: dict[str, dict[str, Any]] = {}

    def row(info: dict[str, Any]) -> dict[str, Any]:
        return workers.setdefault(
            info["unique_key"],
            {
                "name": worker_name(info, short=True),
                "username": info["username"],
                "tasks": 0,
                "games": 0,
                "crashes": 0,
                "time_losses": 0,
                "bad_tasks": 0,
            },
        )

    for task in tasks:
        if "bad" in task:
            # Its kept copy is zeroed; bad_tasks holds what it played.
            continue
        stats, worker = task["stats"], row(task["worker_info"])
        worker["tasks"] += 1
        worker["games"] += sum(stats.get(key, 0) for key in ("wins", "losses", "draws"))
        worker["crashes"] += stats.get("crashes", 0)
        worker["time_losses"] += stats.get("time_losses", 0)
    for task in run.get("bad_tasks", []):
        if _names_worker(task):
            row(task["worker_info"])["bad_tasks"] += 1
    for key, residual in chi2["residual"].items():
        if key in workers:
            workers[key]["residual_color"] = residual_to_color(residual, chi2)
            if (finite := _finite(residual)) is not None:
                workers[key]["residual"] = finite

    def deviance(worker: dict[str, Any]) -> tuple[bool, float, str]:
        # A residual is capped at 0 from below, so a worker the test does not
        # read sorts after every worker it reads, whatever their residuals.
        if "residual_color" not in worker:
            return (True, 0.0, worker["name"])
        return (False, -worker.get("residual", math.inf), worker["name"])

    found = {"run_id": str(run["_id"]), "dof": int(chi2["dof"])}
    if (statistic := _finite(chi2["chi2"])) is not None:
        found |= {
            "chi2": statistic,
            "p": float(chi2["p"]),
            "z_95": float(chi2["z_95"]),
            "z_99": float(chi2["z_99"]),
        }
    found["rows"] = sorted(workers.values(), key=deviance)
    return found


def get_run_consistency(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    run_id = arguments["run_id"]
    run = _held_run(rundb, run_id)
    if "spsa" in run["args"]:
        msg = (
            f"The run {run_id} is an SPSA tune, whose workers play different"
            " parameters, so no test compares their results"
        )
        raise ToolRefusal(msg)
    found = run_consistency(run)
    rows = found.pop("rows")
    page = int(arguments.get("page", 1))
    start = (page - 1) * WORKERS_PAGE_SIZE
    return found | {
        "page": page,
        "total": len(rows),
        "workers": rows[start : start + WORKERS_PAGE_SIZE],
    }


# The time a user's workers never played at, as the user cache stores it.
NEVER = datetime.min.replace(tzinfo=UTC)


def contributor_row(user: dict[str, Any], rank: int) -> dict[str, Any]:
    """Return what `list_contributors` publishes of a user cache entry."""
    row = {
        "rank": rank,
        "username": user["username"],
        **{
            key: int(user.get(key, 0))
            for key in ("cpu_hours", "games", "games_per_hour", "tests")
        },
    }
    if user.get("last_updated", NEVER) != NEVER:
        row["last_updated"] = str(user["last_updated"])
    if user.get("tests_repo"):
        row["tests_repo"] = user["tests_repo"]
    return row


def list_contributors(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # The page's read: every entry of the cache, sorted here.
    userdb = rundb.userdb
    cache = userdb.top_month if arguments.get("monthly", False) else userdb.user_cache
    users = list(cache.find({}, {"_id": 0}))
    sort_contributors(users, arguments.get("order", "cpu_hours"))
    rows = [contributor_row(user, rank) for rank, user in enumerate(users, 1)]
    if "username" in arguments:
        rows = [row for row in rows if row["username"] == arguments["username"]]
    page = int(arguments.get("page", 1))
    start = (page - 1) * CONTRIBUTORS_PAGE_SIZE
    summary = build_contributors_summary(users)
    return {
        "summary": {key: int(value) for key, value in summary.items()},
        "page": page,
        "total": len(rows),
        "contributors": rows[start : start + CONTRIBUTORS_PAGE_SIZE],
    }


def get_elo(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    run_id = arguments["run_id"]
    run = _held_run(rundb, run_id)
    if "spsa" in run["args"]:
        msg = f"The run {run_id} is an SPSA tune, which has no Elo estimate"
        raise ToolRefusal(msg)
    return elo_estimate(run)


def elo_estimate(run: dict[str, Any]) -> dict[str, Any]:
    """Return what the `get_elo` contract publishes of a test run.

    An SPRT test's estimate in its Elo model, with its bounds and its
    log-likelihood ratio, or a fixed-games test's logistic Elo, from its
    pentanomial where it holds one, as the run page shows it. A BayesElo
    test's estimate is logistic Elo, beside its bounds converted at the draw
    Elo of its games, the bounds its estimate and its log-likelihood ratio
    are read against. A test that has played no game is a `ToolRefusal`.
    """
    if not _played(run["results"]):
        # The estimator reads no game as 0 +- 1200 in a fixed-games test and as
        # 0 +- 1000 in an SPRT test, which says nothing either way.
        msg = f"The run {run['_id']} has played no game, so it has no Elo estimate"
        raise ToolRefusal(msg)
    if "sprt" not in run["args"]:
        return _fixed_games_estimate(run)
    results, sprt = run["results"], run["args"]["sprt"]
    elo_model = sprt.get("elo_model", "BayesElo")
    elo0, elo1 = sprt["elo0"], sprt["elo1"]
    try:
        if elo_model == "BayesElo":
            # SPRT_elo reads a BayesElo test in logistic Elo, its bounds
            # converted so, and the record names the model its numbers are in.
            trinomial = [results.get(key, 0) for key in ("losses", "draws", "wins")]
            draw_elo = draw_elo_calc(regularize(trinomial))
            elo0, elo1 = (bayeselo_to_elo(bound, draw_elo) for bound in (elo0, elo1))
            elo_model = "logistic"
        estimate = SPRT_elo(
            results,
            alpha=sprt["alpha"],
            beta=sprt["beta"],
            elo0=elo0,
            elo1=elo1,
            elo_model=elo_model,
        )
    except ArithmeticError as e:
        # Bounds the estimator cannot read, such as an elo0 above elo1 on a run
        # of 2014, drive it past every float.
        msg = (
            f"The Elo estimate of the run {run['_id']} cannot be computed from its"
            f" bounds, elo0 {sprt['elo0']} and elo1 {sprt['elo1']}"
        )
        raise ToolRefusal(msg) from e
    return {
        "run_id": str(run["_id"]),
        "elo_model": elo_model,
        "elo0": elo0,
        "elo1": elo1,
        "LLR": float(estimate["LLR"]),
        "lower_bound": float(estimate["a"]),
        "upper_bound": float(estimate["b"]),
        "elo": float(estimate["elo"]),
        "ci": [float(bound) for bound in estimate["ci"]],
        "LOS": float(estimate["LOS"]),
    }


def _counts(results: dict[str, Any]) -> list[int]:
    # The pentanomial where the run holds one, the trinomial where it does not.
    if "pentanomial" in results:
        return list(results["pentanomial"])
    return [results["losses"], results["draws"], results["wins"]]


def _played(results: dict[str, Any]) -> bool:
    return any(_counts(results))


def _fixed_games_estimate(run: dict[str, Any]) -> dict[str, Any]:
    elo, margin, los = get_elo_estimate(_counts(run["results"]))
    return {
        "run_id": str(run["_id"]),
        "elo_model": "logistic",
        "elo": float(elo),
        "ci": [float(elo - margin), float(elo + margin)],
        "LOS": float(los),
    }


def _model(
    elo: tuple[float, float, float], low: float, high: float, normalized: float
) -> dict[str, Any]:
    estimate, margin, los = elo
    return {
        "elo": estimate,
        "ci": [estimate - margin, estimate + margin],
        "LOS": los,
        "normalized_elo": normalized,
        "normalized_ci": [low, high],
    }


def run_stats(run: dict[str, Any]) -> dict[str, Any]:
    """Return what the `get_run_stats` contract publishes of a test run.

    The numbers are the stats page's, `game_statistics` over the run's
    results; a statistic the results leave undefined is a `ToolRefusal`.
    """
    results = run["results"]
    tri, pent = game_statistics(results)
    stats: dict[str, Any] = {
        "run_id": str(run["_id"]),
        "games": int(tri["games3"]),
        "draw_ratio": tri["draw_ratio"],
        "draw_elo": draw_elo_calc(tri["results3_"]),
        "trinomial": _model(
            get_elo_estimate(tri["results3_"]),
            tri["nelo3_l"],
            tri["nelo3_u"],
            tri["nelo3"],
        ),
    }
    if pent:
        stats["pentanomial"] = _model(
            get_elo_estimate(pent["results5_"]),
            pent["nelo5_l"],
            pent["nelo5_u"],
            pent["nelo5"],
        ) | {
            "pairs": int(pent["n5"]),
            "draw_ratio": pent["draw_ratio"],
            "rms_bias": pent["rms_bias"],
            "rms_bias_elo": pent["rms_bias_elo"],
        }
    stats = _floats(stats)
    if not _all_finite(stats):
        msg = f"The statistics of the run {run['_id']} cannot be computed from its results"
        raise ToolRefusal(msg)
    return stats


def _floats(value: Any) -> Any:
    # NumPy's scalars as the floats JSON writes, through every list and record.
    if isinstance(value, dict):
        return {key: _floats(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_floats(item) for item in value]
    if isinstance(value, float) or hasattr(value, "dtype"):
        return float(value)
    return value


def _all_finite(value: Any) -> bool:
    if isinstance(value, dict):
        return all(_all_finite(item) for item in value.values())
    if isinstance(value, list):
        return all(_all_finite(item) for item in value)
    return not isinstance(value, float) or math.isfinite(value)


def get_run_stats(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    run_id = arguments["run_id"]
    run = _held_run(rundb, run_id)
    if "spsa" in run["args"]:
        msg = f"The run {run_id} is an SPSA tune, which has no statistics of its games"
        raise ToolRefusal(msg)
    if not _played(run["results"]):
        msg = f"The run {run_id} has played no game, so it has no statistics"
        raise ToolRefusal(msg)
    return run_stats(run)


def get_spsa(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    run_id = arguments["run_id"]
    run = _held_run(rundb, run_id)
    if "spsa" not in run["args"]:
        msg = f"The run {run_id} is no SPSA tune"
        raise ToolRefusal(msg)
    return spsa_tune(run)


# A parameter's fields the run page lists beside its name and value.
_SPSA_PARAM_FIELDS = ("start", "min", "max", "c_end", "r_end")


def spsa_tune(run: dict[str, Any]) -> dict[str, Any]:
    """Return what the `get_spsa` contract publishes of an SPSA tune.

    Each parameter's value is its `theta`, the value the tune has reached; a
    field an older tune does not store is left out, and so is a reading made
    of one.
    """
    spsa = run["args"]["spsa"]
    tune = {
        "run_id": str(run["_id"]),
        "iter": spsa["iter"],
        "num_iter": spsa["num_iter"],
    }
    tune |= {key: spsa[key] for key in ("A", "alpha", "gamma") if key in spsa}
    tune["params"] = [_spsa_param(param) for param in spsa["params"]]
    return tune


def _spsa_param(param: dict[str, Any]) -> dict[str, Any]:
    # A parameter as the run page lists it, with how far it has moved in final
    # perturbations and whether those perturbations are clipped at a bound.
    row = {
        "name": param["name"],
        "value": param["theta"],
        **{key: param[key] for key in _SPSA_PARAM_FIELDS if key in param},
    }
    value, c_end = row["value"], row.get("c_end")
    if c_end is None:
        return row
    if "start" in row and c_end > 0:
        row["moved"] = abs(value - row["start"]) / c_end
    if "min" in row and "max" in row:
        row["at_bound"] = value - row["min"] <= c_end or row["max"] - value <= c_end
    return row


def _action(action: dict[str, Any]) -> dict[str, Any]:
    # An event as the `search_actions` contract publishes it: the fields it
    # names and the document holds, the id rendered. A field the document does
    # not hold is left out, and one it holds and the contract does not name is
    # dropped here rather than passed through.
    event = {key: action[key] for key in ACTION_FIELDS if key in action}
    event["_id"] = str(action["_id"])
    return event


def event_query(arguments: dict[str, Any]) -> dict[str, Any]:
    """Return the MongoDB filter of the events a `search_actions` call selects.

    The meet of the call's filter and of a clause for each selecting argument:
    `run_id`, `username` and `action` each match their field, and `before`
    holds the events older than it. It is a filter `action_query_schema`
    admits, so the database is handed only what `/api/actions` would hand it,
    each integer past 64 bits written as the float MongoDB compares.
    """
    clauses = [bson_numbers(arguments["filter"])] if arguments.get("filter") else []
    clauses += [{key: arguments[key]} for key in EVENT_FIELDS if key in arguments]
    if "before" in arguments:
        clauses.append({"time": {"$lt": arguments["before"]}})
    if len(clauses) > 1:
        return {"$and": clauses}
    return clauses[0] if clauses else {}


def search_actions(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # The filter the contract admits is one `action_query_schema` accepts: the
    # two are proven equal, so the database is handed only what `/api/actions`
    # would hand it, and a text search as the event log page hands it.
    query = event_query(arguments)
    if "text" in arguments:
        text = sanitize_quotation_marks(arguments["text"])
        query = {**query, "$text": {"$search": text}}
    limit = int(arguments.get("limit", ACTIONS_LIMIT_DEFAULT))
    actions = (
        rundb.db["actions"]
        .find(query, max_time_ms=ACTIONS_QUERY_TIME_MAX_MS)
        .sort([("time", DESCENDING), ("_id", DESCENDING)])
        .limit(limit)
    )
    try:
        # Build each event from the fields the contract names, not from the
        # stored document: a field nobody published cannot leave through it.
        found = [_action(action) for action in actions]
    except ExecutionTimeout as e:
        msg = (
            f"The filter took longer than {ACTIONS_QUERY_TIME_MAX_MS} ms; a filter"
            " on action, username, run_id or time, and a text search, are read"
            " from an index"
        )
        raise ToolRefusal(msg) from e
    return {"actions": found}


def count_actions(rundb: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # The events search_actions would select, counted by the database: the
    # match is a filter `action_query_schema` admits, as there.
    by = arguments["by"]
    pipeline = [
        {"$match": event_query(arguments)},
        {"$group": {"_id": f"${by}", "count": {"$sum": 1}}},
        {"$sort": {"count": DESCENDING, "_id": 1}},
    ]
    try:
        groups = list(
            rundb.db["actions"].aggregate(pipeline, maxTimeMS=ACTIONS_QUERY_TIME_MAX_MS)
        )
    except ExecutionTimeout as e:
        msg = (
            f"The count took longer than {ACTIONS_QUERY_TIME_MAX_MS} ms; a"
            " selection by action, username, run_id or time is read from an index"
        )
        raise ToolRefusal(msg) from e
    return {
        "total": sum(group["count"] for group in groups),
        # An event of no kind or author, as no stored action is, holds no key.
        "groups": [
            {"key": group["_id"], "count": group["count"]}
            for group in groups
            if isinstance(group["_id"], str)
        ][:ACTION_GROUPS_MAX],
    }


# A character no reader sees but a model reads: the C0 and C1 controls and the
# invisible format characters, Unicode's Cc and Cf, such as bidirectional
# overrides and the tag characters that spell text out of sight. A tab, a line
# feed and the two joiners that shape scripts and emoji stay.
UNSEEN = regex.compile(r"[[\p{Cc}\p{Cf}]--[\t\n\u200c\u200d]]", regex.V1)


def plain(value: Any) -> Any:
    """Return a result with every string cleared of what no reader sees.

    The server publishes each result through this: a string longer than
    `TEXT_MAX` is cut, with a visible mark.
    """
    if isinstance(value, str):
        # Every character UNSEEN clears is unprintable, so a printable string,
        # as almost every one is, holds none and is not searched.
        text = value if value.isprintable() else UNSEEN.sub("", value)
        return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 3] + "..."
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


TOOL_FUNCTIONS = {
    "get_run": get_run,
    "list_related_runs": list_related_runs,
    "list_active_runs": list_active_runs,
    "list_finished_runs": list_finished_runs,
    "list_active_workers": list_active_workers,
    "list_networks": list_networks,
    "list_contributors": list_contributors,
    "get_run_consistency": get_run_consistency,
    "get_run_stats": get_run_stats,
    "get_elo": get_elo,
    "get_spsa": get_spsa,
    "search_actions": search_actions,
    "count_actions": count_actions,
}
