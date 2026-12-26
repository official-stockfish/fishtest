import base64
import copy
import io
import math
import os
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException
from pymongo import DESCENDING
from pymongo.errors import ExecutionTimeout
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from valgebra import ValidationError

import fishtest.github_api as gh
from fishtest.constants import API_TOKEN_SCOPES
from fishtest.http import boundary
from fishtest.http.boundary import ApiRequestShim, get_request_shim
from fishtest.http.settings import ANONYMOUS_RUN_MAX_AGE_DAYS, API_PGN_BODY_MAX_BYTES
from fishtest.nets import NETWORK_SIZE_MAX, NetRefused, store_network, upload_slot
from fishtest.schemas import (
    ACTION_MESSAGE_SIZE,
    REPORT_LIMIT,
    action_query_schema,
    anonymous_actions_query_schema,
    api_access_schema,
    api_schema,
    bson_numbers,
    gzip_data,
    revoke_token_schema,
    unix_timestamp_param,
)
from fishtest.stats.stat_util import SPRT_elo, get_elo
from fishtest.util import is_old_run_id, parse_page_number, strip_run, worker_name

WORKER_VERSION = 335

# The largest filter the notifications client sends, an `$in` over the run ids
# its LRU holds, is about 30 KB at the schema's list cap.
ACTIONS_BODY_MAX = 64 * 1024
# A revocation body holds one token of 53 characters.
REVOKE_TOKEN_BODY_MAX = 1024
# The time MongoDB may spend on one event-log filter. A filter over a field no
# index covers reads the whole collection; past this bound it is stopped.
ACTIONS_QUERY_TIME_MAX_MS = 2000

WORKER_API_PATHS = {
    "/api/request_version",
    "/api/request_task",
    "/api/update_task",
    "/api/beat",
    "/api/request_spsa",
    "/api/failed_task",
    "/api/stop_run",
    "/api/upload_pgn",
    "/api/worker_log",
}

# Primary-only worker endpoints exclude upload_pgn, which is routed to a
# non-primary backend for single-instance handling.
PRIMARY_ONLY_WORKER_API_PATHS = WORKER_API_PATHS - {"/api/upload_pgn"}

router = APIRouter(tags=["api"])


def _iter_filelike(fileobj, chunk_size=1024 * 1024):
    try:
        while True:
            chunk = fileobj.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        close = getattr(fileobj, "close", None)
        if callable(close):
            close()


def without_password(error):
    """Describe a refused worker request as valgebra does, but its password.

    The message goes to the log and back to the client, so the password's own
    failure names where and how it fails, never the value sent.
    """
    lines = [
        f"at password: expected {item['expected']} [{item['code']}]"
        if item["path"][:1] == ("password",)
        else item["message"]
        for item in error.errors
    ]
    if len(lines) == 1:
        return lines[0]
    # Of several failures, the report's first line is their count alone.
    return "\n".join([str(error).partition("\n")[0], *lines])


class GenericApi:
    def __init__(self, request):
        self.request = request
        self.__t0 = datetime.now(UTC)

    def timestamp(self):
        return self.__t0

    def add_time(self, result):
        result["duration"] = (datetime.now(UTC) - self.timestamp()).total_seconds()
        return result

    def handle_error(self, error, status_code=400, *, log=True, headers=None):
        if error != "":
            api = urlparse(str(self.request.url)).path
            error = f"{api}: {error}"
            if log:
                print(error, flush=True)
            raise HTTPException(
                status_code=status_code,
                detail=self.add_time({"error": error}),
                headers=headers,
            )


