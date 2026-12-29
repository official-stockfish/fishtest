# Production Deployment

## Prerequisites

| Component | Minimum version | Purpose |
|-----------|-----------------|---------|
| Python | >= 3.15 | Runtime |
| MongoDB | mongod service | Data store, on `localhost`, database `fishtest_new` |
| nginx | >= 1.25.1 (`http2 on`) | Reverse proxy, TLS, static files |
| uv | -- | Python package manager |

The server creates no MongoDB index. Run `server/utils/create_indexes.py`
once on a new database, and again when it changes.

Two directories under `/var/www/fishtest` are shared with nginx:

| Path | Content |
|------|---------|
| `/var/www/fishtest/nn` | Uploaded networks, written by the server as `<name>.gz`; writable by the service user |
| `/var/www/fishtest/static` | The static files nginx serves; a copy of `server/fishtest/static`, since the server derives the asset cache-busting tokens from the package copy |

## Environment variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FISHTEST_PORT` | Yes | `-1` | Port for this instance |
| `FISHTEST_PRIMARY_PORT` | Yes | `-1` | Fixed primary port (typically 8000) |
| `FISHTEST_URL` | No | the first request's origin | Public URL (e.g., `https://tests.stockfishchess.org`) the server writes into run links in its log |
| `FISHTEST_NN_URL` | No | (unset => request host; empty => same-host) | Base URL workers use to download neural networks (see below) |
| `FISHTEST_AUTHENTICATION_SECRET` | Yes | -- | Cookie signing secret (itsdangerous), 32 characters or more, when its credential holds none (see [Secrets](#secrets)) |
| `FISHTEST_CAPTCHA_SECRET` | For signup | -- | reCAPTCHA secret key, when its credential holds none; without either every signup fails |
| `FISHTEST_CAPTCHA_SITE_KEY` | No | built-in | reCAPTCHA site key for signup |
| `FISHTEST_INSECURE_DEV` | No | -- | `1`, `true`, `yes` or `on` for development mode (insecure secret) |
| `FISHTEST_JINJA_TEMPLATES_DIR` | No | auto | Override Jinja2 templates directory |
| `FISHTEST_STATIC_DIR` | No | the package's `static/` | Override the directory mounted at `/static` |
| `GH_TOKEN` | No | -- | GitHub token sent with the server's GitHub API calls, for a higher rate limit, when its credential holds none |
| `OPENAPI_URL` | No | (empty) | Set to `/openapi.json` to enable `/docs` and `/redoc` (development-only) |
| `MCP_PATH` | No | (empty) | Set to a path such as `/mcp` to serve the read-only MCP endpoint there, for requests naming a local host or the host of `FISHTEST_URL` |
| `UVICORN_WORKERS` | No | -- | On the primary, an integer other than `1` stops the server at startup |
| `WEB_CONCURRENCY` | No | -- | Read in place of `UVICORN_WORKERS` when that is unset |

The startup check reads these variables, not Uvicorn's `--workers` argument,
so the systemd unit passes `--workers $UVICORN_WORKERS`.

**Session invalidation**: deploying a new cookie signing secret invalidates
all existing sessions. Users must re-authenticate once.

### Primary instance detection

If `FISHTEST_PORT == FISHTEST_PRIMARY_PORT`, the instance is primary. If
either value is unset, not an integer, or negative, the instance is primary
too.

## Secrets

The server reads each secret from its systemd credential, else from its
environment variable. An absent or empty credential falls back to the
variable, which tests and local runs set.

| Secret | Credential | Variable | Required |
|--------|------------|----------|----------|
| Cookie signing secret | `fishtest.authentication-secret` | `FISHTEST_AUTHENTICATION_SECRET` | Yes |
| reCAPTCHA secret key | `fishtest.captcha-secret` | `FISHTEST_CAPTCHA_SECRET` | For signup |
| GitHub token | `fishtest.gh-token` | `GH_TOKEN` | No |

An instance does not start without the cookie signing secret. systemd stops it
with status `243/CREDENTIALS` when the credential is missing or does not
decrypt. The server stops at startup when it cannot read a credential as text,
and, outside development mode (`FISHTEST_INSECURE_DEV`), when the cookie
signing secret it reads, the credential's when it holds one, is shorter than
32 characters. 32 characters is the output size of
HMAC-SHA256, which signs the password stamp, and a shorter HMAC key weakens
it ([RFC 2104, section 3](https://www.rfc-editor.org/rfc/rfc2104#section-3));
32 hexadecimal characters carry the 128 bits
[OWASP ASVS 5.0](https://github.com/OWASP/ASVS/blob/v5.0.0/5.0/en/0x20-V11-Cryptography.md)
V11.5.1 asks of a secret. `openssl rand -hex 32` gives 64.

In production, keep each secret encrypted in `/etc/credstore.encrypted`, a
directory only root reads, and out of the unit and its environment:
`systemctl show` and the unit file show every `Environment=` line to any local
user, a process passes its environment to its children, and the cookie signing
secret forges any session, an approver's included. systemd decrypts the
credentials when an instance starts and gives it a read-only copy that only
the service user and root read. The unit needs systemd 254 or later, for
`ImportCredential=`.

`systemd-creds encrypt` encrypts a secret with the host key,
`/var/lib/systemd/credential.secret`, which it creates on first use, and also
with the TPM2 chip when the host has one. A credential holds its name, and
decryption under another name fails. Encrypt a new cookie signing secret:

```bash
openssl rand -hex 32 | sudo systemd-creds encrypt --name=fishtest.authentication-secret - /etc/credstore.encrypted/fishtest.authentication-secret
```

A credential decrypts only on the host that encrypted it: the host key, and
the TPM2 chip when one was used, stay on that host. A copy of
`/etc/credstore.encrypted` restores no secret on a new or reinstalled host, so
keep each secret off the host and encrypt it again there.

Encrypt a secret you have, out of the shell history and the process list:

```bash
read -rsp 'reCAPTCHA secret: ' value && printf '%s' "$value" | sudo systemd-creds encrypt --name=fishtest.captcha-secret - /etc/credstore.encrypted/fishtest.captcha-secret; unset value
```

The GitHub token goes in `fishtest.gh-token` the same way. The server's
HTTP client, requests, also reads the service user's `~/.netrc`, and an
`api.github.com` entry there replaces the token in every GitHub API call with
its login and password: keep the token in the credential only.

An instance reads its credentials when it starts, so restart the instances
after a change, then list the credentials an instance holds:

```bash
sudo systemctl restart fishtest@{8000..8003}
sudo ls /run/credentials/fishtest@8000.service
```

### Move the secrets out of secrets.env

A unit with `EnvironmentFile=/etc/fishtest/secrets.env` passes the secrets as
variables. Encrypt each secret the file holds under its credential name. The
same cookie signing secret keeps every session valid:

```bash
sudo bash -c '. /etc/fishtest/secrets.env && printf %s "$FISHTEST_AUTHENTICATION_SECRET" | systemd-creds encrypt --name=fishtest.authentication-secret - /etc/credstore.encrypted/fishtest.authentication-secret'
sudo bash -c '. /etc/fishtest/secrets.env && printf %s "$FISHTEST_CAPTCHA_SECRET" | systemd-creds encrypt --name=fishtest.captcha-secret - /etc/credstore.encrypted/fishtest.captcha-secret'
```

Install the [unit template](#systemd-unit-template), which has no
`EnvironmentFile=`, then reload systemd, restart the instances and delete the
file:

```bash
sudo systemctl daemon-reload
sudo systemctl restart fishtest@{8000..8003}
sudo rm /etc/fishtest/secrets.env && sudo rmdir /etc/fishtest
```

## Primary / secondary instance model

| Instance | Port | Responsibilities |
|----------|------|------------------|
| Primary | 8000 | Scheduler, GitHub master SHA refresh, aggregated data, cache flush; the worker API except PGN uploads; the run actions (`/tests/run`, `modify`, `stop`, `approve`, `purge`, `delete`); every other `/api/` and `/tests/` path |
| Secondary | 8001 | The `/tests` homepage, net uploads (`/upload`, `/api/upload_net/`), and every path no other backend takes |
| Secondary | 8002 | `/api/actions`, `/api/active_runs`, `/api/calc_elo`; the `/api/nn/`, `/api/pgn/` and `/api/run_pgns/` downloads; `/tests/finished`, `/tests/machines`, `/tests/user`; `/contributors`; the MCP endpoint |
| Secondary | 8003 | PGN uploads (`/api/upload_pgn`) -- 3 Uvicorn workers (production override) |

A secondary answers the worker API except `/api/upload_pgn`, and the run
actions, with HTTP 503.

Four systemd units (ports 8000-8003), seven OS processes: one each on 8000,
8001 and 8002, and on 8003 the Uvicorn supervisor and its three workers. The primary
(8000) must be a single process (`UVICORN_WORKERS=1`) because it holds
in-process mutable state (run cache, scheduler, task locks). As a
single-core async process, the primary saturates at roughly 15,000
concurrent workers -- this is the practical scaling ceiling. Port 8003
runs 3 Uvicorn workers via a systemd drop-in override (see below); the
workers share one listening socket, and the kernel hands each connection to
the worker that accepts it.
The extra workers absorb the long-tail latency of large PGN writes
(p95 approx 30 s at peak load).

High-level routing topology:

```mermaid
flowchart LR
    clients[Browsers and workers] --> nginx[nginx reverse proxy]
    nginx -->|/static and /nn| static[Direct file serving]
    subgraph cluster[Uvicorn cluster]
        primary[8000 primary]
        tests[8001 tests homepage]
        readonly[8002 read-only UI and API]
        pgn["8003 upload_pgn (3 workers)"]
    end
    nginx -->|Worker API| primary
    nginx -->|/tests| tests
    nginx -->|Read-only UI and API, /mcp| readonly
    nginx -->|/api/upload_pgn| pgn
```

## Starting the server

Managed via a systemd service template (one unit per port):

```bash
sudo systemctl enable fishtest@{8000..8003}
sudo systemctl start fishtest@{8000..8003}
sudo journalctl -u fishtest@8000 # useful flags: -f, --since, --until, --no-pager
```

## systemd unit template

File: `/etc/systemd/system/fishtest@.service`

Copy the following file as-is. Replace `USER_NAME` with the actual user,
`SERVER_NAME` with the actual domain, and `OPTIONAL_NN_URL` with one of
the values below. The unit loads the secrets as credentials (see
[Secrets](#secrets)): an instance does not start without the cookie signing
secret, and gets each other secret that exists.

`OPTIONAL_NN_URL` -- base URL workers use to download neural networks:

| Value | Meaning |
|-------|---------|
| (unset) | Server falls back to the request origin (`{scheme}://{host}`) for redirects |
| (empty) | Server uses same-host relative redirects (`/nn/<id>`) |
| `https://SERVER_NAME` | Workers download directly from this origin |
| `https://CDN_HOSTNAME` | Workers download via a CDN in front of this origin |
| `https://data.stockfishchess.org` | Workers download via the official fishtest CDN |

Note: `systemd` `Environment="FISHTEST_NN_URL=..."` always sets the variable.
If you want the (unset) behavior, omit that `Environment=` line.

When a `CDN_HOSTNAME` is used, it must also appear in the nginx
`server_name` directive (see site configuration below). `CDN_HOSTNAME`
resolves to Cloudflare edge servers, not to the origin; Cloudflare
proxies requests back to `SERVER_NAME` and caches the immutable net
files at the edge.

```ini
[Unit]
Description=Fishtest Server port %i
After=network.target mongod.service

[Service]
Type=simple

Environment="UVICORN_WORKERS=1"
Environment="FISHTEST_URL=https://SERVER_NAME"
Environment="FISHTEST_NN_URL=OPTIONAL_NN_URL"
# The cookie signing secret: the instance does not start without it.
LoadCredentialEncrypted=fishtest.authentication-secret:/etc/credstore.encrypted/fishtest.authentication-secret
# The reCAPTCHA secret and the GitHub token, each one that exists.
ImportCredential=fishtest.*
# Development-only insecure fallback requires explicit opt-in: Environment="FISHTEST_INSECURE_DEV=1"

# Port of *this* instance
Environment="FISHTEST_PORT=%i"
# Fixed primary port for the cluster
Environment="FISHTEST_PRIMARY_PORT=8000"

WorkingDirectory=/home/USER_NAME/fishtest/server
User=USER_NAME

# The soft open-file limit: at 20k workers the primary needs ~15k fds, and
# 32768 is 2x headroom. The hard limit is systemd's default, 524288.
LimitNOFILE=32768:524288

ExecStart=/home/USER_NAME/fishtest/server/.venv/bin/python -m uvicorn fishtest.app:app --host 127.0.0.1 --port %i --proxy-headers --forwarded-allow-ips=127.0.0.1 --backlog 16384 --log-level warning --workers $UVICORN_WORKERS --timeout-keep-alive 75
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

### PGN upload worker override

In production, port 8003 handles PGN uploads which have long-tail latency.
Running 3 Uvicorn workers on this port prevents slow uploads from blocking
fast ones. Create a per-instance drop-in override:

```bash
sudo mkdir -p /etc/systemd/system/fishtest@8003.service.d
```

Create the file
`/etc/systemd/system/fishtest@8003.service.d/override.conf`:

```ini
[Service]
Environment="UVICORN_WORKERS=3"
```

Then reload and restart:

```bash
sudo systemctl daemon-reload
sudo systemctl restart fishtest@{8000..8003}
```

### MCP endpoint override

The MCP endpoint is served by 8002, with the read-only API. Create
`/etc/systemd/system/fishtest@8002.service.d/mcp.conf`:

```ini
[Service]
Environment="MCP_PATH=/mcp"
```

The endpoint answers requests for the host of `FISHTEST_URL`, which the unit
sets, and nginx routes `/mcp` to 8002 (see below). Before enabling it, run the
stored document audit with `--mcp`. Removing the override and restarting 8002
takes the endpoint down; every other route is unchanged.

Once 8002 serves it, check it through nginx from the deployed checkout, with
an API token from the `/user` page in `FISHTEST_TOKEN`:

```bash
cd server
FISHTEST_TOKEN=... uv run python utils/mcp_smoke.py https://SERVER_NAME/mcp
```

The smoke test only reads. It connects once in each protocol era, checks that
the instance serves the checkout's tool listing, calls each tool with the
instance's own runs, and checks that a refused call is a tool error and an
unknown tool a JSON-RPC error. It prints one line per check and exits `1` when
one fails. Its calls keep to the two requests a second the `mcp` zone below
admits, so a run takes some 20 seconds.

### Uvicorn flags

**`--backlog 16384`** -- Sets the kernel TCP listen queue size. This absorbs
connection bursts from large worker fleets without dropping connections.
The value must exceed the peak burst arrival rate during restarts (when
all backed-off workers reconnect simultaneously).

**`--timeout-keep-alive 75`** -- Keeps idle connections open longer than the
nginx upstream `keepalive_timeout` (60 s). With a shorter value, such as the
Uvicorn default of 5 s, Uvicorn can close a connection while nginx sends a
request on it. nginx then logs `upstream prematurely closed connection` or
`Connection reset by peer`, and with `proxy_next_upstream off` the client
receives a 502.

**Do NOT use `--limit-concurrency`.** This flag rejects connections beyond
the specified limit with HTTP 503 (plain text "Service Unavailable").
Workers receiving this non-JSON response trigger a `JSONDecodeError` and
enter exponential backoff (15 s -> 900 s), effectively removing themselves
from the active pool. Under Uvicorn's ASGI async model, connection
acceptance is handled by the event loop and costs negligible resources per
idle connection. Application-level throttling
(`task_semaphore` and `request_task_lock` in `rundb.py`) governs the critical
scheduling path. Their sizes, `THREADPOOL_TOKENS` and `TASK_SEMAPHORE_SIZE`,
live in `http/settings.py`; see [Threading model](threading-model.md)
for the full analysis. There is no need for an HTTP-layer concurrency cap.

**OpenAPI docs** (`/docs`, `/redoc`, `/openapi.json`) are disabled in
production (`openapi_url` defaults to `None`). Set `OPENAPI_URL=/openapi.json`
in the environment to re-enable during development.

## Database indexes

Indexes are created by hand. `server/utils/create_indexes.py` drops and
re-creates the indexes of each collection named on its command line, on the
local `fishtest_new` database. With no argument it prints the current indexes.

```bash
cd /home/USER_NAME/fishtest/server
.venv/bin/python utils/create_indexes.py api_tokens
```

The `api_tokens` collection needs this before API tokens are used. Without the
indexes each token lookup scans the collection, one token per user and scope
is not enforced, and expired tokens stay in the collection.

## MongoDB hardening

Fishtest runs no server-side JavaScript, so disable it in `mongod.conf`. Any
caller that reaches a raw query filter can otherwise run code in the database
with `$where`, whose cost has no index to bound it.

```yaml
security:
  javascriptEnabled: false
```

## nginx configuration

The nginx setup uses three configuration files:

1. **`/etc/nginx/conf.d/default.conf`** -- catch-all server that handles
   HTTP->HTTPS redirects and rejects TLS handshakes for unrecognized
   hostnames. This prevents certificate leaks when multiple vhosts share
   one IP address.

2. **`/etc/nginx/sites-available/fishtest.conf`** -- the named fishtest
   vhost with upstream routing, static file serving, and reverse proxy.

3. **`/etc/nginx/conf.d/cidr.conf`** -- the `geo $region` block that maps a
   client address to its country code, which the vhost forwards as
   `X-Country-Code`. Generate it from the ipverse country blocks with
   `server/utils/nginx_cidr_builder.py -o /etc/nginx/conf.d/cidr.conf`.
   Without it `nginx -t` fails on the unknown `$region` variable. The server
   shows a missing code or `ZZ` as `?`.

### Default server configuration

File: `/etc/nginx/conf.d/default.conf`

This file replaces the stock nginx `default.conf`. It owns the
`default_server` designation for both ports 80 and 443, handling
infrastructure concerns (redirects and unknown-hostname rejection) so that
named vhosts stay focused on application routing.

```nginx
# A request that may carry a credential: anything but a bare GET or HEAD, so a
# token in the Authorization header or a worker's password in a body.
map "$request_method:$http_authorization" $credential_in_clear {
    "GET:"   0;
    "HEAD:"  0;
    default  1;
}

# --- HTTP catch-all: no route, every request goes to HTTPS ---
server {
    listen      80 default_server backlog=16384;
    listen [::]:80 default_server backlog=16384;
    server_name _;

    server_tokens off;

    location / {
        # A credential sent here crossed the network in clear. Refuse it: a
        # redirect would let the client keep sending it on every request.
        if ($credential_in_clear) {
            return 403;
        }
        return 301 https://$host$request_uri;
    }
}

# --- HTTPS catch-all: reject unknown SNI ---
server {
    listen      443 ssl default_server backlog=16384;
    listen [::]:443 ssl default_server backlog=16384;
    http2       on;
    server_name _;

    # Reject the TLS handshake for unrecognized hostnames.
    # No certificate is sent -- the client sees a connection reset.
    # Requires nginx >= 1.19.4.
    ssl_reject_handshake on;
}
```

Port 80 answers HTTP 403 rather than a redirect to any request but a GET or
HEAD without an `Authorization` header: such a request may carry an API token,
or a worker's password in its body. A script follows a redirect on every
request and keeps no HSTS state, so a client or a worker set up with `http://`
would send its credential in clear each time and still work; refused, it fails
at once.

Port 80 serves no route. Any other request is redirected to the same URL over
HTTPS, on the same host, as HSTS preloading requires. Only GET and HEAD reach
the redirect, so `301` keeps the method. certbot's nginx authenticator answers
the HTTP-01 challenge on port 80: it copies this server block for the domain
and adds an exact-match location for the challenge path, which takes
precedence over `location /`.

`backlog=16384` on the `default_server` listen directives sets the kernel TCP
listen queue for the shared socket. All server blocks on the same address:port
inherit this socket parameter. The value matches the Uvicorn `--backlog` and
absorbs thundering-herd reconnection bursts from large worker fleets.

### Site configuration

File: `/etc/nginx/sites-available/fishtest.conf`

Copy the following file as-is. Replace every occurrence of `SERVER_NAME` with
the actual domain name (e.g. `tests.stockfishchess.org`) and `CDN_HOSTNAME`
with the Cloudflare-proxied CDN hostname (e.g. `data.stockfishchess.org`).
Omit `CDN_HOSTNAME` from the `server_name` directive if no CDN is used.
Adjust Let's Encrypt certificate paths if needed.

```nginx
upstream backend_8000 {
    server 127.0.0.1:8000;
    keepalive           256;
    keepalive_requests  10000;
    keepalive_timeout   60s;
}

upstream backend_8001 {
    server 127.0.0.1:8001;
    keepalive           256;
    keepalive_requests  10000;
    keepalive_timeout   60s;
}

upstream backend_8002 {
    server 127.0.0.1:8002;
    keepalive           256;
    keepalive_requests  10000;
    keepalive_timeout   60s;
}

upstream backend_8003 {
    server 127.0.0.1:8003;
    keepalive           256;
    keepalive_requests  10000;
    keepalive_timeout   60s;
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

# The API token routes: a rate limit per client address (see their locations
# below).
limit_req_zone $binary_remote_addr zone=api_token:10m rate=1r/s;

# The MCP endpoint: a rate limit per client address and a log naming each
# call's method, tool and protocol version (see its location below). The log
# writes the path without its query string: a token placed there, which the
# endpoint ignores, is not written.
limit_req_zone $binary_remote_addr zone=mcp:10m rate=2r/s;

log_format mcp '$remote_addr [$time_local] "$request_method $uri $server_protocol" '
               '$status $body_bytes_sent "$http_mcp_method" "$http_mcp_name" '
               '"$http_mcp_protocol_version" "$http_user_agent" $upstream_response_time';

server {
    listen      443 ssl;
    listen [::]:443 ssl;
    http2          on;
    server_tokens  off;

    server_name SERVER_NAME CDN_HOSTNAME;

    # TLS certificates (Let's Encrypt)
    ssl_certificate      /etc/letsencrypt/live/SERVER_NAME/fullchain.pem;
    ssl_certificate_key  /etc/letsencrypt/live/SERVER_NAME/privkey.pem;
    include              /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam          /etc/letsencrypt/ssl-dhparams.pem;

    # Security headers
    add_header Strict-Transport-Security  "max-age=63072000; includeSubDomains; preload" always;
    add_header X-Content-Type-Options     "nosniff" always;
    add_header X-Frame-Options            "SAMEORIGIN" always;
    add_header Referrer-Policy            "strict-origin-when-cross-origin" always;
    add_header Permissions-Policy         "camera=(), microphone=(), geolocation=()" always;

    # block bad actors at the server level (early access phase)
    # deny  xxx.xxx.xxx.xxx;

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

    # nginx's own counters, for this host only: open connections by state, and
    # the connections and requests since nginx started. Every site of the host
    # is counted.
    location = /__nginx_status {
        allow       127.0.0.1;
        allow       ::1;
        deny        all;
        access_log  off;
        stub_status;
    }

    location /nn/ {
        root         /var/www/fishtest;
        gzip_static  always;
        gunzip       on;
    }

    # The API token routes. Locations of their own, so a gate, limit or body
    # size on `location /` never applies to them; each repeats the proxy
    # headers, since nginx inherits no `proxy_set_header` into a location that
    # sets one. A net upload passes its body on as it arrives: the app checks
    # the token before it reads the body, so nginx stores nothing for a request
    # the app refuses. The app compresses and checks a net before it answers.
    location ^~ /api/upload_net/ {
        limit_req                zone=api_token burst=10 nodelay;
        limit_req_status         429;
        client_max_body_size     200m;
        proxy_request_buffering  off;

        proxy_set_header Host               $http_host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Port   $server_port;
        proxy_set_header Connection         "";
        proxy_http_version       1.1;
        proxy_connect_timeout    2s;
        proxy_send_timeout       30s;
        proxy_read_timeout       120s;
        proxy_redirect           off;

        proxy_pass               http://backend_8001;
    }

    # The two other routes that take a long body: the net upload page, whose
    # form holds a net, and a worker's PGN upload. Every other route takes at
    # most what `location /` allows, so nginx stores no long body for it.
    location = /upload {
        client_max_body_size     201m;

        proxy_set_header Host               $http_host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Port   $server_port;
        proxy_set_header Connection         "";
        proxy_http_version       1.1;
        proxy_connect_timeout    2s;
        proxy_send_timeout       30s;
        proxy_read_timeout       120s;
        proxy_redirect           off;

        proxy_pass               http://backend_8001;
    }

    location = /api/upload_pgn {
        client_max_body_size     16m;

        proxy_set_header Host               $http_host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Port   $server_port;
        proxy_set_header Connection         "";
        proxy_set_header X-Country-Code     $region;
        proxy_http_version       1.1;
        proxy_connect_timeout    2s;
        proxy_send_timeout       30s;
        proxy_read_timeout       60s;
        proxy_redirect           off;

        proxy_pass               http://backend_8003;
    }

    # A holder ends a token; the body is one JSON field.
    location = /api/revoke_token {
        limit_req                zone=api_token burst=10 nodelay;
        limit_req_status         429;
        client_max_body_size     4k;

        proxy_set_header Host               $http_host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Port   $server_port;
        proxy_set_header Connection         "";
        proxy_http_version       1.1;
        proxy_connect_timeout    2s;
        proxy_send_timeout       30s;
        proxy_read_timeout       60s;
        proxy_redirect           off;

        proxy_pass               http://backend_8000;
    }

    # The MCP endpoint and its server card, on 8002. A location of their own,
    # so a gate, limit or log on `location /` never applies to them, and
    # nothing here changes what `location /` inherits: nginx inherits a
    # `limit_req` or an `access_log` only on a level that sets none.
    location ~ ^/mcp(/server-card)?$ {
        limit_req                zone=mcp burst=20 nodelay;
        limit_req_status         429;
        access_log               /var/log/nginx/access.log main;
        access_log               /var/log/nginx/mcp.log mcp;
        client_max_body_size     64k;

        proxy_set_header Host               $http_host;
        proxy_set_header X-Real-IP          $remote_addr;
        proxy_set_header X-Forwarded-For    $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto  $scheme;
        proxy_set_header X-Forwarded-Host   $host;
        proxy_set_header X-Forwarded-Port   $server_port;
        proxy_set_header Connection         "";
        proxy_http_version       1.1;
        proxy_connect_timeout    2s;
        proxy_send_timeout       30s;
        proxy_read_timeout       60s;
        proxy_redirect           off;

        proxy_pass               http://backend_8002;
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

        client_max_body_size     1m;
        client_body_buffer_size  512k;

        proxy_redirect           off;
        proxy_http_version       1.1;

        # Decompression
        gunzip                   on;

        proxy_pass http://$backends;
    }
}
```

The named vhost does **not** use `default_server` -- that designation belongs
exclusively to the catch-all in `default.conf`. This separation ensures
correct SNI-based certificate selection when multiple vhosts share one IP
on both IPv4 and IPv6.

`/__nginx_status` answers only a request from the host itself. The vhost
answers only its own name, so reach it on the loopback address:

```bash
curl -s --resolve SERVER_NAME:443:127.0.0.1 https://SERVER_NAME/__nginx_status
```

`handled` below `accepts` means a resource limit, such as
`worker_connections`, turned connections away.

### Neural network CDN (`CDN_HOSTNAME`)

`CDN_HOSTNAME` appears in the `server_name` directive so that nginx
routes CDN traffic to this vhost instead of rejecting it via the
`ssl_reject_handshake` catch-all. The `location /nn/` block already
serves the net files -- no additional location is needed.

**Certificate mismatch (known trade-off).** The Let's Encrypt
certificate covers `SERVER_NAME` only. Cloudflare receives a cert
whose hostname does not match `CDN_HOSTNAME`. This is accepted
under Cloudflare SSL mode "Full", which verifies only that a valid
TLS connection is established. Mode "Full (Strict)" checks the
hostname and would reject it. Expanding the certificate to cover
both hostnames requires Cloudflare dashboard access (DNS-01 or
Origin CA), which is outside the scope of this server configuration.

### Maintenance mode configuration

File: `/etc/nginx/sites-available/fishtest-maintenance.conf`

During planned maintenance (major upgrades, database migrations), swap the
active site symlink so that all requests receive a friendly 503 maintenance
page while static assets (logos, icons) remain available. The procedure:

```bash
sudo ln -sfn /etc/nginx/sites-available/fishtest-maintenance.conf /etc/nginx/sites-enabled/fishtest.conf
sudo nginx -t && sudo systemctl reload nginx
```

To restore normal operation:

```bash
sudo ln -sfn /etc/nginx/sites-available/fishtest.conf /etc/nginx/sites-enabled/fishtest.conf
sudo nginx -t && sudo systemctl reload nginx
```

Copy the following file as-is. Replace every occurrence of `SERVER_NAME` with
the actual domain name. Security headers and TLS settings match the production
vhost exactly.

```nginx
server {
    listen      443 ssl;
    listen [::]:443 ssl;
    http2          on;
    server_tokens  off;

    server_name SERVER_NAME;

    # TLS certificates (Let's Encrypt)
    ssl_certificate      /etc/letsencrypt/live/SERVER_NAME/fullchain.pem;
    ssl_certificate_key  /etc/letsencrypt/live/SERVER_NAME/privkey.pem;
    include              /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam          /etc/letsencrypt/ssl-dhparams.pem;

    # Security headers
    add_header Strict-Transport-Security  "max-age=63072000; includeSubDomains; preload" always;
    add_header X-Content-Type-Options     "nosniff" always;
    add_header X-Frame-Options            "SAMEORIGIN" always;
    add_header Referrer-Policy            "strict-origin-when-cross-origin" always;
    add_header Permissions-Policy         "camera=(), microphone=(), geolocation=()" always;

    # Static assets remain available during maintenance
    location ^~ /img/ {
        root        /var/www/fishtest/static;
        try_files   $uri =404;
        access_log  off;
        expires     1y;
        add_header  Cache-Control "public, max-age=31536000, immutable";
    }

    location ^~ /static/ {
        alias       /var/www/fishtest/static/;
        try_files   $uri =404;
        access_log  off;
        expires     1y;
        add_header  Cache-Control "public, max-age=31536000, immutable";
    }

    location = /favicon.ico {
        alias       /var/www/fishtest/static/favicon.ico;
        access_log  off;
        expires     1y;
        add_header  Cache-Control "public, max-age=31536000, immutable";
    }

    location = /robots.txt {
        alias       /var/www/fishtest/static/robots.txt;
        access_log  off;
    }

    # Everything else -> maintenance page (HTTP 503)
    error_page 503 @maintenance;

    location / {
        return 503;
    }

    location @maintenance {
        root            /var/www/fishtest/static/html;
        rewrite ^(.*)$  /maintenance.html break;
    }
}
```

No port 80 block is needed -- `default.conf` already redirects all HTTP
traffic to HTTPS regardless of hostname.

### nginx worker tuning

The following directives belong in `/etc/nginx/nginx.conf` (not in the
site config). They raise the per-worker fd limit and connection capacity
for high worker counts:

```nginx
user  www-data;
worker_processes  2;

error_log  /var/log/nginx/error.log notice;
pid        /run/nginx.pid;
include    /etc/nginx/modules-enabled/*.conf;

# 2 x worker_connections: a descriptor for each connection, client or
# upstream, and one for each file a client connection sends (/static/, /nn/)
worker_rlimit_nofile  65536;

events {
    # total capacity = worker_connections * worker_processes = 65536
    # at 20k workers each process handles ~20k connections (client + upstream)
    worker_connections  32768;

    # efficiently handle multiple new connections at once
    multi_accept        on;
    use                 epoll;
}

http {
    include            /etc/nginx/mime.types;
    default_type       application/octet-stream;

    log_format  main   '$remote_addr - $remote_user [$time_local] "$request" '
                       '$status $body_bytes_sent "$http_referer" '
                       '"$http_user_agent" "$http_x_forwarded_for" $upstream_response_time';

    access_log         /var/log/nginx/access.log  main;

    sendfile           on;
    tcp_nopush         on; # combined headers into one packet
    tcp_nodelay        on; # good for small API bursts

    keepalive_timeout  65;

    gzip               on;
    gzip_vary          on;
    gzip_min_length    256;
    gzip_comp_level    5;
    gzip_types         text/plain text/css application/json application/javascript text/xml;
    gzip_proxied       any;  # compress responses from upstream python backends

    include            /etc/nginx/conf.d/*.conf;
    include            /etc/nginx/sites-enabled/*.conf;
}
```

At 20,000 workers each nginx worker process handles approximately 10,000
client connections plus 10,000 upstream proxy connections (~20,000 total).
`worker_connections 32768` provides 1.6x headroom per worker.

`worker_rlimit_nofile 65536` is twice `worker_connections`: each connection
of a worker, client or upstream, takes a descriptor, and so does each file a
static response sends. nginx raises the limit of its workers itself, up to
systemd's default hard limit, 524288.

`keepalive 256` sets the maximum number of idle keepalive connections
retained per upstream block. At 9,400 workers the sustained request rate
is ~150 req/s with most requests completing in <100 ms. The value 256
is generous for localhost backends but harmless -- idle TCP connections
consume negligible memory.

`keepalive_timeout` must stay below the Uvicorn `--timeout-keep-alive`; see
[Uvicorn flags](#uvicorn-flags).

### nginx proxy timeout rationale

Proxy timeouts are set aggressively low to fail fast on unresponsive
backends rather than accumulating stale connections:

| Directive | Value | Rationale |
|-----------|-------|----------|
| `proxy_connect_timeout` | 2 s | Backend connect should succeed in < 1 ms (localhost) |
| `proxy_send_timeout` | 30 s | Request bodies (PGN uploads) rarely exceed 10 s |
| `proxy_read_timeout` | 60 s | Accommodates slow DB queries and streaming PGN downloads |

## Kernel tuning (sysctl)

For the 20,000-worker target, verify the following `sysctl` values.
Add to `/etc/sysctl.d/99-fishtest.conf` if needed, and replace `SSH_PORT`
with the port sshd listens on:

```ini
# fishtest production tuning (target: 20,000 workers). Each value raises a
# kernel default.

# must be >= uvicorn --backlog (16384); 32768 absorbs thundering-herd reconnections
net.core.somaxconn = 32768
net.core.netdev_max_backlog = 32768
net.ipv4.tcp_max_syn_backlog = 32768

# each proxied request consumes an ephemeral port; default range (~28k) is too narrow
net.ipv4.ip_local_port_range = 1024 65535

# the instances, MongoDB and SSH listen inside the range above: reserving
# their ports keeps them free for their servers, which bind them again on restart
net.ipv4.ip_local_reserved_ports = 8000-8003,SSH_PORT,27017
```

Apply with `sudo sysctl --system`. A key removed from the file keeps its
live value until the next boot.

systemd and the kernel size three more limits. systemd raises `fs.file-max`
to its maximum at boot. The kernel sizes `net.ipv4.tcp_max_tw_buckets` from
the memory. `net.ipv4.tcp_tw_reuse = 2` reuses the TIME-WAIT sockets of
loopback connections, the ones from nginx to the instances.

`net.core.somaxconn` must be >= the Uvicorn `--backlog` value (16384).
Otherwise the kernel silently truncates the listen queue. The value 32768
provides 2x headroom and absorbs a full thundering-herd reconnection burst.

## User limits

systemd `LimitNOFILE` applies to the services systemd starts. PAM limits
set the soft open-file limit of the USER_NAME user's SSH and cron sessions,
under systemd's default hard limit, 524288:

```bash
sudo mkdir -p /etc/security/limits.d
```

File: `/etc/security/limits.d/99-fishtest.conf`

```ini
# The soft open-file limit of the USER_NAME user's SSH and cron sessions: 8192
# covers maintenance. A command that needs more raises its soft limit
# (ulimit -n) up to the hard limit, systemd's default 524288.
USER_NAME         soft    nofile          8192
```

## Capacity audit script

Run on the production host to verify that kernel, nginx, and process
limits are correctly sized for the 20,000-worker target. Replace `SSH_PORT`
with the port sshd listens on:

```bash
#!/usr/bin/env bash
# fishtest capacity audit -- verify system tuning for the 20,000-worker target.
# Run on the production host after applying sysctl, nginx, and systemd settings.

set -euo pipefail

readonly target=20000
readonly expected_nofile=32768
readonly expected_backlog=16384
readonly ssh_port=SSH_PORT
readonly red=$'\033[0;31m'
readonly ylw=$'\033[0;33m'
readonly grn=$'\033[0;32m'
readonly rst=$'\033[0m'

pass() { echo "${grn}pass${rst} ($1)"; }
warn() { echo "${ylw}WARN${rst} ($1)"; }
fail() { echo "${red}FAIL${rst} ($1)"; }

echo "fishtest capacity audit (target: ${target} workers)"
echo "----------------------------------------------------"

# kernel: somaxconn must be >= uvicorn --backlog
printf "  %-25s " "somaxconn:"
somax=$(cat /proc/sys/net/core/somaxconn)
[[ "${somax}" -ge "${expected_backlog}" ]] \
    && pass "${somax} >= ${expected_backlog}" \
    || fail "${somax} < ${expected_backlog}"

# kernel: fs.file-max holds the open-file limits of nginx, mongod and the instances
printf "  %-25s " "fs.file-max:"
need=0
for unit in nginx mongod fishtest@8000 fishtest@8001 fishtest@8002 fishtest@8003; do
    cgroup=$(systemctl show -p ControlGroup --value "${unit}")
    for pid in $(cat "/sys/fs/cgroup${cgroup}/cgroup.procs" 2>/dev/null); do
        lim=$(awk '/Max open files/ {print $4}' "/proc/${pid}/limits" 2>/dev/null || true)
        [[ "${lim}" =~ ^[0-9]+$ ]] && need=$((need + lim))
    done
done
file_max=$(cat /proc/sys/fs/file-max)
[[ "${file_max}" -ge "${need}" ]] \
    && pass "${file_max} >= ${need}" \
    || fail "${file_max} < ${need}"

# kernel: loopback connections reuse their TIME-WAIT sockets
printf "  %-25s " "tcp_tw_reuse:"
tw_reuse=$(cat /proc/sys/net/ipv4/tcp_tw_reuse)
[[ "${tw_reuse}" -eq 2 ]] \
    && pass "2, loopback" \
    || warn "${tw_reuse}, wanted 2"

# kernel: TIME-WAIT sockets stay below half the kernel's limit
printf "  %-25s " "TIME-WAIT sockets:"
tw=$(ss -Htan state time-wait | wc -l)
tw_max=$(cat /proc/sys/net/ipv4/tcp_max_tw_buckets)
[[ $((tw * 2)) -lt "${tw_max}" ]] \
    && pass "${tw} of ${tw_max}" \
    || warn "${tw} of ${tw_max}"

# kernel: ephemeral port range (need ~40k for proxied connections + headroom)
printf "  %-25s " "ephemeral ports:"
read -r port_low port_high < /proc/sys/net/ipv4/ip_local_port_range
range=$((port_high - port_low))
[[ "${range}" -ge 40000 ]] \
    && pass "${range} (${port_low}-${port_high})" \
    || fail "${range} too narrow"

# kernel: the ports the servers bind are kept out of the ephemeral range
printf "  %-25s " "reserved ports:"
reserved=$(cat /proc/sys/net/ipv4/ip_local_reserved_ports)
[[ ",${reserved}," == *,8000-8003,* && ",${reserved}," == *,${ssh_port},* \
    && ",${reserved}," == *,27017,* ]] \
    && pass "${reserved}" \
    || fail "${reserved:-none}: reserve 8000-8003,${ssh_port},27017"

# nginx: total capacity must handle client + upstream connections
printf "  %-25s " "nginx capacity:"
w_proc=$(grep -E '^\s*worker_processes' /etc/nginx/nginx.conf \
    | awk '{print $2}' | tr -d ';')
[[ "${w_proc}" == "auto" ]] && w_proc=$(nproc)
w_conn=$(grep -E '^\s*worker_connections' /etc/nginx/nginx.conf \
    | awk '{print $2}' | tr -d ';')
total=$((w_proc * w_conn))
need=$((target * 2))
[[ "${total}" -ge "${need}" ]] \
    && pass "${total} >= ${need}" \
    || fail "${total} < ${need}"

# nginx: each worker's fd limit is twice worker_connections
printf "  %-25s " "nginx worker fd limit:"
w_pid=$(pgrep -u www-data -x nginx | head -1 || true)
w_lim=$(awk '/Max open files/ {print $4}' "/proc/${w_pid}/limits" 2>/dev/null || true)
[[ -n "${w_lim}" && "${w_lim}" -ge $((2 * w_conn)) ]] \
    && pass "${w_lim} >= $((2 * w_conn))" \
    || fail "${w_lim:-no worker} < $((2 * w_conn))"

# listen backlogs (nginx front door + each uvicorn port)
echo "  listen backlogs (>= ${expected_backlog}):"
for port in 443 8000 8001 8002 8003; do
    printf "    port %-18s " "${port}:"
    bl=$(ss -ltn | awk -v p=":${port}" '$4 ~ p {print $3}' | sort -rn | head -1)
    [[ -n "${bl:-}" && "${bl}" -ge "${expected_backlog}" ]] \
        && pass "${bl}" \
        || fail "${bl:-not listening}"
done

# per-process file-descriptor limits
echo "  fd limits (>= ${expected_nofile}):"
for port in 8000 8001 8002 8003; do
    printf "    port %-18s " "${port}:"
    pid=$(pgrep -f "port ${port}" | head -1 || true)
    if [[ -z "${pid}" ]]; then
        fail "no process"
        continue
    fi
    lim=$(awk '/Max open files/ {print $4}' "/proc/${pid}/limits")
    [[ "${lim}" -ge "${expected_nofile}" ]] \
        && pass "${lim}" \
        || fail "${lim} < ${expected_nofile}"
done

# mongodb: fd limit for data files + connections
printf "  %-25s " "mongodb fd limit:"
mongo_pid=$(pgrep -x mongod || true)
if [[ -n "${mongo_pid}" ]]; then
    mongo_fd=$(awk '/Max open files/ {print $4}' "/proc/${mongo_pid}/limits")
    [[ "${mongo_fd}" -ge 4096 ]] \
        && pass "${mongo_fd} >= 4096" \
        || fail "${mongo_fd} < 4096"
else
    fail "mongod not running"
fi

# mongodb: active connections vs pool capacity
printf "  %-25s " "mongo active conns:"
if command -v mongosh &>/dev/null; then
    curr_conns=$(mongosh --quiet --eval "db.serverStatus().connections.current")
    [[ "${curr_conns}" -lt 2048 ]] \
        && pass "${curr_conns}" \
        || warn "${curr_conns} (approaching pool limit)"
else
    fail "mongosh not found"
fi

# disk: I/O wait (high values signal MongoDB or PGN write pressure)
printf "  %-25s " "disk iowait:"
if command -v iostat &>/dev/null; then
    iowait=$(iostat -c 1 2 | awk '/^ / {v=$4} END {print v}')
    if awk "BEGIN {exit !(${iowait} < 5.0)}"; then
        pass "${iowait}%"
    else
        warn "${iowait}% (high)"
    fi
else
    fail "iostat not found (install sysstat)"
fi

echo "----------------------------------------------------"
```

## Stored document audit

`server/utils/validate_documents.py` checks the stored documents against the
schemas and counts the failures. It only reads. Run it on the production host
before deploying a change to `schemas.py` or a valgebra upgrade, from the
checkout of the release to deploy: it checks against that checkout's schemas.

```bash
cd server
uv run python utils/validate_documents.py
```

It checks every unfinished run, user, worker and net, and the `books`,
`legacy_usernames` and `github_api_cache` kvstore entries. A username the stored
`legacy_usernames` names passes, as it does in the server. `--db` names the
database (default `fishtest_new`), and `--limit` caps the documents read from
each collection.

`--mcp` also reads every document the MCP endpoint publishes, each through its
tool's result contract:

- every run, finished or not, as its `get_run` summary;
- each test that has played a game as its `get_elo` estimate and its
  `get_run_stats` statistics;
- each SPSA tune as its `get_spsa` parameters;
- each test run's workers as its `get_run_consistency` result, in a second
  pass that reads the runs' tasks;
- every stored action as a `search_actions` event;
- every active task's worker as a `list_active_workers` row;
- every net as a `list_networks` row;
- every contributor, all time and this month, as a `list_contributors` row.

Run it before setting `MCP_PATH`. An estimate takes milliseconds, so on a full
database the audit takes minutes; it prints its progress to stderr every
10,000 runs. Once the
endpoint serves, a result its contract refuses is logged as an error naming the
tool, the call's arguments, and the path and code of the first failure.

The report gives the documents checked and failing per group, then each failure
by group, path and code, with the `_id` of the first document that has it. A
list index prints as `[*]`, so one field failing across many tasks counts under
one path. A key of the wrong form prints `, key` after its path:
`['README.md'], key` is the key, and `['README.md']` the value under it. A key
the document does not declare has the code `extra_forbidden`. Runs are grouped
by their `version`.

What a failure costs depends on where the server validates the document:

| Group | Validated when | A failing document |
|---|---|---|
| `users` | a user is created, or saved by a profile edit, an approval, a block, or a test submitted with a new tests repository | the operation fails |
| `workers` | a worker is blocked, unblocked or given a message, and when a blocked worker asks for a task | the operation fails |
| `nns` | a net is uploaded, a test using it is submitted, or a download is counted | the operation fails; a download returns `500` |
| `runs vN` | one random unfinished run every 3 minutes, and a run when it stops or is deleted | logged: to stdout for a run older than the current run version, to the event log as well otherwise |
| `kvstore books` | every 15 minutes, with the other internal structures | logged to the event log |
| `kvstore legacy_usernames` | at startup | the entries that fail are dropped and logged |
| `kvstore github_api_cache` | at startup | the server starts with an empty cache and logs it |
| `mcp get_run vN`, `mcp get_elo vN`, `mcp get_run_stats vN` | each MCP tool call that reads the run | the call is a tool error; a run missing a field the tool reads is a JSON-RPC internal error |
| `mcp get_run_consistency` | each `get_run_consistency` call on the run | the call is a tool error |
| `mcp list_networks` | each `list_networks` call whose page holds the net | the call is a tool error |
| `mcp list_contributors user_cache`, `mcp list_contributors top_month` | each `list_contributors` call whose page holds the user | the call is a tool error |

A failing user, worker or net must be corrected before the deploy. A failing
run is only logged, and stops being checked when it finishes.

## Run float conversion (experimental)

`server/utils/convert_run_floats.py` is experimental and optional. An
unfinished run created before the float fields were written as floats can
store an int zero where the schema states a float. The server only logs such
a run, and the value becomes a float as the run updates, or leaves the check
when the run finishes. The script converts those values at once: each field
the schema reports as `float_type` whose stored value is an int, and not a
bool, becomes the same number as a double. It reads no finished run and
writes nothing else.

Stop every fishtest instance first: the primary holds unfinished runs in its
cache and writes them back whole, which undoes the conversion. Without
`--apply` the script lists the runs and fields it would convert:

```bash
cd server
uv run python utils/convert_run_floats.py
uv run python utils/convert_run_floats.py --apply
```

Run the stored document audit before and after to compare the failing runs.
