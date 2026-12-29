# Development Guide

## Prerequisites

| Component | Minimum version | Purpose |
|-----------|-----------------|---------|
| Python | >= 3.15 | Server Runtime |
| Python | >= 3.8 | Worker Runtime |
| MongoDB | mongod service | Data store |
| uv | -- | Python package manager |

nginx is not required for single-instance development. For multi-instance
local testing, see the [nginx development config](#nginx-development-config)
section below.

## Installation

```bash
cd server && uv sync && uv sync --group test
```

This installs all runtime and test dependencies into a virtual environment at
`server/.venv`.

## Running the development server

```bash
cd server
FISHTEST_INSECURE_DEV=1 uv run uvicorn fishtest.app:app --reload --port 8000
```

No concurrency flags are needed in development. The async event loop handles
concurrent requests natively.

Setting `FISHTEST_INSECURE_DEV=1` enables an insecure fallback secret key
for cookie signing. This must never be used in production.

### Running the worker with the development server

The worker must authenticate against `/api/request_version`, so the username
must exist in the local MongoDB and must not be `pending` or `blocked`.

After starting the server with the command above, run the worker in a second
terminal:

```bash
cd worker
uv run worker.py USERNAME PASSWORD --protocol http --host 127.0.0.1 --port 8000
```

### OpenAPI documentation

To enable the interactive OpenAPI docs (`/docs`, `/redoc`, `/openapi.json`)
during development:

```bash
OPENAPI_URL=/openapi.json FISHTEST_INSECURE_DEV=1 uv run uvicorn fishtest.app:app --reload --port 8000
```

OpenAPI docs are disabled in production (`openapi_url` defaults to `None`,
which prevents FastAPI from registering the `/openapi.json`, `/docs`, and
`/redoc` routes). Setting `OPENAPI_URL=/openapi.json` re-enables them and
exposes the `/api` routes in the Swagger UI; the UI routes are registered
with `include_in_schema=False`.

## Environment variables

The full environment variables table is in [Deployment](deployment.md).
The following subset is relevant during development:

| Variable | Default | Description |
|----------|---------|-------------|
| `FISHTEST_INSECURE_DEV` | -- | `1`, `true`, `yes` or `on` to use the insecure fallback signing secret |
| `FISHTEST_AUTHENTICATION_SECRET` | -- | The cookie signing secret, in place of the insecure fallback; 32 characters or more outside development mode |
| `FISHTEST_CAPTCHA_SECRET` | -- | reCAPTCHA secret key; `/signup` refuses every signup without it |
| `OPENAPI_URL` | (empty) | Set to `/openapi.json` to enable `/docs` and `/redoc` |
| `MCP_PATH` | (empty) | Set to a path such as `/mcp` to serve the read-only MCP endpoint there, for requests naming a local host or the host of `FISHTEST_URL` |
| `FISHTEST_PORT` | `-1` | Defaults to primary when unset |
| `FISHTEST_PRIMARY_PORT` | `-1` | Defaults to primary when unset |
| `FISHTEST_JINJA_TEMPLATES_DIR` | auto | Override Jinja2 templates directory |

When `FISHTEST_PORT` or `FISHTEST_PRIMARY_PORT` is unset or negative, the
instance is primary -- the expected mode for single-instance development.

## Linting

Run Ruff from the repo root so it uses the tracked dev tool and shared config.

```bash
uv run ruff check server worker --config pyproject.toml
```

## Running tests

Start local MongoDB, run the server test suite, then stop MongoDB:

```bash
mkdir -p .local/mongo-data
mongod --dbpath .local/mongo-data --fork --logpath .local/mongod.log
(cd server && uv run python -m unittest discover -s tests -v)
mongod --shutdown --dbpath .local/mongo-data
```

For a focused server-only loop when MongoDB is already running:

```bash
(cd server && uv run python -m unittest discover -s tests -v)
```

See [Home](index.md) for pre-commit hooks and CI workflows.

## valgebra rules

Use [valgebra](https://ppigazzini.github.io/valgebra/) for all server-side
validation. A schema denotes a set of Python values, and validation is
membership: the document is checked as it stands, never copied or coerced.

Core rules:

- Define persisted document schemas in `server/fishtest/schemas.py`.
- Treat the persisted schemas as both documentation and the final server-side
    gate for stored data.
- Write a schema as a typing annotation where typing can spell the set, and use
    `Annotated[T, ...]` with the annotated-types markers for a refinement. Reach
    for `union`, `intersection` and `complement` when the set is a combination,
    and for a predicate only when no marker expresses the check.
- Where an element is a compiled validator, write the native form: `[v]` for
    `list[v]` and `{str: v}` for `dict[str, v]`. A type checker refuses a
    variable inside a typing subscript. Where no native form exists (a set, a
    tuple, a list under `Annotated`), write the element as
    `Annotated[object, v]`, which is `v`. A constant set held in a sequence is
    `union(*values)`, not `Literal[*values]`. A list of so many items of one
    schema is `list_of(count, v)`, which the walk reads in one loop.
- Compile each schema once, at import, into a module-level `Validator`; call
    `.validate(document)` at the boundary.
- State the type a field actually stores. `int` and `float` are disjoint sets
    and a literal admits only values of its constant's type, so a field
    declared `float` rejects `0` and a field declared `0.0` rejects `0`. Where a writer disagrees with
    the schema, fix the writer: the schema is the statement of intent.
- `bool` subclasses `int`, so a bare `int` admits `True` and `False`. Declare an
    integer field with `integer`, `uint`, `suint` or `game_count`, which meet
    `int` with `complement(bool)`.
- A `float` holds `inf`, `-inf` and NaN: `load` reads a number past the float
    range, such as `1e400`, as an infinity, and `float()` reads `"inf"` and
    `"nan"`. Declare a float field with `finite_float`, `ufloat` or `sfloat`,
    which bound it on both sides, so a relation reads "finite" like any other
    bound; `at.IsFinite` is a predicate no relation reads. Leave a field a bare
    `float` only where it stores an infinity, as a bad task's `residual` does.
- Name a rule the algebra can state (`implies`, `has`, `one_of`) and intersect
    it with the record. A document then belongs to the record and to every
    rule, and a relation between schemas reads each rule.
- Write a predicate beside the record it reads. A meet asks a predicate only
    of a value its other members admit, so
    `Annotated[dict, Validator(record), at.Predicate(rule)]` runs a cross-field
    rule on the records `record` admits alone: a malformed document reports
    its fields, never a `predicate_error` from a rule that could not read
    them. The base is a type holding every member of the record, since a type
    checker refuses a validator or a call there. The record is a `Validator`:
    a bare dict in the metadata is no constraint and is ignored. `keys_in`
    stands beside the mapping whose keys it reads the same way.
- A predicate runs Python for every value it is asked of, where the rest of a
    check is one walk in Rust. Where a marker spells part of the set, write that
    part as a branch beside the predicate, as `ip_address` does:
    `settled | Validator(Annotated[str, at.Predicate(rule)])`. A union asks the
    branch that runs a predicate only of a value its other branches refuse, so
    the predicate reads what `settled` leaves, and need decide nothing of what
    `settled` holds: beside the IPv4 pattern, `ip_address` reads an IPv6 address
    alone.
- Write a union of documents that one field tells apart as records, each pinning
    that field to its own literal. valgebra then reads the field once, walks the
    one branch it names, and reports a refused document against that branch. A
    document whose field no branch pins, or that lacks it, is refused at that
    field alone, naming every branch's literal, so write no check of the field
    beside the union. Meet a rule over one branch's keys with that branch's record,
    `intersection(record, rule)`, as `action_branches` does: the rule is asked of
    that branch's documents alone.
- Write a rule that one field's constant decides as the same union, one
    `open_record` for each constant, and meet it with the document's record, as
    `runs_schema` does for a finished run and an unfinished one. A check reads
    the field and walks the one record it names, and a refusal names the field
    that breaks the rule, not the one that chose the record. Where each kind of
    document holds keys of its own, write whole records over the fields they
    share, as `task_schema` does with `running_task_schema` and
    `stopped_task_schema`. Keep `implies` for a rule on the presence of a key.
- Write a predicate as a named function. A refusal names the rule by its
    qualified name, `expected a passing is_legacy_username`, where a lambda
    reads `<lambda>`. A rule that can say what is wrong raises with that
    account, and the refusal carries the text whole: `total_games_must_match`
    names both totals, and `keys_in` names the key outside its set.
- Pass `limit=REPORT_LIMIT` to `validate`, `ensure` or `load` where the
    structure is unbounded (a run document, the caches, a worker's request):
    the report lists the full report's first failures and the walk stops there,
    so neither grows with the rest. Its first line says where it stopped: "the
    first 5 validation errors (stopped at limit=5):". Pass `limit=1` where one
    failure is all the reader uses, and let the small documents aggregate every
    failure. A reader that acts on each failure takes the full report: the
    legacy usernames' loader drops every entry the report names.
- Read a report's failures from the error's `errors`, each an `ErrorItem`, and
    annotate a function that takes one with that type. A refused key and the value
    under it stand at one path: `item.get("part") == "key"` tells the key. The
    message writes `, key` after its path, but for an undeclared key, which the
    code `extra_forbidden` tells. A message shows the beginning of the
    refused value, so a reader that logs or returns a report of a document holding
    a secret writes that field's failure without its value, as `without_password`
    does.
- A mapping clause's key is a type, a `Literal`, or a `str` narrowed by a
    pattern or a length. Key a mapping of run ids by the pattern itself,
    `{run_id: V}`, and a relation reads its keys. Keys that take one value schema
    are one pattern, as `book` is, not a union of patterns, since a union tries
    its patterns one by one for each key. A key narrowed any other way, such as
    an address a predicate checks, is refused where it is written: write
    `{str: V}` and check the key shape beside the mapping with the `keys_in`
    recipe, where only the key constraint is opaque to a relation.
- Write a record that admits undeclared keys with `open_record(fields)`, which
    puts the clause `anything: anything` beside them. A record says its own
    openness, so a nested record that admits them is an `open_record` too, and so
    are the condition and the consequent of a rule that reads a few fields:
    `implies(has("bad"), open_record({"stats": zero_results_schema}))`.
    Beside a mapping's clauses, that clause frees every key they leave. Where a
    tolerant reader must keep the keys, open the values instead:
    `{book: open_record(fields)}`.
- `Regex` matches the whole string on the Rust engine, whose dialect is close
    to `re`'s but not equal to it. `\d`, `\w` and `\s` are Unicode-aware, so
    write `[0-9]` where the value is parsed as a number afterwards, and check a
    ported pattern against the [refinements
    page](https://ppigazzini.github.io/valgebra/guides/refinements/) rather
    than against "it compiled".
- Write a string of one character class as that class with a count,
    `[A-Z]{2}`, not `[A-Z][A-Z]`. valgebra reads one class repeated by a table
    of its bytes, and any other pattern on its engine.
- A `False` from `is_subtype_of`, `is_equivalent` or `is_empty` is "no, or not
    proven", never a proof of the negative. Ask `relation_to` when a test needs
    the refutation: `"not_subset"` is a statement about a value, `"undecided"`
    is the conservative answer, and only membership is exact in both directions.
    `relation_to(nothing)` is the same three answers about emptiness, so
    `"not_subset"` there is a *proof that a schema admits a value*.
- Validate a JSON boundary with `load`, which parses and checks in one pass on
    the Rust path and returns the document. Nothing else may parse the same
    bytes in Python: a `json.loads` beside a schema reads the document twice.
- Answer an anonymous caller's refused body without a report. Cap the body and
    `load` it with `limit=1`: a report that reads every failure costs time
    linear in the value. The error's `code` is `json_invalid` for a body that is
    not JSON.
- A shape check written as a chain of `isinstance` probes is a second validation
    layer for the same contract. State it as a schema and check it once. An open
    record (`open_record`) is "at least these fields", which is what a reader
    tolerant of what it does not touch means — and it is what keeps a third-party
    payload gaining a key from failing.
- Where a reader is deliberately tolerant, give each read its own schema rather
    than one schema for the whole payload; a partly corrupt document then still
    yields the fields that are intact. State the relation between those schemas
    as a meet when one is the other plus a field, so it stays a proof rather
    than two shapes kept in step by hand.
- `value in schema` is the operator form of `schema.is_valid(value)`. Prefer it
    where the surrounding code reads as set membership, and the method where the
    validator's name does not read as a set.
- Keep valgebra as the only server-side data validation layer. Do not introduce
    Pydantic models or a second schema system for the same contracts.
- Use different schemas when raw input and persisted data intentionally allow
    different values.
- Canonicalize benign user input in Python before validating the persisted
    document shape.
- Keep field-specific contracts in the relevant reference page instead of
    freezing them into this guide.
- Name schemas by boundary or purpose, not by convenience.
- Update `RUN_VERSION` when the stored run schema contract changes.
- Add focused tests for both the schema rule and the changed behavior.
- Run the relevant lint checks and test suite after schema changes.

Boundary split pattern:

- a route may accept a broader raw-input value than the stored document allows
- canonicalization narrows the value before the persisted document is validated
    and written
- the persisted schema describes the final stored form, not every accepted
    input variant

## nginx development config

For local multi-instance testing with nginx, use the development-only HTTP
config below. This mirrors the production routing topology without TLS and
works on local VMs where the IP may change between boots. Leave
`FISHTEST_URL` and `FISHTEST_NN_URL` empty in the systemd units to allow
dynamic host/IP usage.

File: `/etc/nginx/sites-available/fishtest.conf`

```nginx
upstream backend_8000 {
    server 127.0.0.1:8000;
    keepalive 256;
    keepalive_requests 10000;
    keepalive_timeout 60s;
}

upstream backend_8001 {
    server 127.0.0.1:8001;
    keepalive 256;
    keepalive_requests 10000;
    keepalive_timeout 60s;
}

upstream backend_8002 {
    server 127.0.0.1:8002;
    keepalive 256;
    keepalive_requests 10000;
    keepalive_timeout 60s;
}

upstream backend_8003 {
    server 127.0.0.1:8003;
    keepalive 256;
    keepalive_requests 10000;
    keepalive_timeout 60s;
}

map $uri $backends {
    /tests                                 backend_8001;
    ~^/api/(actions|active_runs|calc_elo)  backend_8002;
    ~^/api/(nn|pgn|run_pgns)/              backend_8002;
    ~^/api/upload_pgn                      backend_8003;
    ~^/tests/(finished|machines|user)      backend_8002;
    ~^/(actions(?:/|$)|contributors(?:/|$))  backend_8002;
    ~^/(api|tests)/                        backend_8000;
    default                                backend_8001;
}

server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    server_tokens off;

    location = /nginx_status {
        stub_status  on;
        allow        127.0.0.1;
        allow        ::1;
        deny         all;
    }

    location = /        { return 308 /tests; }
    location = /tests/  { return 308 /tests; }

    location = /robots.txt {
        alias       /var/www/fishtest/static/robots.txt;
        access_log  off;
    }

    location = /favicon.ico {
        alias       /var/www/fishtest/static/favicon.ico;
        access_log  off;
        expires     1y;
        add_header  Cache-Control "public, max-age=31536000, immutable";
    }

    location ^~ /static/ {
        alias       /var/www/fishtest/static/;
        try_files   $uri =404;
        access_log  off;
        etag        on;
        expires     1y;
        add_header  Cache-Control "public, max-age=31536000, immutable";
    }

    location /nn/ {
        root         /var/www/fishtest;
        gzip_static  always;
        gunzip       on;
    }

    location / {
        # Canonical upstream identity
        proxy_set_header Host               $http_host;
        proxy_set_header X-Real-IP          $remote_addr;

        # Forwarded chain
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Port   $server_port;
        proxy_set_header Connection         "";

        # Custom metadata
        proxy_set_header X-Country-Code     $region;

        # Timeouts
        proxy_connect_timeout    2s;
        proxy_send_timeout       30s;
        proxy_read_timeout       60s;

        # Buffering
        proxy_request_buffering  on;
        proxy_buffering          on;
        proxy_next_upstream      off;

        client_max_body_size     200m;
        client_body_buffer_size  512k;

        proxy_redirect           off;
        proxy_http_version       1.1;

        # Decompression
        gunzip                   on;

        proxy_pass http://$backends;
    }
}
```

The `$region` variable comes from the `geo $region` block in
`/etc/nginx/conf.d/cidr.conf`, generated by
`server/utils/nginx_cidr_builder.py`; see
[Deployment](deployment.md#nginx-configuration).

## Documentation site

The pages under `docs/` are published as a site built by
[zensical](https://zensical.org/docs/) from `mkdocs.yml`. The `docs`
dependency group of the root project holds the tool. From the repository root:

```bash
uv sync --group docs
uv run zensical serve -a localhost:8008   # live preview; 8000 is the dev server
uv run zensical build --strict            # what CI runs
```

`--strict` fails the build on a link to a page or an anchor that does not
exist and on a page that no `nav` entry in `mkdocs.yml` lists. A new page goes
into `nav`, and into the `llmstxt` sections that generate `/llms.txt` and
`/llms-full.txt`. A link to a file outside `docs/` uses its full GitHub URL,
since the site serves only the pages.

A push to `master` publishes the site to the GitHub Pages of the upstream
repository. A fork previews the site on its own GitHub Pages: allow the branch
in the `github-pages` environment and name it in the `DOCS_PAGES_BRANCH`
repository variable. A push to that branch publishes the site there.

The publishing repository sets Settings -> Pages -> Build and deployment ->
Source to "GitHub Actions". The "Deploy from a branch" source runs a Jekyll
build of the whole repository on every push, which publishes to the same site
and stops on the Jinja tags the pages quote. While that source is set, a push
to the publishing branch fails the docs check.