class WorkerApi(GenericApi):
    """All API endpoints that require authentication are used by workers"""

    def __init__(self, request):
        super().__init__(request)
        # Parse the document and check the shape every worker request shares in
        # one pass on the Rust path. Every endpoint below validates before it
        # reads the body, so a malformed request fails here.
        try:
            self.request_body = api_access_schema.load(request.raw_body)
        except ValidationError as e:
            if e.code == "json_invalid":
                self.handle_error("request is not json encoded")
            self.handle_error(without_password(e))

    def validate_username_password(self):
        # is the supplied password correct?
        token = self.request.userdb.authenticate(
            self.request_body["worker_info"]["username"],
            self.request_body["password"],
            address=self.request.remote_addr,
        )
        if token.get("error_code") == "throttled":
            self.handle_error(
                token["error"],
                status_code=429,
                headers={"retry-after": str(token["retry_after"])},
            )
        if "error" in token:
            self.handle_error(token["error"], status_code=401)

    def validate_request(self):
        """This function will load the run from the cache or the db,
        depending on the type of instance it runs on (primary or
        secondary). If the request refers to a particular
        task then one needs to make sure that it has been saved
        to disk when invoking this function on a secondary instance.
        """
        self.__run = None
        self.__task = None

        # Preliminary validation.
        self.validate_username_password()

        # Is the request syntactically correct?
        try:
            api_schema.validate(self.request_body, limit=REPORT_LIMIT)
        except ValidationError as e:
            self.handle_error(without_password(e))

        # is a supplied run_id correct?
        if "run_id" in self.request_body:
            run_id = self.request_body["run_id"]
            run = self.request.rundb.get_run(run_id)
            if run is None:
                self.handle_error(f"Invalid run_id: {run_id}")
            self.__run = run

        # if a task_id is present then the unique_key and username
        # should be correct
        if "task_id" in self.request_body:
            task_id = self.request_body["task_id"]

            if task_id >= len(run["tasks"]):
                self.handle_error(
                    f"Invalid task_id {task_id} for run_id {run_id}",
                )

            task = run["tasks"][task_id]
            for key in ("unique_key", "username"):
                value_request = self.request_body["worker_info"][key]
                value_task = task["worker_info"][key]

                if value_request != value_task:
                    self.handle_error(
                        f"Invalid {key} for task {run_id}/{task_id}. From task: "
                        f"{value_task}. From request: {value_request}.",
                    )

            self.__task = task

    def get_username(self):
        return self.request_body["worker_info"]["username"]

    def run(self):
        if self.__run is not None:
            return self.__run
        self.handle_error("Missing run_id")

    def run_id(self):
        if "run_id" in self.request_body:
            return self.request_body["run_id"]
        self.handle_error("Missing run_id")

    def task(self):
        if self.__task is not None:
            return self.__task
        self.handle_error("Missing task_id")

    def task_id(self):
        if "task_id" in self.request_body:
            return self.request_body["task_id"]
        self.handle_error("Missing task_id")

    def pgn(self):
        if "pgn" in self.request_body:
            return self.request_body["pgn"]
        self.handle_error("Missing pgn content")

    def worker_info(self):
        worker_info = self.request_body["worker_info"]
        if self.__task is None:
            worker_info["remote_addr"] = self.request.remote_addr
        else:
            worker_info["remote_addr"] = self.__task["worker_info"]["remote_addr"]
        worker_info["country_code"] = self.get_country_code()
        return worker_info

    def worker_name(self):
        return worker_name(self.worker_info())

    def cpu_hours(self):
        username = self.get_username()
        user = self.request.userdb.user_cache.find_one({"username": username})
        return -1 if user is None else user["cpu_hours"]

    def message(self):
        # The API accepts any string; an action caps it. Narrow it here, as
        # ActionDb.log_message does, so a long report is trimmed rather than
        # accepted and then dropped when the action fails to validate.
        return self.request_body.get("message", "")[:ACTION_MESSAGE_SIZE]

    def stats(self):
        return self.request_body.get("stats", {})

    def spsa(self):
        return self.request_body.get("spsa", {})

    def get_country_code(self):
        country_code = self.request.headers.get("X-Country-Code")
        return "?" if country_code in (None, "ZZ") else country_code

    def request_task(self):
        self.validate_request()
        worker_info = self.worker_info()
        # rundb.request_task() needs this for an error message...
        worker_info["host_url"] = self.request.host_url
        result = self.request.rundb.request_task(worker_info)
        if "task_waiting" in result:
            return self.add_time(result)

        # Strip the run of unnecessary information
        run = result["run"]
        task = run["tasks"][result["task_id"]]
        min_task = {"num_games": task["num_games"], "start": task["start"]}
        if "stats" in task:
            min_task["stats"] = task["stats"]

        # Add book checksum
        args = copy.copy(run["args"])
        book = args["book"]
        books = self.request.rundb.books
        if book in books:
            args["book_sri"] = books[book]["sri"]

        min_run = {"_id": str(run["_id"]), "args": args, "my_task": min_task}
        result["run"] = min_run
        return self.add_time(result)

    def update_task(self):
        self.validate_request()
        result = self.request.rundb.update_task(
            worker_info=self.worker_info(),
            run_id=self.run_id(),
            task_id=self.task_id(),
            stats=self.stats(),
            spsa_results=self.spsa(),
        )
        return self.add_time(result)

    def failed_task(self):
        self.validate_request()
        result = self.request.rundb.failed_task(
            self.run_id(),
            self.task_id(),
            self.message(),
        )
        return self.add_time(result)

    def worker_log(self):
        self.validate_request()
        if "run_id" in self.request_body and "task_id" not in self.request_body:
            self.handle_error("Missing task_id for worker_log run context")
        run = self.run() if "run_id" in self.request_body else None
        task_id = self.request_body.get("task_id")
        self.request.actiondb.worker_log(
            username=self.get_username(),
            message=self.message(),
            worker=self.worker_name(),
            run=run,
            task_id=task_id,
        )
        return self.add_time({})

    def upload_pgn(self):
        self.validate_request()
        try:
            pgn_zip = base64.b64decode(self.pgn())
            gzip_data.validate(pgn_zip)
        except Exception as e:
            self.handle_error(str(e))
        result = self.request.rundb.upload_pgn(
            run_id=f"{self.run_id()}-{self.task_id()}",
            pgn_zip=pgn_zip,
        )
        return self.add_time(result)

    def stop_run(self):
        self.validate_request()
        error = ""
        if self.cpu_hours() < 1000:
            error = f"User {self.get_username()} has too few games to stop a run"
        with self.request.rundb.active_run_lock(self.run_id()):
            run = self.run()
            if not run["finished"]:
                message = self.message()
                if error != "":
                    message = message + " (not authorized)"
                self.request.actiondb.stop_run(
                    username=self.get_username(),
                    run=run,
                    task_id=self.task_id(),
                    message=message,
                )
                if error == "":
                    run["failed"] = True
                    run["failures"] = run.get("failures", 0) + 1
                    self.request.rundb.stop_run(self.run_id())
                else:
                    self.request.rundb.set_inactive_task(self.task_id(), run)
            else:
                error = f"Run {self.run_id()} is already finished"
        self.handle_error(error, status_code=401)
        return self.add_time({})

    def request_version(self):
        # By being more lax here, we can be more strict
        # elsewhere since the worker will upgrade.
        self.validate_username_password()
        return self.add_time({"version": WORKER_VERSION})

    def beat(self):
        self.validate_request()
        run = self.run()
        task = self.task()
        with self.request.rundb.active_run_lock(self.run_id()):
            if task["active"]:
                task["last_updated"] = datetime.now(UTC)
                self.request.rundb.buffer(run)
            return self.add_time({"task_alive": task["active"]})

    def request_spsa(self):
        self.validate_request()
        result = self.request.rundb.spsa_handler.request_spsa_data(
            self.run_id(),
            self.task_id(),
        )
        return self.add_time(result)


