# API Reference

The `/api` routes serve two clients: workers, which authenticate on every call
and drive a task from assignment to its last batch, and readers such as the
web UI and external tools, which need a login or an API token for some reads.

## Protocol invariants

- A successful response is a JSON object. `POST /api/actions` returns a JSON
  array.
- Every worker endpoint response carries `duration`, the seconds the server
  spent on the request.
- A request the handler refuses returns a non-2xx status with
  `{"error": "<path>: <message>", "duration": N}`, the message prefixed with
  the endpoint path:
  - 400: a body that is not JSON, a body the schema refuses, an unknown
    `run_id` or `task_id`, a missing field, a bad query parameter.
  - 401: a wrong username or password, a blocked or pending account, and every
    refused `stop_run`.
  - 404: a run, task, network or PGN a read-only endpoint cannot find.
  - 413: an `/api/actions` body over its size limit.
  - 503: an `/api/actions` filter MongoDB does not answer in time.
- An outcome the run database decides returns HTTP 200 with a status flag:
  `"task_waiting": false` from `request_task`, `"task_alive": false` from
  `update_task`, `beat`, `request_spsa` and `failed_task`. An `info` or
  `error` string may come with it, worded by the scheduler and not prefixed
  with the path.
- A worker endpoint other than `/api/upload_pgn` called on a non-primary
  instance returns HTTP 503 with
  `{"error": "<path>: primary instance required", "duration": N}`.
- While the server shuts down, every request returns HTTP 503 with an empty
  `text/plain` body.
- Every GET route also answers HEAD.
- The protocol version is `WORKER_VERSION` in `api.py`. A worker whose own
  version is lower updates itself before it asks for work.

## Authentication

Every worker endpoint reads the credentials from the POST body: `password` at
the top level and `username` inside `worker_info`. `UserDb.authenticate()`
checks them.

- Wrong credentials: HTTP 401,
  `{"error": "/api/<endpoint>: Invalid username or password.", "duration": N}`.
  A blocked or pending account gets a message naming its state.
- An account that failed `FAILED_LOGIN_BURST` times from the client's address:
  HTTP 429 with `Retry-After`, before the password is compared; the count is
  the one the login page keeps (see the UI reference, "Login flow").
- A body that is not JSON: HTTP 400.

## Protocol lifecycle

```mermaid
sequenceDiagram
  actor W as Worker
  participant S as Fishtest server
  participant F as Fastchess

  W->>S: POST /api/request_version
  alt Server version is newer
    S-->>W: version
    W->>W: Self-update and restart
  else Same version
    S-->>W: version
    W->>S: POST /api/request_task
    alt No task ready
      S-->>W: task_waiting false
      W->>W: Back off and retry
    else Task assigned
      S-->>W: run and task_id
      W->>W: Build engines and stage inputs
      par Task execution
        loop Each batch
          opt SPSA run
            W->>S: POST /api/request_spsa
            S-->>W: parameters, or task_alive false
          end
          W->>F: Run games
          F-->>W: WLD and pentanomial results
          W->>S: POST /api/update_task
          S-->>W: task_alive true or false
        end
      and Heartbeat
        loop After 120 s without an update
          W->>S: POST /api/beat
          S-->>W: task_alive
        end
      end
      opt Task failed
        W->>S: POST /api/failed_task or /api/stop_run
      end
      opt Not SPSA, PGN recorded
        W->>S: POST /api/upload_pgn
      end
    end
  end
```

1. **Version check**: `POST /api/request_version`. A newer server version
   makes the worker update itself and restart.
2. **Task request**: `POST /api/request_task`. The server assigns a task or
   returns `"task_waiting": false`, and the worker retries after a delay.
3. **Engine build**: the worker downloads the opening book, then builds both
   Stockfish binaries from source.
4. **Game execution**: the worker runs fastchess. For an SPSA run,
   `POST /api/request_spsa` fetches the parameters of each batch.
5. **Progress reporting**: `POST /api/update_task` sends the results so far
   after each batch. `"task_alive": false` stops the task.
