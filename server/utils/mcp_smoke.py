#!/usr/bin/env python3
"""Call every MCP tool of a running instance, in each protocol era, and report.

The smoke test only reads. It connects to the MCP endpoint at a URL once per
protocol era, 2026-07-28 and the 2025-11-25 handshake, and checks that the
instance serves this checkout's listing, that each tool answers a call made
from the instance's own runs, that a call outside a contract is a tool error,
and that a tool the server does not list is a JSON-RPC error. It prints one
line per check and exits 1 when one fails; a check that has no run to read is
skipped. Its calls keep to the two requests a second nginx admits to the
endpoint, so a run takes some 20 seconds. The endpoint serves a caller with an
API token, which the smoke test reads from FISHTEST_TOKEN and sends over https
only, or over http to this machine.

    cd server
    FISHTEST_TOKEN=... uv run python utils/mcp_smoke.py https://SERVER_NAME/mcp
"""

import argparse
import asyncio
import ipaddress
import os
import sys
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, TextContent

from fishtest.mcp.contracts import TOOLS, TOOLS_DIGEST

ERAS = ("2026-07-28", "legacy")


# The pause before each call to a deployed endpoint: the deployment guide's
# nginx admits two requests a second to it, with a burst of 20, and the two
# protocol eras make some 36 requests between them.
PACE = 0.5


async def smoke(target, mode, *, pace=0.0):
    """Return the checks run against `target` in `mode`: (name, outcome, detail).

    The outcome is True or False, or None for a check skipped. Each tool call
    waits `pace` seconds first.
    """
    checks = []

    def check(name, passed, detail=""):
        checks.append((name, None if passed is None else bool(passed), detail))

    async with Client(target, mode=mode) as client:

        async def call(name, arguments):
            await asyncio.sleep(pace)
            return await client.call_tool(name, arguments)

        listing = await client.list_tools()
        names = [tool.name for tool in listing.tools]
        check("tools/list", names == [tool["name"] for tool in TOOLS], " ".join(names))
        info = (listing.meta or {}).get("io.modelcontextprotocol/serverInfo", {})
        version = info.get("version") or getattr(client.server_info, "version", "")
        check("version", version == TOOLS_DIGEST, f"{version}, checkout {TOOLS_DIGEST}")

        runs = []
        for name, arguments in (
            ("list_active_runs", {}),
            ("list_finished_runs", {"page": 1}),
        ):
            result = await call(name, arguments)
            found = (result.structured_content or {}).get("runs", [])
            check(name, not result.is_error, f"{len(found)} runs")
            runs += found

        result = await call("list_active_workers", {})
        found = result.structured_content or {}
        check(
            "list_active_workers",
            not result.is_error,
            f"{found.get('total', 0)} workers, {found.get('cores', 0)} cores",
        )

        result = await call("list_networks", {})
        found = result.structured_content or {}
        check("list_networks", not result.is_error, f"{found.get('total', 0)} nets")

        if runs:
            run_id = runs[0]["run_id"]
            result = await call("get_run", {"run_id": run_id})
            check("get_run", not result.is_error, run_id)
            result = await call("list_related_runs", {"run_id": run_id})
            found = (result.structured_content or {}).get("runs", [])
            check("list_related_runs", not result.is_error, f"{len(found)} runs")
        else:
            check("get_run", None, "no run to read")
            check("list_related_runs", None, "no run to read")
        # A test that has played a game: one that has not has no estimate and
        # no statistics.
        played = [
            run["run_id"]
            for run in runs
            if "spsa" not in run
            and any(run["results"][key] for key in ("wins", "losses", "draws"))
        ]
        if played:
            arguments = {"run_id": played[0]}
            result = await call("get_elo", arguments)
            check("get_elo", not result.is_error, played[0])
            result = await call("get_run_stats", arguments)
            check("get_run_stats", not result.is_error, played[0])
            result = await call("get_run_consistency", arguments)
            found = result.structured_content or {}
            workers = f"{found.get('total', 0)} workers"
            check("get_run_consistency", not result.is_error, workers)
        else:
            for name in ("get_elo", "get_run_stats", "get_run_consistency"):
                check(name, None, "no test that has played a game")
        tunes = [run["run_id"] for run in runs if "spsa" in run]
        if tunes:
            result = await call("get_spsa", {"run_id": tunes[0]})
            check("get_spsa", not result.is_error, tunes[0])
        else:
            check("get_spsa", None, "no SPSA tune to read")

        query = {"filter": {"action": "new_run"}, "limit": 1}
        result = await call("search_actions", query)
        found = (result.structured_content or {}).get("actions", [])
        check("search_actions", not result.is_error, f"{len(found)} actions")

        result = await call("list_contributors", {})
        found = result.structured_content or {}
        check(
            "list_contributors", not result.is_error, f"{found.get('total', 0)} users"
        )

        result = await call("count_actions", {"by": "action"})
        found = result.structured_content or {}
        check("count_actions", not result.is_error, f"{found.get('total', 0)} events")

        result = await call("get_run", {"run_id": "not a run"})
        text = " ".join(c.text for c in result.content if isinstance(c, TextContent))
        check("a refused call", result.is_error, text)

        try:
            await call("no_such_tool", {})
        except MCPError as e:
            check("an unknown tool", e.code == INVALID_PARAMS, f"{e.code} {e.message}")
        else:
            check("an unknown tool", False, "answered as a result")
    return checks


async def run(url, token):
    passed = True
    for mode in ERAS:
        # The SDK takes a header through a client of its own HTTP library.
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
            target = streamable_http_client(url, http_client=http)
            checks = await smoke(target, mode, pace=PACE)
        for name, outcome, detail in checks:
            label = {True: "ok", False: "FAIL", None: "skip"}[outcome]
            print(f"{mode:<10}  {label:<4}  {name}: {detail}")
            passed &= outcome is not False
    return passed


def sends_in_clear(url):
    """Report whether a token sent to `url` would cross a network unencrypted."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        return False
    host = parts.hostname or ""
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host != "localhost"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="the MCP endpoint, such as https://host/mcp")
    args = parser.parse_args()
    token = os.environ.get("FISHTEST_TOKEN", "")
    if not token:
        parser.error("set FISHTEST_TOKEN to an API token from the /user page")
    if sends_in_clear(args.url):
        parser.error("use an https URL: over http the token crosses in clear")
    sys.exit(0 if asyncio.run(run(args.url, token)) else 1)


if __name__ == "__main__":
    main()