class UserApi(GenericApi):
    def allow_cross_origin(self):
        self.request.response.headers["access-control-allow-origin"] = "*"
        self.request.response.headers["access-control-allow-headers"] = "content-type"

    def refuse(self, error, status_code=400, headers=None):
        # A crawler arrives here at its own rate, so a refusal is not logged.
        self.handle_error(
            error,
            status_code=status_code,
            log=False,
            headers={**self.request.response.headers, **(headers or {})},
        )

    def require_login(self):
        """Admit a session or an API token of the `read` scope, or refuse.

        A session spends the user's limit as a token does, so a script that logs
        in with the password gains nothing over one that holds a token.
        """
        username = self.request.session_userid
        if username:
            # The answer depends on the credential, so no cache may keep it.
            self.request.response.headers["cache-control"] = "no-store"
            self._refuse_past_the_limit(boundary.api_token_rate_limit.wait(username))
            return
        self.require_api_token("read", missing="Login required")

    def _refuse_past_the_limit(self, retry_after):
        if retry_after:
            self.refuse(
                "Too many requests from this user",
                status_code=429,
                headers={
                    "retry-after": str(math.ceil(retry_after)),
                    "cache-control": "no-store",
                },
            )

    def require_api_token(self, scope, *, missing="API token required"):
        """Return the user of the request's API token if it allows `scope`.

        A scope allows every scope before it in `API_TOKEN_SCOPES`. Otherwise a
        token answers 403 with the scope it lacks (RFC 6750, section 3.1); a
        user past the rate limit 429; no token, or a refused one, 401 with
        `missing`.
        """
        username = self.request.api_token_user
        held = self.request.token_scope
        if username and API_TOKEN_SCOPES.index(held) >= API_TOKEN_SCOPES.index(scope):
            self.request.response.headers["cache-control"] = "no-store"
            return username
        if username:
            self.refuse(
                f"This API token has the {self.request.token_scope} scope, not {scope}",
                status_code=403,
                headers={
                    "www-authenticate": (
                        f'Bearer error="insufficient_scope", scope="{scope}"'
                    ),
                    "cache-control": "no-store",
                },
            )
        if self.request.token_retry_after:
            self.refuse(
                "Too many requests with this API token",
                status_code=429,
                headers={
                    "retry-after": str(math.ceil(self.request.token_retry_after)),
                    "cache-control": "no-store",
                },
            )
        scheme = self.request.headers.get("authorization", "").partition(" ")[0]
        self.refuse(
            missing,
            status_code=401,
            headers={
                "www-authenticate": (
                    'Bearer error="invalid_token"'
                    if scheme.lower() == "bearer"
                    else "Bearer"
                ),
                "cache-control": "no-store",
            },
        )

    def require_login_for_old_run(self, run_id):
        # Runs before the database is read, so a refusal costs no cold load.
        if is_old_run_id(run_id):
            self.require_login()

    def anonymous_actions_query(self, query):
        """Return the filter to run for an anonymous client, or None if there is none.

        The actions of an old run are login-only like the run. They are left out
        and not refused, because notifications.js stops at an error, which would
        end the notifications of every other run a visitor follows.
        """
        if query not in anonymous_actions_query_schema:
            return None
        run_ids = query["run_id"]
        listed = run_ids["$in"] if isinstance(run_ids, dict) else [run_ids]
        recent = [run_id for run_id in listed if not is_old_run_id(run_id)]
        return {**query, "run_id": {"$in": recent}}

    def rate_limit(self):
        return gh.rate_limit()

    def active_runs(self):
        return self.request.rundb.active_runs_feed()

    def finished_runs(self):
        username = self.request.params.get("username", "")
        success_only = self.request.params.get("success_only", False)
        yellow_only = self.request.params.get("yellow_only", False)
        ltc_only = self.request.params.get("ltc_only", False)
        timestamp = self.request.params.get("timestamp", "")
        page_param = self.request.params.get("page", "")

        if page_param == "":
            self.handle_error("Please provide a Page number.")
        page_number = parse_page_number(page_param)
        if page_number is None or page_number < 1:
            self.handle_error("Please provide a valid Page number.")
        page_idx = page_number - 1
        page_size = 50

        last_updated = None
        if timestamp != "" and unix_timestamp_param.is_valid(timestamp):
            last_updated = datetime.fromtimestamp(float(timestamp))
        elif timestamp != "":
            self.handle_error("Please provide a valid UNIX timestamp.")

        # Without a login: the newest runs, or a recent update feed. Anything else
        # walks the history, whose run pages and JSON need a login too.
        oldest_public = datetime.now(UTC) - timedelta(days=ANONYMOUS_RUN_MAX_AGE_DAYS)
        recent_feed = (
            last_updated is not None and float(timestamp) >= oldest_public.timestamp()
        )
        if page_idx > 0 and not recent_feed:
            self.require_login()

        runs, num_finished = self.request.rundb.get_finished_runs(
            username=username,
            success_only=success_only,
            yellow_only=yellow_only,
            ltc_only=ltc_only,
            skip=page_idx * page_size,
            limit=page_size,
            last_updated=last_updated,
        )

        finished = {}
        for run in runs:
            # some string conversions
            for key in ("_id", "start_time", "last_updated"):
                run[key] = str(run[key])
            finished[str(run["_id"])] = run
        return finished

    def revoke_token(self):
        # Whoever holds a token may end it, so a leaked one needs no owner's login.
        # The answer is the same whether or not the token existed (RFC 7009,
        # section 2.2), so it tells nothing about a token.
        raw_body = self.request.raw_body
        if len(raw_body) > REVOKE_TOKEN_BODY_MAX:
            self.refuse(
                f"request body exceeds {REVOKE_TOKEN_BODY_MAX} bytes",
                status_code=413,
            )
        try:
            body = revoke_token_schema.load(raw_body, limit=1)
        except ValidationError:
            self.refuse('request is not a JSON object with a "token" string')
        self.request.userdb.revoke_presented_api_token(body["token"])
        return {}

    def upload_net(self, username, network):
        # Only a token admits an upload: a session cookie, which a browser sends
        # on its own to any site's form, would let another site upload for it.
        try:
            store_network(
                self.request.rundb,
                self.request.actiondb,
                username,
                self.request.matchdict["name"],
                network,
            )
        except NetRefused as refused:
            self.refuse("; ".join(refused.errors), status_code=refused.status_code)
        return {"name": self.request.matchdict["name"]}

    def actions(self):
        # The body is a MongoDB filter rather than a document, so it is checked
        # against what a filter may say before the database is handed it: an
        # operator this does not name would otherwise be one the caller gets to
        # run. A refused filter gets a fixed answer rather than a report, and the
        # check stops at the first failure: a report that reads every failure
        # costs time linear in the body. The size limit bounds the parse.
        # Without a login, only a filter notifications.js sends runs.
        self.allow_cross_origin()
        raw_body = self.request.raw_body
        if len(raw_body) > ACTIONS_BODY_MAX:
            self.refuse(
                f"request body exceeds {ACTIONS_BODY_MAX} bytes", status_code=413
            )
        try:
            query = action_query_schema.load(raw_body, limit=1)
        except ValidationError as e:
            self.require_login()
            if e.code == "json_invalid":
                self.refuse("request is not json encoded")
            self.refuse("request is not a filter this endpoint accepts")
        anonymous_query = self.anonymous_actions_query(query)
        if anonymous_query is None:
            self.require_login()
        else:
            query = anonymous_query
        query = bson_numbers(query)
        # Newest first, the order the `actions_time_id` index keeps.
        actions = (
            self.request.rundb.db["actions"]
            .find(query, max_time_ms=ACTIONS_QUERY_TIME_MAX_MS)
            .sort([("time", DESCENDING), ("_id", DESCENDING)])
            .limit(200)
        )
        ret = []
        try:
            for action in actions:
                action["_id"] = str(action["_id"])
                ret.append(action)
        except ExecutionTimeout:
            self.refuse(
                f"the filter took longer than {ACTIONS_QUERY_TIME_MAX_MS} ms",
                status_code=503,
            )
        return ret

    def get_run(self):
        self.allow_cross_origin()
        run_id = self.request.matchdict["id"]
        self.require_login_for_old_run(run_id)
        run = self.request.rundb.get_run(run_id)
        if run is None:
            self.refuse(f"The run {run_id} does not exist", status_code=404)
        return strip_run(run)

    def get_task(self):
        self.require_login()
        try:
            run_id = self.request.matchdict["id"]
            run = self.request.rundb.get_run(run_id)
            task_id = self.request.matchdict["task_id"]
            if task_id.endswith("bad"):
                task_id = int(task_id[:-3])
                task = copy.deepcopy(run["bad_tasks"][task_id])
            else:
                task_id = int(task_id)
                task = copy.deepcopy(run["tasks"][task_id])
        except Exception:
            self.refuse(
                f"The task {run_id}/{task_id} does not exist",
                status_code=404,
            )
        if "worker_info" in task:
            worker_info = task["worker_info"]
            # Do not reveal the unique_key.
            if "unique_key" in worker_info:
                unique_key = worker_info["unique_key"]
                worker_info["unique_key"] = unique_key[0:8] + "..."
            # Do not reveal remote_addr.
            if "remote_addr" in worker_info:
                worker_info["remote_addr"] = "?.?.?.?"
        if "last_updated" in task:
            # json does not know about datetime
            task["last_updated"] = str(task["last_updated"])
        if "residual" in task:
            # json does not know about infinity
            if task.get("residual", None) == float("inf"):
                task["residual"] = "inf"
        if "spsa_params" in task:
            spsa_params = task["spsa_params"]
            if "packed_flips" in spsa_params:
                # json has no binary type
                spsa_params["packed_flips"] = list(spsa_params["packed_flips"])
        return task

    def get_elo(self):
        run_id = self.request.matchdict["id"]
        self.require_login_for_old_run(run_id)
        run = self.request.rundb.get_run(run_id)
        if run is None:
            self.refuse(f"The run {run_id} does not exist", status_code=404)
        results = run["results"]
        if "sprt" not in run["args"]:
            return {}
        run = strip_run(run)
        sprt = run["args"].get("sprt")
        elo_model = sprt.get("elo_model", "BayesElo")
        alpha = sprt["alpha"]
        beta = sprt["beta"]
        elo0 = sprt["elo0"]
        elo1 = sprt["elo1"]
        sprt["elo_model"] = elo_model
        a = SPRT_elo(
            results,
            alpha=alpha,
            beta=beta,
            elo0=elo0,
            elo1=elo1,
            elo_model=elo_model,
        )
        run["elo"] = a
        return run

    def calc_elo(self):
        W = self.request.params.get("W")
        D = self.request.params.get("D")
        L = self.request.params.get("L")
        LL = self.request.params.get("LL")
        LD = self.request.params.get("LD")
        DDWL = self.request.params.get("DDWL")
        WD = self.request.params.get("WD")
        WW = self.request.params.get("WW")
        elo0 = self.request.params.get("elo0", "")
        elo1 = self.request.params.get("elo1", "")

        is_ptnml = all(
            value is not None and value.replace(".", "").replace("-", "").isdigit()
            for value in (LL, LD, DDWL, WD, WW)
        )

        is_ptnml = is_ptnml and all(int(value) >= 0 for value in (LL, LD, DDWL, WD, WW))

        is_wdl = not is_ptnml and all(
            value is not None and value.replace(".", "").replace("-", "").isdigit()
            for value in (W, D, L)
        )

        is_wdl = is_wdl and all(int(value) >= 0 for value in (W, D, L))

        if not is_ptnml and not is_wdl:
            self.handle_error(
                "Invalid or missing parameters. Please provide all values as valid numbers.",
            )

        if is_ptnml:
            LL = int(LL)
            LD = int(LD)
            DDWL = int(DDWL)
            WD = int(WD)
            WW = int(WW)
            if (LL + LD + DDWL + WD + WW) * 2 > 2**32:
                self.handle_error("Number of games exceeds the limit.")
            if LL + LD + DDWL + WD + WW == 0:
                self.handle_error("No games to calculate Elo.")
            results = {
                "pentanomial": [LL, LD, DDWL, WD, WW],
            }
        if is_wdl:
            W = int(W)
            D = int(D)
            L = int(L)
            if W + D + L > 2**32:
                self.handle_error("Number of games exceeds the limit.")
            if W + D + L == 0:
                self.handle_error("No games to calculate Elo.")
            results = {
                "wins": W,
                "draws": D,
                "losses": L,
            }

        is_sprt = elo0 != "" and elo1 != ""

        if not is_sprt:  # fixed games
            if "pentanomial" in results:
                elo5, elo95_5, LOS5 = get_elo(results["pentanomial"])
                elo5_l = elo5 - elo95_5
                elo5_u = elo5 + elo95_5
                return {"elo": elo5, "ci": [elo5_l, elo5_u], "LOS": LOS5}
            WLD = [results["wins"], results["losses"], results["draws"]]
            elo3, elo95_3, LOS3 = get_elo([WLD[1], WLD[2], WLD[0]])
            elo3_l = elo3 - elo95_3
            elo3_u = elo3 + elo95_3
            return {"elo": elo3, "ci": [elo3_l, elo3_u], "LOS": LOS3}
        badEloValues = (
            not all(
                value.replace(".", "").replace("-", "").isdigit()
                for value in (elo0, elo1)
            )
            or float(elo1) < float(elo0) + 0.5
            or abs(float(elo0)) > 10
            or abs(float(elo1)) > 10
        )
        if badEloValues:
            self.handle_error("Bad elo0, and elo1 values.")

        elo_model = self.request.params.get("elo_model", "normalized")

        if elo_model not in ["BayesElo", "logistic", "normalized"]:
            self.handle_error(
                "Valid Elo models are: BayesElo, logistic, and normalized.",
            )

        elo0 = float(elo0)
        elo1 = float(elo1)
        alpha = 0.05
        beta = 0.05
        return SPRT_elo(
            results,
            alpha=alpha,
            beta=beta,
            elo0=elo0,
            elo1=elo1,
            elo_model=elo_model,
        )

    def download_pgn(self):
        zip_name = self.request.matchdict["id"]
        run_id = zip_name.split(".")[0]  # strip .pgn
        pgn_zip, size = self.request.rundb.get_pgn(run_id)
        if pgn_zip is None:
            self.handle_error(f"No data found for {zip_name}", status_code=404)

        headers = {
            "Content-Disposition": f'attachment; filename="{zip_name}"',
            "Content-Encoding": "gzip",
            "Content-Length": str(size),
        }
        return StreamingResponse(
            iterate_in_threadpool(_iter_filelike(io.BytesIO(pgn_zip))),
            media_type="application/gzip",
            headers=headers,
        )

    def download_run_pgns(self):
        pgns_name = self.request.matchdict["id"]
        match = re.match(r"^([a-zA-Z0-9]+)\.pgn\.gz$", pgns_name)
        if not match:
            self.handle_error(f"Invalid filename format for {pgns_name}")
        run_id = match.group(1)
        pgns_reader, total_size = self.request.rundb.get_run_pgns(run_id)
        if pgns_reader is None:
            self.handle_error(f"No data found for {pgns_name}", status_code=404)
        headers = {
            "Content-Disposition": f'attachment; filename="{pgns_name}"',
            "Content-Length": str(total_size),
        }
        return StreamingResponse(
            iterate_in_threadpool(_iter_filelike(pgns_reader)),
            media_type="application/gzip",
            headers=headers,
        )

    def download_nn(self):
        nn_id = self.request.matchdict["id"]
        nn = self.request.rundb.get_nn(nn_id)
        if nn is None:
            self.handle_error(f"The network {nn_id} does not exist", status_code=404)

        self.request.rundb.increment_nn_downloads(nn_id)
        nn_base_url = os.environ.get(
            "FISHTEST_NN_URL",
            f"{self.request.scheme}://{self.request.host}",
        ).rstrip("/")
        return RedirectResponse(f"{nn_base_url}/nn/{nn_id}", status_code=302)


