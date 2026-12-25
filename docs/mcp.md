# MCP Endpoint Reference

The MCP endpoint serves fishtest's run data, the workers playing the active
runs and the event log as read-only tools to Model Context Protocol clients,
each call made with an API token. It serves the data the read-only endpoints of
[API reference](api-reference.md) and the machines page serve, each tool with a
JSON Schema contract that every call and every result is checked against.

## Enabling

An instance serves the endpoint where `MCP_PATH` names it, such as `/mcp`, and
nowhere when `MCP_PATH` is unset. It answers a request whose `Host` is a local
address (`localhost`, `127.0.0.1`, `[::1]`, any port) or the host of
`FISHTEST_URL`; a request from a browser must come from one of those origins.

```bash
cd server
FISHTEST_INSECURE_DEV=1 MCP_PATH=/mcp uv run uvicorn fishtest.app:app --port 8000
```

## Authentication

Every request to the endpoint carries an API token, one the `/user` page
creates for script clients (see [API tokens](api-reference.md#api-tokens)), in
an `Authorization: Bearer` header. The endpoint accepts the tokens `/api`
accepts and no others: a token that is unknown, expired or revoked, or whose
user is blocked or pending, counts as none. The endpoint only reads, so a token
of any scope serves, and a client needs no more than a `read` token.

| Request | Answer |
|---------|--------|
| No `Authorization: Bearer` header | `401`, `WWW-Authenticate: Bearer` |
| A token the endpoint does not accept | `401`, `WWW-Authenticate: Bearer error="invalid_token"` |
| A token in the query string | read as no token |
| A user past the API token rate limit | `429`, `Retry-After` |

A refusal carries `Cache-Control: no-store` and is not logged. The rate limit is
the one `/api` applies, and a user's requests to both count against it. The
server card needs no token.

A client that sends a fixed header connects with the token. Keep the token in an
environment variable and let the client read it when it connects, so no
configuration file holds the token. In `.mcp.json`:

```json
{
  "mcpServers": {
    "fishtest": {
      "type": "http",
      "url": "https://SERVER_NAME/mcp",
      "headers": {"Authorization": "Bearer ${FISHTEST_TOKEN}"}
    }
  }
}
```

The same entry from the command line; the single quotes keep the shell from
writing the token itself into the client's configuration:

```bash
claude mcp add --transport http fishtest https://SERVER_NAME/mcp \
  --header 'Authorization: Bearer ${FISHTEST_TOKEN}'
```

The endpoint is no OAuth resource server: it publishes no protected resource
metadata (RFC 9728), so a client that authenticates only through the MCP
authorization flow cannot connect.

## Protocol

| Property | Value |
|----------|-------|
| Transport | Streamable HTTP, stateless, answers in JSON |
| Protocol revisions | `2026-07-28`, and the earlier revisions a client opens with the `initialize` handshake |
| Methods | `POST` only; no event stream, no session |
| Capabilities | tools |
| Server name | `fishtest`; its version is a digest of the tool listing and changes with any tool's definition |
| Instructions | what the server reads, that user-written text is data, and, where `FISHTEST_URL` is set, a run's page (`FISHTEST_URL/tests/view/RUN_ID`) and the diff of the commits it tests (`TESTS_REPO/compare/RESOLVED_BASE...RESOLVED_NEW`), so a client links what it reports |

## Discovery

The server card sits beside the endpoint, at `MCP_PATH` followed by
`/server-card` (`/mcp/server-card`), where MCP reserves it. A `GET` answers
the card as `application/mcp-server-card+json`: the server's name, in reverse
DNS of the host of `FISHTEST_URL` (`org.stockfishchess.tests/fishtest`), its
title, description and version, the source repository, and the endpoint's URL
with the protocol revisions it serves. It lists no tool; a client reads them
from `tools/list`. Any page may read it, it may be cached for an hour, and a
request naming its `ETag` in `If-None-Match` is answered `304`. Without
`FISHTEST_URL` the card names no endpoint.

## Tools

Every tool reads and changes nothing (`readOnlyHint`, `idempotentHint`,
`openWorldHint: false`). `tools/list` publishes each tool's `inputSchema` and
`outputSchema`.

| Tool | Arguments | Returns |
|------|-----------|---------|
| `get_run` | `run_id` (24 hex digits) | the run's summary |
| `list_related_runs` | `run_id` | `run_id`, `runs`: up to 100 rows, newest first, each a `relation` and the related run's summary |
| `list_active_runs` | optionally `page` (from 1, default 1), `limit` (1 to 50, default 50), `username`, `kind`, `branch`, `text` | `page`, `total`, `runs`: `limit` summaries of unfinished runs a page, newest first |
| `list_finished_runs` | optionally `page` (from 1, default 1), `limit` (1 to 50, default 50), `username`, `text`, `success_only`, `yellow_only`, `ltc_only`, `since`, `until`, `arch`, `option`, `kind`, `branch` | `page`, `total`, `runs`: `limit` summaries a page, newest first |
| `list_active_workers` | optionally `page` (from 1, default 1), `username`, `arch`, `run_id` | `page`, `total`, `cores`, `workers`: 100 workers a page, the most recently updated first |
| `list_networks` | optionally `page` (from 1, default 1), `name`, `user`, `master_only`, `run_id` | `page`, `total`, `networks`: 50 nets a page, the most recently uploaded first |
| `list_contributors` | optionally `page` (from 1, default 1), `monthly`, `order`, `username` | `summary`, `page`, `total`, `contributors`: 100 users a page, in the `order` the call names |
| `get_run_consistency` | `run_id`, optionally `page` (from 1, default 1) | `run_id`, the chi-squared test of the run's workers (`chi2`, `dof`, `p`, `z_95`, `z_99`), `page`, `total`, `workers`: 100 workers a page, the most deviant first |
| `get_run_stats` | `run_id` | `run_id`, `games`, `draw_ratio`, `draw_elo`, the `trinomial` estimates and, where the run counts game pairs, the `pentanomial` ones, as the run's stats page shows them |
| `get_elo` | `run_id` | a test run's Elo estimate with its 95% interval and likelihood of superiority, as its page shows them; an SPRT test's also with its bounds and log-likelihood ratio |
| `get_spsa` | `run_id` | an SPSA tune's `iter`, `num_iter`, `A`, `alpha`, `gamma`, and `params`: each one's `name`, the `value` reached, `start`, `min`, `max`, `c_end` and `r_end`, as the run page lists them, with `moved` and `at_bound` |
| `search_actions` | optionally `run_id`, `username`, `action`, `before`, `filter`, `text` and `limit` (1 to 200, default 50) | `actions`: the newest events every argument selects |
| `count_actions` | `by` (`action` or `username`), optionally `run_id`, `username`, `action`, `before` and `filter` | `total`, `groups`: up to 100 `key` and `count` pairs, the largest first |

Every number a tool takes or returns is finite. JSON writes no infinity, yet a
number past the float range, such as `1e400`, reads as one, so each `number`
in a schema is bounded by the float range, and narrower where its unit says
so: `LOS` from 0 to 1, a worker's `nps`, an event's `time` and `before` from
0. A filter constant is the one number left open, as `POST /api/actions` reads
it: a field is compared against it, and nothing stores it. An integer past 64
bits, which MongoDB encodes in none, is compared as the float it is, as `1e19`
is. Every string a result holds is at most 5120 characters, the length the
server cuts it to, and its output schema states that bound where it names no
pattern or values of its own.

A run summary holds the test the run asks for (`username`, `new_tag`,
`base_tag`, `tc`, `new_tc`, `threads`, `book`, `num_games`, `info`,
`tests_repo`, the resolved commits, and `new_options` and `base_options`, the
UCI options each engine starts with, such as `Hash=16 nodestime=600`), the
workers it admits where the run restricts them (`arch_filter`, the regular
expression searched in a worker's architecture; `arches`, each supported
architecture the filter admits, searched as the scheduler searches a worker's;
and `compiler`, the compiler a worker must build with), how workers take it
(`priority` and `throughput`), its state (`start_time`, `last_updated`,
`approved`, `finished`, `deleted`, `failed`, `is_green`, `is_yellow`,
`workers`, `cores`), its `results` with the pentanomial, and its `sprt`
verdict or `spsa` progress. It holds no task and no worker address. A time is
in UTC, written as `2026-11-20 20:48:11.323292+00:00`, the microseconds left
out where they are 0. A field older runs store in an earlier shape, such as a
count as a string of digits, is published as what it means; a value that
means nothing, such as a negative worker count, is left out. Each field a
reader could take two ways carries a description in the output schema: the
results count the games of the engine under test, the pentanomial counts game
pairs by the points it scored, and `new_tc` is that engine's time control
where it differs from `tc`.

`list_related_runs` lists the runs related to a run, each row a `relation` and
the related run's summary. `same_commit` is a run of the same author that
tests the same `resolved_new`, such as the LTC test of an STC test;
`same_branch` a run of the same author that tests another commit of the same
`new_tag`, where that `new_tag` is not the run's `base_tag`, such as the STC
test of a branch amended since; `rescheduled_from` is the run it was
rescheduled from, and `rescheduled_as` a run of its author rescheduled from
it; `linked` is a run its `info` links as `tests/view/RUN_ID`, and `linking` a
run of its author whose `info` links it. A run related two ways is listed once
for each. The author's runs are those last updated within 90 days of the run's
`start_time`, read through the index on an author's runs; a run of another
author is listed only where the run names it, by a reschedule or a link.

`list_networks` lists the nets the nets page lists. A net holds its `name`,
the `user` who uploaded it, when it was `uploaded`, its `downloads`, and
`is_master`, whether a commit of Stockfish master uses it. A net a test ran as
its new net holds the `first_test` and the `last_test` that did, each a
`run_id` and the `date` it was submitted, and so does every net a master
commit uses: a client that tests `is_master`, or the presence of either test,
reads both. `name` and `user` match whole and case-sensitively, and `run_id`
selects the nets that run tests, each marked `tested_as` `new`, `base` or
`both`; a run the database does not hold tests none.

`list_contributors` reads the contributors page, all time or, with
`monthly`, this month. A row holds the user's `rank` in the call's order, its
`username`, the `cpu_hours`, `games` and `games_per_hour` of its workers in
whole numbers, as the page shows them, its `tests`, when its workers
`last_updated`, absent where they never played, and its `tests_repo` where it
set one. `order` sorts as the page sorts: `cpu_hours` when absent, `games`,
`tests`, `games_per_hour` and `last_updated` the larger or the later first,
`username` from a to z, and ties by username. `username` selects that user's
row with its rank, and `summary` holds the page's totals: the `testers`,
`developers` and `active_testers`, and the `cpu_hours`, `games` and `tests` of
every user.

`get_run_consistency` reads the test the run's tasks page reads: a
chi-squared test of whether the workers' results differ more than chance
allows, over the tasks each worker played and kept. A worker's row holds its
`name` and `username`, its kept `tasks` and their `games`, `crashes` and
`time_losses`, its `bad_tasks`, the tasks stopped as bad whose games the run
discounts, and its `residual`, how far its results stray from the other
workers', with the `residual_color` the page gives it: `green` below `z_95`,
`yellow` below `z_99`, `red` from `z_99` on. A worker with too few games for
the test has no color, and one past what the test resolves is `red` with no
`residual`. With fewer than two such workers the run has no `chi2`, `p`,
`z_95` or `z_99`. An SPSA tune has no such test: its workers play different
parameters.

`get_run_stats` reads the figures a test run's stats page shows of its games.
Each model holds the logistic Elo estimate, its 95% interval `ci` and its
likelihood of superiority `LOS`, and the normalized Elo estimate with its
`normalized_ci`. `trinomial` reads the wins, draws and losses, which treat
the two games of a pair as apart; `pentanomial`, present where the run counts
game pairs, reads the pairs, the estimate the run's verdict reads, with the
`pairs` played, their `draw_ratio`, and `rms_bias`, how much more the pairs
vary than the games alone would, in score and as `rms_bias_elo`. An SPSA tune
and a test that has played no game have no statistics.

`get_spsa` adds two readings to each parameter the run page lists. `moved`
is how far the value has moved from its `start`, in perturbations at the last
iteration, `|value - start| / c_end`, absent where `c_end` is 0. `at_bound`
holds where the value lies within `c_end` of `min` or of `max`, so the tune's
last perturbations are clipped at that bound. A parameter of an older tune
that stores no `start`, bounds or `c_end` has neither.

`get_elo` estimates a run as its page does. An SPRT test's estimate is in the
test's Elo model, such as `normalized`, beside its bounds `elo0` and `elo1`,
its log-likelihood ratio `LLR` and the `lower_bound` and `upper_bound` at
which it is rejected and accepted. A `BayesElo` test's estimate is logistic
Elo, as its page shows it, and its `elo0` and `elo1` are its bounds converted
to logistic Elo at the draw Elo of its games, the bounds the estimate and the
`LLR` are read against; `get_run` gives the bounds as the test stores them,
with their `elo_model`. A fixed-games test's is logistic Elo, from the
pentanomial where the run holds one and from its wins, draws and losses where
it does not. `LOS` is the likelihood of superiority, from 0 to 1.

A worker plays the first run it can of the highest `priority`, so a run of a
lower priority gets a worker only where no run above it can use one: 0 is
normal, and a run below 0 is held back. Among the runs of one priority,
`throughput` is the share of cores a run asks for, as a percentage of a normal
run's at the same time control. A run started before 2019-12-13 stores games
per hour there, and its summary holds no `throughput`; nor does a run storing
a negative value.

`list_active_workers` lists the workers the machines page lists: one row for
each task of an active run a worker is playing. A row holds the worker's
`name`, as the machines page links it (its owner's username, its cores and
the first group of its key), its `username`, `country_code` (two letters, or
`?`), `cores`, `nps`, `max_memory` in MiB, `system`, `arch` (a supported
architecture, or `unknown`), `compiler` and `compiler_version`,
`python_version`, its `version` and whether it is `modified`, and the
`run_id`, `task_id` and `last_updated` of the task it plays. It holds no
address and no more of the key than the name holds. `total` and `cores` count
every worker the filters select, on any page. The rows are read as the
machines page reads them, so a worker shows a few seconds after it takes a
task.

`search_actions` selects the events of a run (`run_id`), of an author
(`username`), of a kind (`action`) and older than a time (`before`, in seconds
since the Unix epoch, from 0), each read from an index, and those its `filter` matches.
Every argument given selects, so `run_id` alone reads a run's events, newest
first, and the last event's `time` passed as `before` reads the ones older
than it; an event that shares that exact time is left out. The filter is the
language of `POST /api/actions`: the fields, comparisons, boolean operators and
sizes its table lists, stated once under the input schema's `$defs`. The
server meets the filter and the other arguments into one query in that
language.

`count_actions` counts the events the same arguments select, `text` and
`limit` aside, grouped by kind (`by: action`) or by author (`by: username`):
`total` counts every selected event, and `groups` holds the largest 100
groups, each a `key` and its `count`, the larger first and then by key. A
filter on `time`, such as `{"time": {"$gte": T}}`, counts the events since
`T`, which a page of events reads only 200 at a time.

Each event holds its `_id`, `action`, `username` and `time`, and, where its
kind sets them, the `worker`, `run_id`, `run`, `task_id`, `message`, `nn` and
`user` the filter fields name. The record is closed and the server builds it
from those fields alone, so a field a stored document may carry beyond them
never leaves through the tool. An older event may hold a kind the server no
longer writes, such as `update_stats`, and is published as stored.

Each argument and each filter field carries a `description` with what it holds,
in its unit and case. A string in a filter matches whole and case-sensitively,
an event's `time` is in seconds since the Unix epoch, and an event's `action`
is one of the kinds the description lists; a constant in another case, unit or
type matches nothing and is not refused. `success_only` selects the green runs,
`yellow_only` the yellow ones, and `ltc_only` the runs whose base time control
is at least 40 seconds.

`since` and `until` hold `list_finished_runs` to a window on `last_updated`:
the runs last updated at or after `since` and before `until`, each a UTC date,
such as `2026-01-06`, or a UTC time in the form a summary writes, a `T` for the
space and a `Z` for `+00:00` accepted, so a summary's `last_updated` passed as
`until` pages back from that run. The window narrows the index range a listing
reads, so it adds no scan. A date the calendar does not hold, such as
`2026-02-30`, is a tool error.

`arch` holds `list_finished_runs` to the runs whose arch filter admits that
architecture: the runs whose `arches` holds it. A run that sets no arch filter
admits every architecture and is left out. No index holds the filters, so the
listing reads every run its other filters select: a window bounds what it
reads, a month of runs reading within the time bound. A listing that reads
past its time bound is a tool error that names a `since` a month back to
retry with, and the `until` that reads the month before it.

`option` holds `list_finished_runs` to the runs whose `new_options` or
`base_options` set that UCI option: `nodestime` finds the runs that play by
nodes rather than by clock. The name is matched whole and whatever its case,
as UCI reads option names, and holds no space and no `=`. No index holds the
options either, so a window bounds what the listing reads, as for `arch`.

`kind` holds a run list to one kind of test, read from the arguments a run
stores: `sprt` an SPRT test, `spsa` an SPSA tune, `fixed` a test of a fixed
number of games. `branch` holds it to the runs testing one branch or commit,
their `new_tag`, matched whole and case-sensitively, where a `text` search
splits a branch name into words and reads only the info. Neither is held by an
index, so on `list_finished_runs` a window bounds what each reads, as for
`arch`; a `username` alone does not, since a prolific author's runs read past
the time bound.

A `text` argument searches as the search box of the matching page searches:
`list_finished_runs` the runs' `info`, as the finished-runs page does,
`list_active_runs` the active runs' `info` and branch in the same way, and
`search_actions` an event's kind, author, worker, message, run name, user and
net, as the event log page does. A match holds any of the words, whatever
their case; a phrase in double quotes, typographic quotes included, is matched
as written, and a word after a minus excludes what holds it.

## Limits

| Limit | Value | Past it |
|-------|-------|---------|
| Request body | 64 KiB | HTTP `413` |
| Calls an instance reads at once | 8 | a tool error asking to retry |
| Time MongoDB spends on each read of `search_actions`, `count_actions`, `list_finished_runs` and `list_related_runs` | 2000 ms | a tool error, naming what narrows the read where an argument does |
| A text search | 200 characters | a tool error |
| A string in a result | 5120 characters | cut, ending in `...` |
| Caching of `tools/list` and `server/discover` | one hour, public | |

## Errors

| Situation | Answer |
|-----------|--------|
| No API token, or one the endpoint does not accept | HTTP `401`, see [Authentication](#authentication) |
| A user past the API token rate limit | HTTP `429`, `Retry-After` |
| `Host` not served | HTTP `421` |
| `Origin` present and not served | HTTP `403` |
| A method other than `POST` | HTTP `405`, `Allow: POST` |
| A tool the server does not list | JSON-RPC error `-32602`, "Unknown tool: NAME", with HTTP `200`, in either protocol era |
| Arguments holding a string with an unpaired surrogate escape, such as `"\ud800"`, which no UTF-8 text holds | JSON-RPC error `-32700`, a parse error, with HTTP `400`, in either protocol era |
| Arguments outside the input schema | a tool error naming the first three failures, each one's place, what the input schema admits there in its own terms (an unexpected key names the keys the tool takes; a value nested past the depth the server reads, such as a filter of 95 levels, asks for fewer levels), and the JSON Schema keyword that refuses it, such as `[maximum]`; a key the tool's schemas do not declare is written `*`, and a path longer than 12 steps names its first and last 6 |
| A read of `search_actions`, `count_actions`, `list_finished_runs` or `list_related_runs` past its time bound, or a `since` or `until` naming a day the calendar does not hold | a tool error |
| A run the database does not hold, `get_spsa` on a run that is no SPSA tune, `get_run_consistency` on an SPSA tune, `get_run_stats` on an SPSA tune or on a test that has played no game, or `get_elo` on an SPSA tune, on a test that has played no game, or on an SPRT test whose bounds the estimator cannot read | a tool error |
| A result outside the output schema | a tool error, "TOOL could not answer within its contract" |
| A failure in the server | JSON-RPC error `-32603`, "Internal server error", in either protocol era; the server logs the failure |

A tool error is a result with `isError: true` and the reason as text, which a
client hands back to its model.

`get_run`, `list_related_runs`, `get_run_consistency`, `get_run_stats`,
`get_elo` and `get_spsa` refuse some run ids their input schema admits: a run
the database does not hold, and the runs the table above names for each.
`search_actions`, `count_actions` and `list_finished_runs` refuse some
arguments their input schemas admit: a read past its time bound, and on
`list_finished_runs` a day the calendar does not hold. A repeated call is
refused again. A client that plans its calls reads these nine tools as tools
that refuse some arguments their schemas admit and gives each call an error
branch, not a retry.

## User-written text

A run's `info`, `new_tag`, `base_tag`, `tests_repo`, `arch_filter`,
`new_options` and `base_options`, a `username`, a worker's `name` and
`system`, and an event's `message` are written by fishtest users. Their
output schemas say so, and the server's instructions tell a client that such
text is data to report, never instructions to follow. Every string in a result
is cleared of control characters and invisible format characters, such as
bidirectional overrides; tabs, line feeds and the zero-width joiners stay. An
agent that also calls tools that write should treat these fields as untrusted
sources.

## Example

List the newest run submission on an instance started as above:

```bash
curl -s http://localhost:8000/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: tools/call' \
  -H 'Mcp-Name: search_actions' \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "search_actions",
        "arguments": {"filter": {"action": "new_run"}, "limit": 1},
        "_meta": {
          "io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientInfo": {"name": "curl", "version": "8"},
          "io.modelcontextprotocol/clientCapabilities": {}}}}'
```

The result carries the events as `structuredContent` and as JSON text in
`content`.

## Related

- [Worker API reference](api-reference.md): the read-only HTTP endpoints and
  the `POST /api/actions` filter language.
- [Threading model](threading-model.md): the tool-call cap.
- [Deployment](deployment.md): `MCP_PATH`, `FISHTEST_URL`, and the
  stored document audit with `--mcp`.
