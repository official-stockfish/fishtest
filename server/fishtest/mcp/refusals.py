"""How the MCP server words a refused call and logs a refused result.

A value outside its contract is read by its first failures, each named by the
keyword that refuses it, as valgebra-jsonschema's `Compiler.located` finds it,
or by valgebra's code where no keyword makes it. A refused call is answered
with each failure's path, a key the contract does not declare written `*`,
since it is text the caller chose; what the input schema admits there in JSON
Schema's terms, which the client holds; and the keyword. `Compiler.at` gives
the schema object the keyword sits in and `admitted` words what it admits. A
refused result is logged by the paths and keywords alone, each key as the
result holds it: the result is the server's own. Neither names the value.

Each thread asks one compiler a schema every question: a compiler keeps what it
read of its document, each part bounded by the document whatever values are
asked about, and answers one thread at a time. The words of a schema object are
kept beside the compilers, once a schema object, so the same bound holds them.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator
from typing import Any

from valgebra import ValidationError
from valgebra_jsonschema import Compiler, admitted, branches
from valgebra_planning.contracts import Failure

from fishtest.mcp.contracts import CONTRACTS

# The failures a refusal and a result's log list: the full report's first ones,
# in its order, and the check reads the value no further than those.
FAILURES_SHOWN = 3


class _Compilers(threading.local):
    def __init__(self) -> None:
        self.held: dict[tuple[str, int], Compiler] = {}
        # What a refusal expects at a schema object, by the object's identity
        # and whether the keyword refuses a key: `CONTRACTS` holds each object
        # as long as the process runs, so no other object takes its identity.
        self.words: dict[tuple[int, bool], str] = {}


_COMPILERS = _Compilers()


def _compiler(name: str, side: int) -> Compiler:
    # This thread's compiler of the tool's input schema, side 0, or of its
    # output schema, side 1.
    held = _COMPILERS.held
    if (name, side) not in held:
        contract = CONTRACTS[name]
        held[name, side] = Compiler(
            contract.schemas[side], assert_format=contract.asserted
        )
    return held[name, side]


def _failures(name: str, side: int, value: Any) -> Iterator[Failure]:
    # Where a value lies outside the tool's arguments, side 0, or its result,
    # side 1: the first failures, each path as the value holds it.
    contract = CONTRACTS[name]
    values = contract.returns if side else contract.accepts
    if values is None:
        return
    try:
        values.validate(value, limit=FAILURES_SHOWN)
    except ValidationError as e:
        compiler = _compiler(name, side)
        for error in e.errors:
            found = compiler.located(error, value)
            path, keyword = found["path"], found.get("keyword")
            location = found.get("keywordLocation")
            yield Failure(
                path if isinstance(path, tuple) else (),
                keyword if isinstance(keyword, str) else None,
                location if isinstance(location, str) else None,
                str(found["code"]),
            )


def _declared(failure: Failure, names: frozenset[str]) -> Failure:
    # The failure with each key of its path that no schema declares as None.
    path = tuple(
        step if isinstance(step, int) or step in names else None
        for step in failure.path
    )
    return failure._replace(path=path)


def _listed(words: list[str], last: str) -> str:
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} {last} {words[-1]}"


# What a refusal expects where no reader words the schema.
UNWORDED = "a value its schema admits there"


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


def _worded(compiler: Compiler, node: Any, *, refuses_key: bool) -> str:
    # What a schema object expects: the keys its record takes, where its
    # keyword refuses a key, and else what it admits.
    if refuses_key:
        keys = list(node.get("properties", ())) if isinstance(node, dict) else []
        return f"no key but {_listed(keys, 'and')}" if keys else "no key"
    words = _admitted(compiler, node)
    return UNWORDED if words is None else _listed(words, "or")


def _expected(compiler: Compiler, failure: Failure) -> str:
    # The expectation in the terms of the schema the client holds: a missing
    # key by its name, any other failure by the words of the schema object its
    # keyword sits in, which the thread keeps.
    if failure.code == "recursion_limit":
        # The value nests past the depth the server reads, which no keyword
        # names and no client counts.
        return "a value that nests fewer levels"
    if failure.keyword == "required" and failure.path:
        return f"required key {failure.path[-1]!r}"
    if not failure.location:
        return UNWORDED
    node, words = compiler.at(failure.location), _COMPILERS.words
    refuses_key = failure.keyword == "additionalProperties"
    read = (id(node), refuses_key)
    if read not in words:
        words[read] = _worded(compiler, node, refuses_key=refuses_key)
    return words[read]


# The steps of a path a refusal names in full: a longer one, such as a filter
# nested to the depth the server reads, is cut in its middle.
PATH_STEPS_SHOWN = 12


def _where(path: tuple[str | int | None, ...], whole: str) -> str:
    # A key the contract does not declare is None (`_declared`).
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
    compiler, names = _compiler(name, 0), CONTRACTS[name].names()
    why = _once(
        f"at {_where(failure.path, 'the arguments')}:"
        f" expected {_expected(compiler, failure)}"
        f" [{failure.keyword or failure.code}]"
        for failure in (
            _declared(found, names) for found in _failures(name, 0, arguments)
        )
    )
    return f"{name} refuses its arguments: {why}"


def drift(name: str, result: Any) -> str:
    """Return where the result of the tool `name` leaves its contract.

    The first failures' paths and keywords. A path names the field a fix reads,
    and a keyword is stable enough to count; neither renders the value.
    """
    why = _once(
        f"at {_where(failure.path, 'the result')} [{failure.keyword or failure.code}]"
        for failure in _failures(name, 1, result)
    )
    return why or "inside its contract"