@router.post("/api/request_task")
async def api_request_task(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.request_task)


@router.post("/api/update_task")
async def api_update_task(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.update_task)


@router.post("/api/failed_task")
async def api_failed_task(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.failed_task)


@router.post("/api/stop_run")
async def api_stop_run(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.stop_run)


@router.post("/api/request_version")
async def api_request_version(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.request_version)


@router.post("/api/beat")
async def api_beat(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.beat)


@router.post("/api/request_spsa")
async def api_request_spsa(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.request_spsa)


@router.post("/api/worker_log")
async def api_worker_log(request: Request):
    api = WorkerApi(await get_request_shim(request))
    return await run_in_threadpool(api.worker_log)


@router.post("/api/upload_pgn")
async def api_upload_pgn(request: Request):
    api = WorkerApi(await get_request_shim(request, max_body=API_PGN_BODY_MAX_BYTES))
    return await run_in_threadpool(api.upload_pgn)


@router.get("/api/rate_limit")
async def api_rate_limit(request: Request):
    api = UserApi(ApiRequestShim(request))
    return await run_in_threadpool(api.rate_limit)


@router.get("/api/active_runs")
async def api_active_runs(request: Request):
    api = UserApi(ApiRequestShim(request))
    return await run_in_threadpool(api.active_runs)