6. **Heartbeat**: a daemon thread sends `POST /api/beat` once 120 seconds pass
   without an `update_task` or a beat for the current task. The server marks
   a task inactive when it has not heard from it for 360 seconds; its unplayed
   games go to the next task `request_task` creates.
7. **Failure**: the worker posts `POST /api/failed_task` when the task fails,
   and `POST /api/stop_run` when the run itself is broken (a wrong bench
   signature, a fastchess error).
8. **Games upload**: for a run that is not SPSA, `POST /api/upload_pgn` sends
   the recorded games once the task ends, whether it finished or failed.
9. **Loop**: the worker returns to step 2.

`POST /api/worker_log` posts a fastchess warning to the event log while games
run.

## Worker API paths

These 9 paths are the worker API (`WORKER_API_PATHS` in `api.py`). On a
non-primary instance all of them except `/api/upload_pgn` return HTTP 503:

```
/api/request_version
/api/request_task
/api/update_task
/api/beat
/api/request_spsa
/api/failed_task
/api/stop_run
/api/upload_pgn
/api/worker_log
```

## Request body

`/api/request_version` reads only the credentials:

```json
{ "password": "string", "worker_info": { "username": "string" } }
```

Every other worker endpoint validates the whole body against `api_schema`:

| Field | Required | Content |
|---|---|---|
| `password` | yes | the account password |
| `worker_info` | yes | the worker description below, every key required, no other key |
| `run_id` | no | the run, 24 hexadecimal digits |
| `task_id` | no | the task's index in the run; requires `run_id` |
| `stats` | no | game results, see [`update_task`](#post-apiupdate_task) |
| `spsa` | no | SPSA batch results, see [`update_task`](#post-apiupdate_task) |
| `message` | no | free text for `failed_task`, `stop_run` and `worker_log` |
| `pgn` | no | base64 of the gzip-compressed games, for `upload_pgn` |

With a `task_id`, the request's `worker_info.unique_key` and
`worker_info.username` must equal the task's.

A body longer than `API_BODY_MAX_BYTES`, or `API_PGN_BODY_MAX_BYTES` for
`upload_pgn` (`http/settings.py`), returns HTTP 413 before the rest of it is
read, whether or not the request declares its length. This holds for every
endpoint in this reference but `POST /api/upload_net/{name}`, which has a limit
of its own.

A refused body's error names each failing field and what it expects, and
repeats every value but the password.

`worker_info`:

| Key | Content |
|---|---|
| `uname` | operating system name and release |
| `architecture` | `platform.architecture()`, two strings |
| `concurrency` | cores the worker uses, a positive integer |
| `max_memory` | memory the worker may use, in MiB |
| `min_threads` | the fewest threads a task may ask for, a positive integer |
| `username` | the account name |
| `version` | the worker's `WORKER_VERSION` |
| `python_version` | three integers |
| `gcc_version` | the compiler version, three integers |
| `compiler` | `g++` or `clang++` |
| `unique_key` | the worker's UUID |
| `modified` | `true` when the worker's files differ from the release |
| `worker_arch` | the Stockfish architecture the worker builds for, or `unknown` |
| `ARCH` | the CPU features the engine reports |
| `nps` | the measured nodes per second, a non-negative number |
| `near_github_api_limit` | `true` when the worker is close to the GitHub API rate limit |

## Authenticated endpoints

### POST /api/request_version

Returns the worker protocol version: `{"version": N, "duration": N}`, where
`version` is `WORKER_VERSION`.

### POST /api/request_task

Assigns a task to the worker.

**Task assigned**:

```json
{
  "run": {
    "_id": "run_id",
    "args": { "...": "the run arguments, with book_sri when the book is known" },
    "my_task": { "num_games": 200, "start": 0, "stats": { "...": "..." } }
  },
  "task_id": 0,
  "duration": 0.05
}
```

**No task**: `{"task_waiting": false, "duration": N}`, with an `info` string
when the server is too busy or the chosen run needs no more games, and an
`error` string
when the worker is blocked, its name is already in use, or the account's
machine limit is reached.

### POST /api/update_task

Reports the results of the task so far. `stats` carries the cumulative
counts:

```json
{
  "wins": 10, "losses": 5, "draws": 15, "crashes": 0, "time_losses": 0,
  "pentanomial": [0, 1, 9, 4, 1]
}
```

The counts must agree with the pentanomial: wins, losses and draws add up to
twice the game pairs, and the win-loss difference and the draws follow from
the pairs. An SPSA run also sends `spsa`,
`{"wins", "losses", "draws", "num_games", "sig"}`, the batch's results, where
`num_games` is even and equals the sum of the three counts, and `sig` is the
signature `request_spsa` returned.

**Response**: `{"task_alive": true, "duration": N}` while the task runs, and
`"task_alive": false` once the task is finished, inactive or stopped, with an
`info` or `error` string where the server explains why.

### POST /api/beat

Keeps the task alive between updates.

**Response**: `{"task_alive": true | false, "duration": N}`.

### POST /api/request_spsa

Returns the parameters for the next SPSA batch:

```json
{
  "w_params": [{ "name": "string", "value": 0.0, "...": "the step values" }],
  "b_params": [{ "name": "string", "value": 0.0, "...": "the step values" }],
  "sig": 0,
  "task_alive": true,
  "duration": 0.01
}
```

For an inactive task: `{"task_alive": false, "info": "...", "duration": N}`.

### POST /api/failed_task

Marks the task failed and records `message` on the event log.

**Response**: `{"duration": N}`, or `{"task_alive": false, "info": "...",
"duration": N}` when the task is already inactive.

### POST /api/stop_run

Stops the run and records `message` on the event log. The account needs at
least 1000 CPU hours.

**Response**: `{"duration": N}`. The refusals return HTTP 401: an account
under 1000 CPU hours (the request is still logged, marked `(not authorized)`,
and the task is made inactive) and a run that is already finished.

### POST /api/upload_pgn

Stores the gzip-compressed games of the task, `pgn` in base64. The decoded
data must start with the gzip signature.

**Response**: `{"duration": N}`.

This endpoint runs on a non-primary backend and is outside
`PRIMARY_ONLY_WORKER_API_PATHS`.

### POST /api/worker_log

Records `message` on the event log. A `run_id` requires a `task_id`, so the
server can check that the worker holds that task.

**Response**: `{"duration": N}`.

## Read-only endpoints

These endpoints take no worker credentials. The MCP endpoint serves the same
data to Model Context Protocol clients; see [MCP endpoint](mcp.md).

Some requests need a login: the session cookie from `POST /login`, or an API
token. Without one, they return HTTP 401 before any run is read, with a JSON
error payload, a `WWW-Authenticate: Bearer` header, and `Cache-Control:
no-store`. The session of a blocked or removed user, or one from before the last
password change, counts as no login. An answer that needed a login also carries
`Cache-Control: no-store`.

| Endpoint | Without a login |
|---|---|
| `GET /api/active_runs` | Served |
| `GET /api/finished_runs` | Served for page 1, or with a recent `timestamp` |
| `POST /api/actions` | Served for the run-scoped filters below |
| `GET /api/get_run/{id}` | Served for a recent run |
| `GET /api/get_elo/{id}` | Served for a recent run |
| `GET /api/get_task/{id}/{task_id}` | HTTP 401 |
| `GET /api/calc_elo` | Served |
| `GET /api/nn/{id}` | Served |
| `GET /api/pgn/{id}` | Served |
| `GET /api/run_pgns/{id}` | Served |
| `GET /api/rate_limit` | Served |
| `POST /api/revoke_token` | Served |
| `POST /api/upload_net/{name}` | HTTP 401: it takes an API token only |

A run is recent when its ID was created within the last
`ANONYMOUS_RUN_MAX_AGE_DAYS` days (`http/settings.py`). The age comes from the
ObjectId, whether or not the run has finished.

### API tokens

A script identifies its user with an API token in the `Authorization` header:

```bash
curl -H "Authorization: Bearer $FISHTEST_TOKEN" \
  "https://tests.stockfishchess.org/api/get_task/$RUN_ID/0"
```

- A user creates, replaces, and revokes their tokens on the `/user` page. A
  token has one scope, and a user has at most one token of each. Each scope
  also allows what the scopes above it in the table allow:

  | Scope | Allows |
  |---|---|
  | `read` | the requests in this section that need a login, and the [MCP endpoint](mcp.md#authentication) |
  | `write` | the requests that change data, such as [`POST /api/upload_net/{name}`](#post-apiupload_netname) |
  | `admin` | the requests that need an approver |

- A token on a request that needs a higher scope returns HTTP 403 with
  `WWW-Authenticate: Bearer error="insufficient_scope", scope="SCOPE"`, which
  names the scope the request needs (RFC 6750, section 3.1).
- Only an approver creates an `admin` token. An `admin` token whose user is no
  longer an approver is deleted the next time it is used.
- The page shows a new token once. The server stores only its SHA-256 hash.
- A token stops working at the end of the lifetime chosen when it is created,
  one of `API_TOKEN_LIFETIMES_DAYS` (`http/settings.py`). The database then
  deletes it.
- A token is `fst_` and 49 letters and digits: 43 random characters, then their
  CRC-32 (zlib) in 6 base-62 digits, `0-9A-Z` then `a-z`, most significant
  first. A secret scanner matches `fst_[0-9A-Za-z]{49}` and checks the last 6
  characters offline. The server refuses a token whose checksum fails without
  reading the database.
- Changing the password, being blocked or unblocked, and removal of the account
  revoke every token, so a user is never unblocked with a working one. A blocked
  or pending user cannot create a token.
- A token whose user is blocked or removed in the database, outside the app, is
  deleted the next time it is used.
- Requests that need a login or a token are limited per user, whether a
  session or a token of any scope makes them, and per server instance:
  `API_TOKEN_RATE_PER_SECOND` a second on average, in bursts of up to
  `API_TOKEN_BURST` (`http/settings.py`). Past the limit they return HTTP 429
  with `Retry-After` and `Cache-Control: no-store`. Requests that need neither
  are not counted.
- The `/user` page shows when each token was last used, to the hour.
- An approver revokes every token of a user on the user's `/user/{username}`
  page.
- Whoever holds a token can end it without a login, with
  [`POST /api/revoke_token`](#post-apirevoke_token). A token found in a public
  place, such as a published script, is ended this way.
- Only the endpoints in this section and the
  [MCP endpoint](mcp.md#authentication) accept a token. Web pages and worker
  endpoints do not.
- A token in a query string is ignored.
- An unknown, expired, or revoked token, or the token of a blocked or pending
  user, counts as no credential: public requests are served and the rest return
  HTTP 401 with `WWW-Authenticate: Bearer error="invalid_token"`.
- Browser pages on other origins cannot send the header, because these endpoints
  answer no preflight request.

### GET /api/active_runs

Returns every unfinished run as a JSON object keyed by run ID, without
`tasks`, `bad_tasks` and the SPSA parameter history. The feed can lag by a
few seconds.

### GET /api/finished_runs

Returns 50 finished runs per page, keyed by run ID.

| Parameter | Content |
|---|---|
| `page` | required, 1-based |
| `username` | only this submitter's runs |
| `success_only` | any non-empty value keeps only accepted runs |
| `yellow_only` | any non-empty value keeps only yellow runs |
| `ltc_only` | any non-empty value keeps only long time control runs |
| `timestamp` | a UNIX timestamp, 10 digits with optional fraction; keeps the runs updated since then |

Without a login, a page after the first needs a `timestamp` within the last
`ANONYMOUS_RUN_MAX_AGE_DAYS` days.

### POST /api/actions

Returns up to 200 event-log entries matching the JSON query body, newest
first. The body is a MongoDB filter, validated against `action_query_schema`
before the database is handed it. A body over the size limit is a `413`.
With a login, a body that is not JSON, or a filter outside the table below, is
a `400` with a fixed error that does not name the part that failed. A filter
MongoDB does not answer within 2000 ms is a `503`: a filter on `action`,
`username`, `run_id` or `time` is read from an index, one on another field
alone reads the whole collection. The response allows any origin.

What a filter may say:

| Part | Accepted |
|------|----------|
| Fields | `action`, `username`, `worker`, `run_id`, `run`, `task_id`, `time`, `message`, `nn`, `user` |
| Match | a JSON constant (equality), or a document of comparisons |
| Comparisons | `$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`, `$nin` |
| Boolean | `$and`, `$or`, `$nor`, over filters of the same shape |
| Sizes | a body of at most 64 KiB, at most 1000 terms in an `$in`/`$nin`, at most 16 clauses in a boolean |

Anything else is refused, which is the point of listing rather than excluding:
`$where`, `$expr`, `$function` and `$accumulator` each run a caller's code on
the database server, and `$regex` backtracks. An empty body `{}` matches every
action, so it returns the 200 most recent.

Without a login the body must select runs, and may contain only these keys.
Any other body returns HTTP 401. The actions of an old run are left out of the
answer.

| Key | Value |
|---|---|
| `run_id` (required) | A run ID, or `{"$in": [run IDs]}` with at most `ANONYMOUS_ACTIONS_RUN_IDS_MAX` IDs (`schemas.py`) |
| `action` | `finished_run`, `stop_run`, `delete_run`, or `new_run`, or `{"$in": [those names]}` |
| `time` | `{"$gte": number}`, an integer MongoDB stores or a finite float |

### GET /api/get_run/{id}

Returns the run without `tasks`, `bad_tasks` and the SPSA parameter history.
The response allows any origin.

### GET /api/get_task/{id}/{task_id}

Returns one task. `task_id` is the task's index, or the index followed by
`bad` for a task in `bad_tasks`. The worker's `unique_key` is cut to its
first 8 characters and `remote_addr` is masked.

### GET /api/get_elo/{id}

Returns the run, stripped as `get_run` strips it, with the SPRT analysis under
`elo`. A run without SPRT returns `{}`.

### GET /api/calc_elo

Computes Elo from game counts.

| Parameter | Content |
|---|---|
| `LL`, `LD`, `DDWL`, `WD`, `WW` | pentanomial counts; take precedence over W/D/L |
| `W`, `D`, `L` | win, draw and loss counts |
| `elo0`, `elo1` | SPRT bounds, both or neither; each at most 10 in magnitude, `elo1` at least `elo0 + 0.5` |
| `elo_model` | `BayesElo`, `logistic` or `normalized` (default); read only with SPRT bounds |

Without SPRT bounds it returns `{"elo", "ci", "LOS"}`; with them, the SPRT
analysis with `alpha` and `beta` fixed at 0.05. At most 2^32 games.

### GET /api/nn/{id}

Counts a download of the network and redirects (HTTP 302) to
`<base>/nn/<id>`, where `<base>` is `FISHTEST_NN_URL`, or the request's own
scheme and host when the variable is unset.

### GET /api/pgn/{id}

Downloads the games of one task, `id` being `<run_id>-<task_id>.pgn`, served
with `Content-Encoding: gzip`.

### GET /api/run_pgns/{id}

Downloads the games of every task of a run as one gzip file. `id` must be
`<run_id>.pgn.gz`.

### GET /api/rate_limit

Returns the server's GitHub API rate limit.

### POST /api/revoke_token

Ends the API token in the JSON body, `{"token": "fst_..."}`, without a login.
The answer is `{}` with HTTP 200 whether or not the token existed, so it tells
nothing about a token (RFC 7009, section 2.2). A body over 1 KiB is a `413`; a
body that is not a JSON object with one `token` string is a `400`. The server
log names the owner of a token that ended.

```bash
curl -X POST -H "Content-Type: application/json" \
  -d '{"token": "fst_..."}' https://tests.stockfishchess.org/api/revoke_token
```

### POST /api/upload_net/{name}

Uploads a net with an API token of the `write` scope. A session does not
admit the request, so no other site's form can upload for a logged-in user.
The body is the net itself, shorter than `NETWORK_SIZE_MAX` bytes (`nets.py`).
`name` is `nn-`, the first 12 hexadecimal digits of the net's SHA-256, and
`.nnue`. The server checks and stores the net as the `/upload` page does, with
the same bounds (`nets.py`), and answers `{"name": NAME}` with HTTP 201.

| Request | Answer |
|---|---|
| No token, or one the server refuses | `401`, before the body is read |
| A token of the `read` scope | `403`, `insufficient_scope`, before the body is read |
| A body of `NETWORK_SIZE_MAX` bytes or more | `413`, nothing stored |
| A name that is not of that form, or a hash that does not match it | `400`, nothing stored |
| A name the server already holds | `409` |
| A user who uploaded `NETS_PER_DAY_MAX` nets in the last 24 hours | `429`, nothing stored |
| A net that would leave less than `NETS_DISK_FREE_MIN` bytes free on the disk | `507`, nothing stored |
| `NET_UPLOADS_AT_ONCE` uploads already in progress on the instance | `503`, before the body is read |

```bash
curl --data-binary @nn-0123456789ab.nnue \
  -H "Authorization: Bearer $FISHTEST_TOKEN" \
  -H "Content-Type: application/octet-stream" \
  https://tests.stockfishchess.org/api/upload_net/nn-0123456789ab.nnue
```

## Validation

Request bodies are validated against the valgebra schemas in `schemas.py`:

- `action_query_schema`: the MongoDB filter `POST /api/actions` takes, which
  states what a filter may ask rather than what a document is.
- `anonymous_actions_query_schema`: the `POST /api/actions` body of a request
  without a login, a subset of `action_query_schema`.
- `api_access_schema`: the credentials, `password` and
  `worker_info.username`; other keys are allowed.
- `api_schema`: the whole body of every worker endpoint except
  `request_version`.
- `gzip_data`: the decoded PGN upload starts with the gzip signature.

A failed validation returns HTTP 400. The error of a worker request outside
`api_schema` lists the first five failures.

A request body is standard JSON (RFC 8259) in UTF-8. `NaN`, `Infinity` and
`-Infinity`, an unpaired surrogate escape, a leading byte order mark, and
nesting past the parser's depth limit are not, and a body with any of them is
a `400` with the error `request is not json encoded`. A number past the float
range, such as `1e400`, is JSON but reads as an infinity: every worker endpoint
but `/api/request_version`, which checks the access fields alone, refuses it in
a float field, and an `/api/actions` filter may compare a field against it.
An integer past 64 bits, which MongoDB encodes in none, is compared as the
float it is, as `1e19` is.

## Adding a new API endpoint

1. Add the route in `api.py` with `@router.post(...)` or `@router.get(...)`.
2. Write the handler as an `async def` that wraps the request in an
   `ApiRequestShim` (`get_request_shim(request)` for a POST body), builds a
   `WorkerApi` or `UserApi` on it, and runs the method with
   `run_in_threadpool`.
3. Return a dict with `"duration"` (`GenericApi.add_time()`).
4. Refuse a request with `GenericApi.handle_error()`, which raises
   `HTTPException` with the error dict as its detail.
5. Add a schema in `schemas.py` if the endpoint accepts structured input.
6. Add a contract test in `tests/test_api.py`.
7. If the endpoint requires worker authentication, add its path to
   `WORKER_API_PATHS` in `api.py`.
8. If a scraper can make a read endpoint costly, call `UserApi.require_login()`
   or `require_login_for_old_run()` before reading any run, and add the endpoint
   to the table under "Read-only endpoints".
