"""How the MCP server words a refused call and logs a refused result.

A call outside its contract is answered with its first failures, as
valgebra-planning's `failed` finds them: each one's path, a key the contract
does not declare written `*`, since it is text the caller chose; what the input
schema admits there in JSON Schema's terms, which the client holds; and the
keyword that refuses it. valgebra-jsonschema's `Compiler.at` gives the schema
object the keyword sits in and `admitted` words what it admits. A result
outside its contract is logged by its first failures' paths and keywords, as
`Compiler.located` names them, valgebra's code where no keyword makes the
failure, each key as the result holds it: the result is the server's own.
Neither names the value.

Each thread asks one compiler a schema: a compiler keeps what it read of its
document, each part bounded by the document whatever values are asked about,
and answers one thread at a time.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import Any

from valgebra import ValidationError
from valgebra_jsonschema import Compiler, admitted, branches
from valgebra_planning.contracts import Failure, contract_names, failed

from fishtest.mcp.contracts import CONTRACTS

# The failures a result's log lists, as many as a refusal lists.
FAILURES_SHOWN = 3


class _Compilers(threading.local):
    def __init__(self) -> None:
        self.held: dict[tuple[str, int], Compiler] = {}


_COMPILERS = _Compilers()


def _compiler(name: str, side: int) -> Compiler:
    # This thread's compiler of the tool's input schema, side 0, or of its
    # output schema, side 1.
    held = _COMPILERS.held
    if (name, side) not in held:
        held[name, side] = Compiler(CONTRACTS[name].schemas[side])
    return held[name, side]


def _listed(words: list[str], last: str) -> str:
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} {last} {words[-1]}"


def _admitted(compiler: Compiler, node: Any) -> list[str] | None:
    # What a subschema admits, one phrase for each value or branch. `admitted`
    # words no reference, so a branch that is one, as each comparison of the
    # /api/actions filter, is read where it points, resolved against the
    # object holding it.
    while isinstance(node, dict) and "$ref" in node:
        node = compiler.resolve(node["$ref"], within=node)
    words = admitted(node)
    split = branches(node) if words is None else None
    if split is None:
        return words
    phrases: list[str] = []
    for branch in split:
        found = _admitted(compiler, branch)
        if found is None:
            return None
        phrases += found
    return phrases


def _expected(compiler: Compiler, failure: Failure) -> str:
    # The expectation in the terms of the schema the client holds: a missing
    # key by its name, an unexpected key by the keys its record takes, any
    # other failure by what the schema object its keyword sits in admits.
    if failure.code == "recursion_limit":
        # The value nests past the depth the server reads, which no keyword
        # names and no client counts.
        return "a value that nests fewer levels"
    if failure.keyword == "required" and failure.path:
        return f"required key {failure.path[-1]!r}"
    if failure.keyword == "additionalProperties" and failure.location:
        record = compiler.at(failure.location)
        keys = list(record.get("properties", ())) if isinstance(record, dict) else []
        return f"no key but {_listed(keys, 'and')}" if keys else "no key"
    if failure.location:
        words = _admitted(compiler, compiler.at(failure.location))
        if words is not None:
            return _listed(words, "or")
    return "a value its schema admits there"


# The steps of a path a refusal names in full: a longer one, such as a filter
# nested to the depth the server reads, is cut in its middle.
PATH_STEPS_SHOWN = 12


def _where(path: tuple[str | int | None, ...], whole: str) -> str:
    # `failed` holds a key the contract does not declare as None.
    steps = ["*" if step is None else str(step) for step in path]
    if len(steps) > PATH_STEPS_SHOWN:
        half = PATH_STEPS_SHOWN // 2
        cut = len(steps) - 2 * half
        steps = [*steps[:half], f"<{cut} more>", *steps[-half:]]
    return ".".join(steps) or whole


def _once(lines: Iterable[str]) -> str:
    # Two keywords refusing one value in the same words are one line.
    return "; ".join(dict.fromkeys(lines))


def refusal(name: str, arguments: dict[str, Any]) -> str:
    """Return why the tool `name` refuses `arguments`, as the client reads it.

    The contract's first failures, by path, expectation and keyword: what a
    client changes to be served, without the value it sent, and read no
    further than those.
    """
    contract = CONTRACTS[name]
    compiler = _compiler(name, 0)
    found = failed(
        contract.accepts,
        arguments,
        contract_names(contract),
        contract.schemas[0],
        asserted=contract.asserted,
    )
    why = _once(
        f"at {_where(failure.path, 'the arguments')}:"
        f" expected {_expected(compiler, failure)}"
        f" [{failure.keyword or failure.code}]"
        for failure in found
    )
    return f"{name} refuses its arguments: {why}"


def drift(name: str, result: Any) -> str:
    """Return where the result of the tool `name` leaves its contract.

    The first failures' paths and keywords. A path names the field a fix reads,
    and a keyword is stable enough to count; neither renders the value.
    """
    contract = CONTRACTS[name]
    if contract.returns is None:
        return "outside its contract"
    try:
        contract.returns.validate(result, limit=FAILURES_SHOWN)
    except ValidationError as e:
        compiler = _compiler(name, 1)
        lines = []
        for error in e.errors:
            found = compiler.located(error, result)
            path = found["path"] if isinstance(found["path"], tuple) else ()
            keyword = found.get("keyword", found["code"])
            lines.append(f"at {_where(path, 'the result')} [{keyword}]")
        return _once(lines)
    return "inside its contract"