@router.get("/api/finished_runs")
async def api_finished_runs(request: Request, response: Response):
    api = UserApi(ApiRequestShim(request))
    result = await run_in_threadpool(api.finished_runs)
    response.headers.update(api.request.response.headers)
    return result


@router.post("/api/revoke_token")
async def api_revoke_token(request: Request):
    api = UserApi(await get_request_shim(request))
    return await run_in_threadpool(api.revoke_token)


async def _read_network(api, request):
    """Read the body of a net upload, refusing it once it reaches the limit."""
    too_large = "Network must be < 200MB"
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) >= NETWORK_SIZE_MAX:
        api.refuse(too_large, status_code=413)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size >= NETWORK_SIZE_MAX:
            api.refuse(too_large, status_code=413)
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/api/upload_net/{name}")
async def api_upload_net(name: str, request: Request):
    # The token is checked before the body is read, so a refused upload is never
    # held in memory.
    api = UserApi(ApiRequestShim(request, matchdict={"name": name}))
    username = await run_in_threadpool(api.require_api_token, "write")
    try:
        with upload_slot():
            network = await _read_network(api, request)
            result = await run_in_threadpool(api.upload_net, username, network)
    except NetRefused as refused:
        # The slot's refusal: the body was not read.
        api.refuse("; ".join(refused.errors), status_code=refused.status_code)
    return JSONResponse(result, status_code=201, headers=api.request.response.headers)


@router.post("/api/actions")
async def api_actions(request: Request):
    api = UserApi(await get_request_shim(request))
    result = await run_in_threadpool(api.actions)
    return JSONResponse(result, headers=api.request.response.headers)


@router.get("/api/get_run/{id}")
async def api_get_run(id, request: Request):
    api = UserApi(ApiRequestShim(request, matchdict={"id": id}))
    result = await run_in_threadpool(api.get_run)
    return JSONResponse(result, headers=api.request.response.headers)


@router.get("/api/get_task/{id}/{task_id}")
async def api_get_task(id, task_id, request: Request, response: Response):
    api = UserApi(ApiRequestShim(request, matchdict={"id": id, "task_id": task_id}))
    result = await run_in_threadpool(api.get_task)
    response.headers.update(api.request.response.headers)
    return result


@router.get("/api/get_elo/{id}")
async def api_get_elo(id, request: Request, response: Response):
    api = UserApi(ApiRequestShim(request, matchdict={"id": id}))
    result = await run_in_threadpool(api.get_elo)
    response.headers.update(api.request.response.headers)
    return result


@router.get("/api/calc_elo")
async def api_calc_elo(request: Request):
    api = UserApi(ApiRequestShim(request))
    return await run_in_threadpool(api.calc_elo)


@router.get("/api/pgn/{id}")
async def api_download_pgn(id, request: Request):
    api = UserApi(ApiRequestShim(request, matchdict={"id": id}))
    return await run_in_threadpool(api.download_pgn)


@router.get("/api/run_pgns/{id}")
async def api_download_run_pgns(id, request: Request):
    api = UserApi(ApiRequestShim(request, matchdict={"id": id}))
    return await run_in_threadpool(api.download_run_pgns)


@router.get("/api/nn/{id}")
async def api_download_nn(id, request: Request):
    api = UserApi(ApiRequestShim(request, matchdict={"id": id}))
    return await run_in_threadpool(api.download_nn)


__all__ = ["WORKER_VERSION", "router"]
