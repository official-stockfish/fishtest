# This file describes some of the data structures used by Fishtest so that they
# can be statically validated before they are processed further or written
# to the database.
#
# A schema denotes a *set* of Python values and validation is membership: the
# document is checked as it stands, never copied or coerced. Standard typing
# annotations are the notation — `Literal`, `list[T]`, `dict[K, V]`, `X | Y` —
# and `Annotated[T, ...]` narrows a base with the annotated-types markers. The
# native list and record literals carry the two shapes typing has no syntax for:
# a fixed-length list, and a record whose optional keys end in `?`. Where an
# element is a compiled validator they also spell the homogeneous shapes, `[v]`
# for `list[v]` and `{str: v}` for `dict[str, v]`, because a type checker
# refuses a variable inside a typing subscript; a constant set held in a
# sequence is `union(*values)` for the same reason. A list of so many items of
# one schema is `list_of(count, v)`. A mapping whose keys a pattern or a length
# narrows is keyed by that validator, `{run_id: v}`, and a relation reads its
# keys. Where no native form exists -- a set, a tuple, a list under `Annotated`
# -- the element is written `Annotated[object, v]`, which is `v` itself.
# `union`, `intersection` and `complement` compose all of it into a Boolean
# lattice, and the recipes below are the standard compositions over that
# lattice.
#
# See https://ppigazzini.github.io/valgebra/ for the schema language, the
# algebra, and the error model.
#
# Every schema here is compiled once, at import, into a Validator; a boundary
# calls `.validate(document)` on it. A `Predicate` is the one constraint that
# leaves Rust for Python, so it appears only where no marker denotes the set —
# a record's cross-field arithmetic, an address and the keys of a mapping keyed
# by one, a mailbox, a signature.
#
# A meet asks a predicate only of a value its other members admit, so a rule
# over a record's fields stands beside that record and reads them without
# guarding them: `Annotated[dict, record, at.Predicate(rule)]` runs the rule on
# the dicts the record admits alone, and a malformed document reports its
# fields, not a rule that could not read them. The base is `dict`, a type
# holding every member of the record, because a type checker reads the first
# argument of `Annotated` as a type expression and refuses a validator or a
# call there. The record in the metadata is written `Validator({...})`: a bare
# dict there is metadata valgebra does not recognize, and is ignored. A rule
# the algebra can state -- `implies`, `has`, `one_of` -- stays a conjunct,
# where a relation can still read it.
#
# Some of those predicates *raise* rather than return False, which valgebra
# reports as `predicate_error` instead of an ordinary non-membership. That is
# deliberate here: the aggregate rules below can say which numbers disagree and
# by how much, and the event log is the reader. A predicate with nothing to add
# returns False. Either refusal names the predicate by its qualified name,
# `expected a passing is_legacy_username`, so every rule is a named function: a
# lambda reads `<lambda>` and a closure carries its enclosing function's name.

import copy
import ipaddress
import math
import re
import sys
from datetime import UTC, datetime
from itertools import combinations, filterfalse
from typing import Annotated, Any, Literal

import annotated_types as at
from bson.objectid import ObjectId
from email_validator import validate_email
from valgebra import (
    Regex,
    Validator,
    anything,
    complement,
    intersection,
    recursive,
    union,
)

import fishtest.stats.stat_util
from fishtest.constants import (
    API_TOKEN_SCOPES,
    PASSWORD_MAX_LENGTH,
    VALID_USERNAME_PATTERN,
    supported_arches,
    supported_compilers,
)

# The failures a report lists of a document whose size nothing here bounds, such
# as a run or a worker's request: the full report's first ones, in its order.
# The walk stops there, so neither its cost nor its text grows with the failures
# past them, and the report opens by saying so: "the first 5 validation errors
# (stopped at limit=5):".
REPORT_LIMIT = 5

# Compositions over the lattice.


def implies(condition, then):
    """A value in `condition` must also be in `then`.

    The set is "outside the condition, or in the consequent", which asks the
    condition once of every value. A rule that a field's own constant decides is
    the union of one `open_record` for each constant instead: a check reads the
    field and walks the one record it names.
    """
    return union(complement(condition), then)


def has(*names):
    """A mapping carrying every one of `names`, whatever the values are.

    An open record declaring a key requires it there and says nothing about its
    value, so declaring all of them at once is the presence test — the same set
    a conjunction of one-key records denotes, in one node instead of a meet of
    them.
    """
    return open_record(dict.fromkeys(names, anything))


def at_least_one_of(*names):
    """A mapping carrying at least one of `names`."""
    return union(*(has(name) for name in names))


def at_most_one_of(*names):
    """A mapping carrying at most one of `names`.

    The complement of "some two of them are both present". Meeting it with
    `dict` keeps the schema a statement about mappings: a complement on its own
    admits every value the inner one rejects, a non-mapping included.
    """
    return intersection(
        dict,
        complement(union(*(has(a, b) for a, b in combinations(names, 2)))),
    )


def one_of(*names):
    """A mapping carrying exactly one of `names`."""
    return intersection(at_least_one_of(*names), at_most_one_of(*names))


def keys_in(key_schema, *fields):
    """A mapping whose every undeclared key belongs to `key_schema`.

    A clause's key is a type, a `Literal`, or a `str` narrowed by a pattern or
    a length, so a key narrowed any other way, by a predicate, is refused where
    it is written. Such keys are checked beside the mapping instead: meet this
    with the mapping's own shape, which stays in the algebra while the key
    constraint rides a predicate that no relation reads. `fields` names the
    record's declared keys, which its fields govern and its clauses do not.
    """
    declared = frozenset(fields)
    belongs = key_schema.is_valid

    def undeclared_keys_belong(mapping):
        # `filterfalse` asks each key with no Python between, and hands over the
        # keys outside the set alone. The refusal names the key.
        for key in filterfalse(belongs, mapping):
            if key not in declared:
                raise ValueError(f"The undeclared key {key!r} is outside the key set")
        return True

    # A refusal names a predicate by its `__qualname__`, which a closure reads
    # as `keys_in.<locals>.undeclared_keys_belong`.
    undeclared_keys_belong.__qualname__ = undeclared_keys_belong.__name__
    return Validator(Annotated[dict, at.Predicate(undeclared_keys_belong)])


def open_record(fields):
    """A record admitting undeclared keys, its nested records left closed.

    The catch-all clause over every key frees this record's undeclared ones,
    and the declared fields keep precedence over it. A record says its own
    openness, so a nested record that takes extra keys is an `open_record` too.
    """
    return Validator({**fields, anything: anything})


def list_of(count, element):
    """A list of exactly `count` items, each in `element`.

    The native literal of two items or more, `[element, element]`, denotes the
    same set and holds a schema for each position. One list under a length bound
    holds one schema, so the walk reads every item in one loop.
    """
    return Validator(Annotated[list[Annotated[object, element]], at.Len(count, count)])


# Scalars.

# `bool` subclasses `int`, so a bare `int` admits `True` and `False`. No count,
# index or priority here is a truth value, so every integer is met with the
# complement of `bool`. A float needs no such guard: `float` and `bool` are
# disjoint.
not_bool = complement(bool)
integer = Validator(Annotated[int, not_bool])
uint = Validator(Annotated[int, not_bool, at.Ge(0)])
suint = Validator(Annotated[int, not_bool, at.Gt(0)])
# A `float` holds `inf`, `-inf` and NaN. `load` reads a number past the float
# range, `1e400`, as an infinity, and `float()` reads "inf" and "nan" from a
# form, so a float field is bounded on both sides. Finite is the float range as
# bounds, the largest float on each side: NaN fails every comparison, and a
# relation reads the bounds like any other, where `at.IsFinite` is a predicate
# read for membership alone. The largest float is a bound JSON Schema writes,
# where it writes no infinity, so a schema published from these relates to
# them. A bad task's residual is the one float field left unbounded: it holds
# an infinity.
FLOAT_MAX = sys.float_info.max
finite_float = Validator(Annotated[float, at.Ge(-FLOAT_MAX), at.Le(FLOAT_MAX)])
ufloat = Validator(Annotated[float, at.Ge(0.0), at.Le(FLOAT_MAX)])
sfloat = Validator(Annotated[float, at.Gt(0.0), at.Le(FLOAT_MAX)])
# A match is played in pairs, so a game count is even.
game_count = Validator(Annotated[int, not_bool, at.Ge(0), at.MultipleOf(2)])

task_id = uint
timestamp = ufloat


def is_utc(value):
    return value.tzinfo == UTC


def is_unique(values):
    return len(set(values)) == len(values)


def is_gzip_data(value):
    # The gzip signature, which is what a mime-type probe reads for it too.
    return value[:2] == b"\x1f\x8b"


def is_ipv6_address(value):
    try:
        ipaddress.IPv6Address(value)
    except ValueError:
        return False
    return True


def is_email(value):
    # Deliverability needs DNS; the registration form checks that separately.
    validate_email(value, check_deliverability=False)
    return True


def is_regex_pattern(value):
    re.compile(value)
    return True


datetime_utc = Validator(Annotated[datetime, at.Predicate(is_utc)])
gzip_data = Validator(Annotated[bytes, at.Predicate(is_gzip_data)])
email = Validator(Annotated[str, at.Predicate(is_email)])
regex_pattern = Validator(Annotated[str, at.Predicate(is_regex_pattern)])

# `Regex` matches the whole string, as `re.fullmatch` does, and runs on the
# Rust engine: `\d`, `\w` and `\s` are Unicode-aware there exactly as in `re`,
# so a digit class is written `[0-9]` wherever the value is handed to `int()` or
# `float()` afterwards. Arabic-Indic digits are decimal digits to both engines
# and to Python's own parsers, which is not what any pattern here means.
#
# A predicate runs Python for every value it is asked of, so a pattern settles
# the addresses it can spell: an IPv4 address is four numbers to 255, none with
# a leading zero. A union asks the branch that runs a predicate only of a value
# its other branches refuse, so `ipaddress` reads the rest, and reads it as an
# IPv6 address alone.
IPV4_NUMBER = r"(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
ipv4_address = Validator(Annotated[str, Regex(rf"({IPV4_NUMBER}\.){{3}}{IPV4_NUMBER}")])
ip_address = ipv4_address | Validator(Annotated[str, at.Predicate(is_ipv6_address)])

# A Mongo ObjectId renders as 24 lowercase hex digits.
run_id = Validator(Annotated[str, Regex(r"[a-f0-9]{24}")])
run_id_pgns = Validator(Annotated[str, Regex(r"[a-f0-9]{24}-(0|[1-9][0-9]*)")])
run_name = Validator(Annotated[str, Regex(r".*-[a-f0-9]{7}"), at.MaxLen(23 + 1 + 7)])

ACTION_MESSAGE_SIZE = 5120
action_message = Validator(Annotated[str, at.MaxLen(ACTION_MESSAGE_SIZE)])
worker_message = Validator(Annotated[str, at.MaxLen(500)])

short_worker_name = Validator(Annotated[str, Regex(r".*-[0-9]+cores-[a-zA-Z0-9]{2,8}")])
long_worker_name = Validator(
    Annotated[str, Regex(r".*-[0-9]+cores-[a-zA-Z0-9]{2,8}-[a-f0-9]{4}\*?")]
)
worker_arch = union(*supported_arches)
compiler = union(*supported_compilers)

valid_username = Validator(Annotated[str, Regex(VALID_USERNAME_PATTERN)])
legacy_usernames = set()  # will be updated when the application starts up
# What the application loads into the set above, read from the kvstore.
legacy_usernames_schema = Validator(list[str])


# The predicate reads the module global, so the startup update is picked up.
def is_legacy_username(value):
    return value in legacy_usernames


legacy_username = Validator(Annotated[str, at.Predicate(is_legacy_username)])
username = valid_username | legacy_username
action_username = username | Literal["fishtest.system"]

net_name = Validator(Annotated[str, Regex(r"nn-[a-f0-9]{12}\.nnue")])
tc = Validator(
    Annotated[str, Regex(r"([1-9][0-9]*/)?[0-9]+(\.[0-9]+)?(\+[0-9]+(\.[0-9]+)?)?")]
)
str_int = Validator(Annotated[str, Regex(r"[1-9][0-9]*")])
sha = Validator(Annotated[str, Regex(r"[a-f0-9]{40}")])
sri384 = Validator(Annotated[str, Regex(r"(sha384-)?[0-9A-Za-z+/]{64}")])
uuid = Validator(
    Annotated[str, Regex(r"[0-9a-zA-Z]{2,8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}")]
)
# One class with a count is read by a table of its bytes, with no engine.
country_code = Validator(Annotated[str, Regex(r"[A-Z]{2}")])

# One pattern for both formats, since a mapping keyed by it asks it of each key.
book = Validator(Annotated[str, Regex(r".*\.(epd|pgn)")])

residual_color = Validator(Literal["green", "yellow", "red"])

# Accept trailing slash only at raw-input boundaries. Persisted documents use
# the slash-free canonical form.
github_repo_input = Validator(
    Annotated[
        str,
        Regex(r"https://(www\.)?github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?"),
    ]
)
github_repo = Validator(
    Annotated[
        str, Regex(r"https://(www\.)?github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
    ]
)
tests_repo = github_repo | Literal[""]
tests_repo_input = github_repo_input | Literal[""]
# A UNIX timestamp as a query parameter carries seconds, optionally fractional.
unix_timestamp_param = Validator(Annotated[str, Regex(r"[0-9]{10}(\.[0-9]+)?")])
# The machines view addresses one worker or the whole list.
worker_name_or_show = short_worker_name | Literal["show"]

# The GitHub commit payloads, as much of each as a reader here depends on. A
# third party writes them, so the shape a read needs is stated once and the read
# happens only where it holds. Each is an open record — "at least this" — which
# is what a reader tolerant of the fields it does not touch means, and what
# keeps a payload gaining a key from failing.
github_commits = Validator(Annotated[list, at.MinLen(1)])
github_commit_sha = Validator(open_record({"sha": Annotated[str, at.MinLen(1)]}))
github_commit_message = Validator(
    open_record({"commit": open_record({"message": str})})
)
# The format `datetime.strptime` is given, stated rather than discovered by the
# raise. An out-of-range date still parses as this shape, so the call keeps its
# own guard.
github_commit_date = Validator(
    Annotated[str, Regex(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")]
)
# The head commit is one the message reader accepts and carries a date besides,
# so it is the meet of the two rather than a third shape repeating the first.
github_commit_head = intersection(
    github_commit_message,
    open_record(
        {
            "commit": open_record(
                {"committer": open_record({"date": github_commit_date})}
            )
        }
    ),
)

# An engine option is `Name=Value`, space separated: printable ASCII with no
# space and no second `=`.
OPTION_CHAR = r"[\x21-\x3c\x3e-\x7e]"
SET_OPTION = rf"{OPTION_CHAR}+={OPTION_CHAR}+"
option_list = Validator(Annotated[str, Regex(rf"(|({SET_OPTION} )*{SET_OPTION})")])


def size_is_length(pgn_doc):
    return pgn_doc["size"] == len(pgn_doc["pgn_zip"])


pgns_schema = Validator(
    Annotated[
        dict,
        Validator(
            {
                "_id?": ObjectId,
                "run_id": run_id_pgns,
                "pgn_zip": gzip_data,
                "size": uint,
            }
        ),
        # The stored size is the length of the blob it describes.
        at.Predicate(size_is_length),
    ]
)

user_schema = Validator(
    {
        "_id?": ObjectId,
        "username": username,
        "password": Annotated[str, at.MaxLen(PASSWORD_MAX_LENGTH)],
        "registration_time": datetime_utc,
        "pending": bool,
        "blocked": bool,
        "email": email,
        "groups": Annotated[list[str], at.Predicate(is_unique)],
        "tests_repo": tests_repo,
        "machine_limit": uint,
    }
)

revoke_token_schema = Validator({"token": str})

api_token_schema = Validator(
    {
        "_id?": ObjectId,
        "token_hash": Annotated[str, Regex(r"[0-9a-f]{64}")],
        "username": username,
        "scope": Literal[API_TOKEN_SCOPES],
        "created_at": datetime_utc,
        "expires_at": datetime_utc,
        "last_used_at?": datetime_utc,
    }
)

kvstore_schema = Validator(
    {
        "_id": str,
        # The top: the value is whatever the caller stores, and the entries this
        # module does describe carry their own schema. `Any` and `anything` are
        # the same schema and differ only in what `repr` gives back, so this is
        # a choice of spelling — the one a reader of the annotation expects.
        "value": Any,
    }
)

# The GitHub API cache as the kvstore holds it: a version tag and the LRU
# entries as [key, value] pairs, where a key is the argument tuple the cache was
# keyed by. A bare `list` and a bare `tuple` each name their kind's whole set,
# and both spellings of a pair are admitted because a BSON round trip returns a
# tuple as a list. The version is checked where the constant lives, by meeting
# this with a record pinning it.
github_api_cache_key = Validator(list) | tuple
github_api_cache_entry = union(
    [github_api_cache_key, anything],
    tuple[Annotated[object, github_api_cache_key], object],
)
github_api_cache_schema = Validator(
    open_record({"version": uint, "lru_cache": [github_api_cache_entry]})
)

worker_schema = Validator(
    {
        "_id?": ObjectId,
        "worker_name": short_worker_name,
        "blocked": bool,
        "message": worker_message,
        "last_updated": datetime_utc,
    }
)


def first_test_before_last(net_doc):
    # A net carries both ends of the interval or neither, and a net with
    # neither has nothing to order.
    if "first_test" not in net_doc:
        return True
    first = net_doc["first_test"]["date"]
    last = net_doc["last_test"]["date"]
    if first <= last:
        return True
    else:
        raise Exception(
            f"The first test at {str(first)} is later than the last test at {str(last)}"
        )


net_test = Validator({"date": datetime_utc, "id": run_id})

nn_schema = Validator(
    Annotated[
        dict,
        intersection(
            {
                "_id?": ObjectId,
                "downloads": uint,
                "first_test?": net_test,
                "is_master?": True,
                "last_test?": net_test,
                "name": net_name,
                "user": username,
            },
            # A net that has been tested at all carries both ends of the
            # interval.
            implies(
                at_least_one_of("is_master", "first_test", "last_test"),
                has("first_test", "last_test"),
            ),
        ),
        # A net's first test cannot postdate its last.
        at.Predicate(first_test_before_last),
    ]
)

# Every kind of event the log holds.
ACTION_NAMES = (
    "failed_task",
    "crash_or_time",
    "dead_task",
    "system_event",
    "new_run",
    "upload_nn",
    "modify_run",
    "delete_run",
    "stop_run",
    "finished_run",
    "approve_run",
    "purge_run",
    "block_user",
    "accept_user",
    "block_worker",
    "log_message",
    "worker_log",
)

# The action documents are a tagged union: every branch pins its own "action"
# literal, so the branches are pairwise disjoint, and a check reads the
# document's "action" once and walks the one branch it names. An action no
# branch holds is refused at that field alone, naming every action. A rule over
# one action's keys is met with that action's record, and binds no other.
action_branches = (
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "failed_task",
        "username": action_username,
        "worker": long_worker_name,
        "run_id": run_id,
        "run": run_name,
        "task_id": task_id,
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "crash_or_time",
        "username": action_username,
        "worker": long_worker_name,
        "run_id": run_id,
        "run": run_name,
        "task_id": task_id,
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "dead_task",
        "username": action_username,
        "worker": long_worker_name,
        "run_id": run_id,
        "run": run_name,
        "task_id": task_id,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "system_event",
        "username": "fishtest.system",
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "new_run",
        "username": action_username,
        "run_id": run_id,
        "run": run_name,
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "upload_nn",
        "username": action_username,
        "nn": net_name,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "modify_run",
        "username": action_username,
        "run_id": run_id,
        "run": run_name,
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "delete_run",
        "username": action_username,
        "run_id": run_id,
        "run": run_name,
    },
    intersection(
        {
            "_id": ObjectId,
            "time": timestamp,
            "action": "stop_run",
            "username": action_username,
            "run_id": run_id,
            "run": run_name,
            "message": action_message,
            "worker?": long_worker_name,
            "task_id?": task_id,
        },
        # A stop attributed to a task names the worker that ran it.
        implies(at_least_one_of("worker", "task_id"), has("worker", "task_id")),
    ),
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "finished_run",
        "username": action_username,
        "run_id": run_id,
        "run": run_name,
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "approve_run",
        "username": action_username,
        "run_id": run_id,
        "run": run_name,
        "message": Literal["approved", "unapproved"],
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "purge_run",
        "username": action_username,
        "run_id": run_id,
        "run": run_name,
        "message": action_message,
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "block_user",
        "username": action_username,
        "user": str,
        "message": Literal["blocked", "unblocked"],
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "accept_user",
        "username": action_username,
        "user": str,
        "message": "accepted",
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "block_worker",
        "username": action_username,
        "worker": short_worker_name,
        "message": Literal["blocked", "unblocked"],
    },
    {
        "_id": ObjectId,
        "time": timestamp,
        "action": "log_message",
        "username": action_username,
        "worker?": long_worker_name,
        "message": action_message,
    },
    intersection(
        {
            "_id": ObjectId,
            "time": timestamp,
            "action": "worker_log",
            "username": action_username,
            "worker": long_worker_name,
            "message": action_message,
            "run_id?": run_id,
            "run?": run_name,
            "task_id?": task_id,
        },
        # A log attributed to a run names it both ways.
        implies(at_least_one_of("run_id", "run", "task_id"), has("run_id", "run")),
    ),
)

action_schema = union(*action_branches)


# The /api/actions body is the one request this module cannot describe as a
# document, because it is not one: it is a MongoDB filter a caller writes to
# search the actions above. So the schema states what a filter may *say*. A key
# it does not name has no clause admitting it, which is what refuses `$where`,
# `$expr`, `$function` and `$accumulator` — each of them runs a caller's code on
# the database server. `$regex` is left out for its own reason: the engine
# behind it backtracks, so a pattern is a way to spend the server's time.
#
# The operators kept are the ones the server's own query builder uses, and the
# fields are the ones an action document declares. A filter is answered by the
# database, so the sizes a caller can ask for are capped here.
ACTION_QUERY_LIST_MAX = 1000
ACTION_QUERY_CLAUSE_MAX = 16

# A constant an action field is compared against. The values arrive from JSON,
# so these are the kinds JSON has, and its numbers are every float but NaN,
# which JSON cannot write (RFC 8259, section 6). An infinity is one: `1e400`
# reads as one.
action_query_constant = union(str, int, Annotated[float, at.Ge(-math.inf)], bool, None)
action_query_list = Validator(
    Annotated[
        list[Annotated[object, action_query_constant]],
        at.MaxLen(ACTION_QUERY_LIST_MAX),
    ]
)
action_query_comparison = Validator(
    {
        "$eq?": action_query_constant,
        "$ne?": action_query_constant,
        "$gt?": action_query_constant,
        "$gte?": action_query_constant,
        "$lt?": action_query_constant,
        "$lte?": action_query_constant,
        "$in?": action_query_list,
        "$nin?": action_query_list,
    }
)
# A field is matched against a constant, or against a document of comparisons.
action_query_term = action_query_constant | action_query_comparison

# The fields a filter may match, the ones an action document declares. The MCP
# contract for the event log publishes the same tuple.
ACTION_QUERY_FIELDS = (
    "action",
    "username",
    "worker",
    "run_id",
    "run",
    "task_id",
    "time",
    "message",
    "nn",
    "user",
)

# The boolean operators take filters of the same shape, which is a fixpoint:
# `recursive` ties it, and the reference sits under a list, so membership stays
# decidable. A filter nested past the walk's own bound is refused as one.
action_query_schema = recursive(
    lambda query: {
        **{f"{field}?": action_query_term for field in ACTION_QUERY_FIELDS},
        # MongoDB refuses an empty clause list, so this does, with a message
        # that says which field rather than an OperationFailure.
        "$and?": Annotated[
            list[Annotated[object, query]],
            at.MinLen(1),
            at.MaxLen(ACTION_QUERY_CLAUSE_MAX),
        ],
        "$or?": Annotated[
            list[Annotated[object, query]],
            at.MinLen(1),
            at.MaxLen(ACTION_QUERY_CLAUSE_MAX),
        ],
        "$nor?": Annotated[
            list[Annotated[object, query]],
            at.MinLen(1),
            at.MaxLen(ACTION_QUERY_CLAUSE_MAX),
        ],
    }
)


# MongoDB stores an integer in 64 bits and encodes none past them, while JSON
# writes an integer of any size: `10000000000000000000` and `1e19` are one
# number, which Python reads as an int and a float.
INT64 = range(-(2**63), 2**63)


def bson_numbers(query: Any) -> Any:
    """Return `query` with each integer past 64 bits written as a float.

    A filter compares a field against the number, as it compares one against
    `1e19`; an integer past the float range is the infinity of its sign, as
    `1e400` reads.
    """
    if isinstance(query, dict):
        return {key: bson_numbers(value) for key, value in query.items()}
    if isinstance(query, list):
        return [bson_numbers(value) for value in query]
    if isinstance(query, int) and not isinstance(query, bool) and query not in INT64:
        try:
            return float(query)
        except OverflowError:
            return math.inf if query > 0 else -math.inf
    return query


# The action log filters an anonymous client may run: the ones
# static/js/notifications.js sends. Each is scoped to runs, which the run_id
# index answers, and names only actions and list sizes the script uses. Each is
# a filter `action_query_schema` admits, and its numbers are ones MongoDB
# stores as given.
ANONYMOUS_ACTIONS_RUN_IDS_MAX = 20  # designCapacity in notifications.js
anonymous_action_name = Literal["finished_run", "stop_run", "delete_run", "new_run"]
action_query_number = union(
    Validator(Annotated[int, not_bool, at.Ge(INT64.start), at.Le(INT64.stop - 1)]),
    finite_float,
)
anonymous_actions_query_schema = Validator(
    {
        "run_id": union(
            run_id,
            {
                "$in": Annotated[
                    list[Annotated[object, run_id]],
                    at.MaxLen(ANONYMOUS_ACTIONS_RUN_IDS_MAX),
                ]
            },
        ),
        "action?": union(
            anonymous_action_name,
            {"$in": Annotated[list[anonymous_action_name], at.MaxLen(4)]},
        ),
        "time?": {"$gte": action_query_number},
    }
)


# A list whose positions differ in what they mean is the native literal, which
# typing has no syntax for; a version is a list of three counts.
worker_info_fields = {
    "uname": str,
    "architecture": [str, str],
    "concurrency": suint,
    "max_memory": uint,
    "min_threads": suint,
    "username": username,
    "version": uint,
    "python_version": list_of(3, uint),
    "gcc_version": list_of(3, uint),
    "compiler": compiler,
    "unique_key": uuid,
    "modified": bool,
    "worker_arch": worker_arch | Literal["unknown"],
    "ARCH": str,
    "nps": ufloat,
    "near_github_api_limit": bool,
}

# The worker states its own identity; the server adds what it observed.
worker_info_schema_api = Validator(worker_info_fields)

worker_info_schema_runs = Validator(
    {
        **worker_info_fields,
        "remote_addr": ip_address,
        "country_code": country_code | Literal["?"],
    }
)


def valid_results(stats):
    losses, draws, wins = stats["losses"], stats["draws"], stats["wins"]
    # The game pairs by their score, from two losses to two wins.
    p0, p1, p2, p3, p4 = stats["pentanomial"]
    return (
        losses + draws + wins == 2 * (p0 + p1 + p2 + p3 + p4)
        and wins - losses == 2 * p4 + p3 - p1 - 2 * p0
        and p3 + 2 * p2 + p1 >= draws >= p3 + p1
    )


results_schema = Validator(
    Annotated[
        dict,
        Validator(
            {
                "wins": uint,
                "losses": uint,
                "draws": uint,
                "crashes": uint,
                "time_losses": uint,
                "pentanomial": list_of(5, uint),
            }
        ),
        # The game counts and the pentanomial frequencies describe the same
        # games.
        at.Predicate(valid_results),
    ]
)


def valid_spsa_results(stats):
    return stats["wins"] + stats["losses"] + stats["draws"] == stats["num_games"]


spsa_results_schema = Validator(
    Annotated[
        dict,
        Validator(
            {
                "wins": uint,
                "losses": uint,
                "draws": uint,
                "num_games": game_count,
                "sig": uint,
            }
        ),
        # An SPSA batch reports every game it was given.
        at.Predicate(valid_spsa_results),
    ]
)


api_access_schema = open_record(
    {"password": str, "worker_info": open_record({"username": username})}
)

api_schema = intersection(
    {
        "password": str,
        "run_id?": run_id,
        "task_id?": task_id,
        "pgn?": str,
        "message?": str,
        "worker_info": worker_info_schema_api,
        "spsa?": spsa_results_schema,
        "stats?": results_schema,
    },
    # A task is only addressable through the run that owns it.
    implies(has("task_id"), has("run_id")),
)


zero_results = {
    "wins": 0,
    "draws": 0,
    "losses": 0,
    "crashes": 0,
    "time_losses": 0,
    "pentanomial": 5 * [0],
}

# The same document as a schema: every field is the literal it holds.
zero_results_schema = {
    "wins": 0,
    "draws": 0,
    "losses": 0,
    "crashes": 0,
    "time_losses": 0,
    "pentanomial": [0, 0, 0, 0, 0],
}


def compute_results(run):
    results = copy.deepcopy(zero_results)
    for task in run["tasks"]:
        stats = task["stats"]
        for key in stats:
            if key != "pentanomial":
                results[key] += stats[key]
            else:
                for idx, penta in enumerate(stats["pentanomial"]):
                    results[key][idx] += penta
    return results


def compute_cores(run):
    cores = 0
    for task in run["tasks"]:
        if task["active"]:
            cores += task["worker_info"]["concurrency"]
    return cores


def compute_workers(run):
    workers = 0
    for task in run["tasks"]:
        if task["active"]:
            workers += 1
    return workers


def compute_committed_games(run):
    committed_games = 0
    for task in run["tasks"]:
        if not task["active"]:
            if "stats" in task:
                stats = task["stats"]
                committed_games += stats["wins"] + stats["losses"] + stats["draws"]
        else:
            committed_games += task["num_games"]
    return committed_games


def compute_total_games(run):
    total_games = 0
    for task in run["tasks"]:
        total_games += task["num_games"]
    return total_games


def compute_flags(run):
    no_flags = {"is_green": False, "is_yellow": False}
    green_flag = {"is_green": True, "is_yellow": False}
    yellow_flag = {"is_green": False, "is_yellow": True}
    results = run["results"]
    WLD = [results["wins"], results["losses"], results["draws"]]
    if not run["finished"]:
        return no_flags
    if "spsa" in run["args"]:
        return no_flags
    state = ""
    if "sprt" in run["args"]:
        state = run["args"]["sprt"].get("state", "")
    else:
        _, _, los = fishtest.stats.stat_util.get_elo(results["pentanomial"])

        if los < 0.05:
            state = "rejected"
        elif los > 0.95:
            state = "accepted"

    if state == "accepted":
        return green_flag
    elif state == "rejected" and WLD[0] > WLD[1]:
        return yellow_flag
    else:
        # Stopped SPRT test
        return no_flags


def final_results_must_match(run):
    results = compute_results(run)
    if results != run["results"]:
        raise Exception(
            f"The final results {run['results']} do not match the computed results {results}"
        )

    return True


def cores_must_match(run):
    cores = compute_cores(run)
    if cores != run["cores"]:
        raise Exception(f"Cores from tasks: {cores}. Cores from run: {run['cores']}")

    return True


def workers_must_match(run):
    workers = compute_workers(run)
    if workers != run["workers"]:
        raise Exception(
            f"Workers mismatch. Workers from tasks: {workers}. Workers from "
            f"run: {run['workers']}"
        )

    return True


def committed_games_must_match(run):
    committed_games = compute_committed_games(run)
    if committed_games != run["committed_games"]:
        raise Exception(
            f"Committed games mismatch. Committed games from tasks: {committed_games}. Committed games from "
            f"run: {run['committed_games']}"
        )

    return True


def total_games_must_match(run):
    total_games = compute_total_games(run)
    if total_games != run["total_games"]:
        raise Exception(
            f"Total games mismatch. Total games from tasks: {total_games}. Total games from "
            f"run: {run['total_games']}"
        )

    return True


def flags_must_match(run):
    flags = compute_flags(run)
    run_flags = {"is_green": run["is_green"], "is_yellow": run["is_yellow"]}
    if flags != run_flags:
        raise Exception(
            f"Flags mismatch. Computed flags: {flags}. Flags from run: {run_flags}"
        )
    return True


def packed_flips_length_must_match(run):
    """An SPSA task packs one bit per tuned parameter, rounded up to bytes.

    The length is fixed by the run's own parameter list, so no schema on the
    task alone can state it. A blob of the wrong length unpacks to the wrong
    flips rather than to an error, which is why this is checked here.
    """
    params = run["args"].get("spsa", {}).get("params", [])
    expected = -(-len(params) // 8)
    for task_index, task in enumerate(run["tasks"]):
        if "spsa_params" not in task:
            continue
        packed = task["spsa_params"]["packed_flips"]
        if len(packed) != expected:
            raise Exception(
                f"Task {task_index} packs {len(packed)} bytes of SPSA flips, "
                f"but {len(params)} parameters need {expected}"
            )
    return True


def is_undecided(run):
    completed_games = (
        run["results"]["wins"] + run["results"]["losses"] + run["results"]["draws"]
    )
    if completed_games >= run["args"]["num_games"]:
        return False
    if (
        "sprt" in run["args"]
        and "state" in run["args"]["sprt"]
        and run["args"]["sprt"]["state"] != ""
    ):
        return False
    return True


def unfinished_run_is_undecided(run):
    return run["finished"] or is_undecided(run)


# The following schema only matches new runs. The old runs
# are not compatible with it. For documentation purposes
# it would also be useful to have a "universal schema"
# that matches all the runs in the db.

# Please increment this if the format of the run schema
# changes. This will suppress spurious event log messages
# about non-validation of runs created with the prior
# schema.

RUN_VERSION = 25

sprt_overshoot = Validator(
    {
        "last_update": uint,
        "skipped_updates": uint,
        "ref0": finite_float,
        "m0": finite_float,
        "sq0": ufloat,
        "ref1": finite_float,
        "m1": finite_float,
        "sq1": ufloat,
    }
)

sprt_schema = intersection(
    {
        "alpha": 0.05,
        "beta": 0.05,
        "elo0": finite_float,
        "elo1": finite_float,
        "elo_model": "normalized",
        "state": Literal["", "accepted", "rejected"],
        "llr": finite_float,
        "batch_size": suint,
        # The bounds follow from alpha and beta, which this record pins.
        "lower_bound": -math.log(19),
        "upper_bound": math.log(19),
        "lost_samples?": uint,
        "illegal_update?": uint,
        "overshoot?": sprt_overshoot,
    },
    # Overshoot accounting and sample loss are the two ways a batch can be
    # reconciled, and a test uses one of them.
    one_of("overshoot", "lost_samples"),
)

spsa_param = Validator(
    {
        "name": str,
        "start": finite_float,
        "min": finite_float,
        "max": finite_float,
        "c_end": sfloat,
        "r_end": ufloat,
        "c": sfloat,
        "a_end": ufloat,
        "a": ufloat,
        "theta": finite_float,
    }
)

spsa_param_sample = Validator({"theta": finite_float, "R": ufloat, "c": ufloat})

spsa_schema = Validator(
    {
        "algorithm?": "classic",
        "A": uint,  # an iteration offset, in game pairs
        "alpha": ufloat,
        "gamma": ufloat,
        "raw_params": str,
        "iter": uint,
        "num_iter": uint,
        "params": [spsa_param],
        "param_history?": [[spsa_param_sample]],
    }
)

run_args_schema = intersection(
    {
        "base_tag": str,
        "new_tag": str,
        "base_nets": Annotated[
            list[Annotated[object, net_name]], at.Predicate(is_unique)
        ],
        "new_nets": Annotated[
            list[Annotated[object, net_name]], at.Predicate(is_unique)
        ],
        "num_games": game_count,
        "tc": tc,
        "new_tc": tc,
        "book": book,
        "book_depth": str_int,
        "threads": suint,
        "resolved_base": sha,
        "resolved_new": sha,
        "msg_base": str,
        "msg_new": str,
        "base_options": option_list,
        "new_options": option_list,
        "info": str,
        "base_signature": str_int,
        "new_signature": str_int,
        "username": username,
        "tests_repo": github_repo,
        "master_repo?": github_repo,  # present only when non-standard (rare)
        "auto_purge": bool,
        "throughput": uint,  # a percentage
        "itp": ufloat,  # throughput after the scheduler's adjustments
        "priority": integer,
        "adjudication": bool,
        "arch_filter?": regex_pattern,
        "compiler?": compiler,
        "sprt?": sprt_schema,
        "spsa?": spsa_schema,
    },
    # A test is either an SPRT or an SPSA tuning run, never both.
    at_most_one_of("sprt", "spsa"),
)

# The fields a task holds whether it runs or has stopped.
task_fields = {
    "num_games": game_count,
    "last_updated": datetime_utc,
    "start": uint,
    "stats": results_schema,
    "worker_info": worker_info_schema_runs,
}

# A task is one of two records, told apart by "active": a check reads the field
# once and walks the record it names.
running_task_schema = Validator(
    {
        **task_fields,
        "active": True,
        # Only a running task holds the SPSA state it is playing with.
        "spsa_params?": {
            "iter": uint,
            # One bit per tuned parameter; the run-level rule below decides
            # the length, which only the run's own parameter list fixes.
            "packed_flips": bytes,
        },
    }
)
stopped_task_schema = intersection(
    {**task_fields, "active": False, "bad?": True},
    # A task marked bad has its games discounted.
    implies(has("bad"), open_record({"stats": zero_results_schema})),
)
task_schema = union(running_task_schema, stopped_task_schema)

bad_task_schema = Validator(
    {
        "num_games": game_count,
        "active": False,
        "last_updated": datetime_utc,
        "start": uint,
        # A worker deviating past what the chi-squared survival function
        # resolves has an infinite residual.
        "residual": float,
        "residual_color": residual_color,
        "bad": True,
        "task_id": task_id,
        "stats": results_schema,
        "worker_info": worker_info_schema_runs,
    }
)

runs_schema = Validator(
    Annotated[
        dict,
        intersection(
            {
                "_id": ObjectId,
                "version": uint,
                "start_time": datetime_utc,
                "last_updated": datetime_utc,
                "tc_base": ufloat,
                "rescheduled_from?": run_id,
                "approved": bool,
                "approver": username | Literal[""],
                "finished": bool,
                "deleted": bool,
                "failed": bool,
                "failures": uint,
                "is_green": bool,
                "is_yellow": bool,
                "workers": uint,
                "cores": uint,
                "committed_games": uint,
                "total_games": uint,
                "results": results_schema,
                "nps": ufloat,
                "games_per_minute": ufloat,
                "args": run_args_schema,
                "tasks": [task_schema],
                "bad_tasks": [bad_task_schema],
            },
            # The conjuncts below constrain a few fields each, so each record is
            # an open one: a field a conjunct does not name is the other
            # conjuncts' business. Each is a union told apart by one field, so a
            # check reads that field and walks the one record it names.
            union(
                open_record({"failed": True, "failures": suint}),
                open_record({"failed": False}),
            ),
            union(
                open_record({"approved": True, "approver": username}),
                open_record({"approved": False, "approver": ""}),
            ),
            # A run is green or yellow, or neither.
            union(
                open_record({"is_green": True, "is_yellow": False}),
                open_record({"is_green": False}),
            ),
            union(
                # A finished run holds no worker and burns no cores.
                open_record(
                    {
                        "finished": True,
                        "workers": 0,
                        "cores": 0,
                        "nps": 0.0,
                        "games_per_minute": 0.0,
                        "tasks": [open_record({"active": False}), ...],
                    }
                ),
                # An unfinished run has not reached a verdict.
                open_record(
                    {
                        "finished": False,
                        "is_green": False,
                        "is_yellow": False,
                        "failed": False,
                        "deleted": False,
                    }
                ),
            ),
        ),
        # The run document repeats what its tasks say; each of these decides
        # one of those repetitions against the tasks themselves.
        at.Predicate(final_results_must_match),
        at.Predicate(packed_flips_length_must_match),
        at.Predicate(cores_must_match),
        at.Predicate(workers_must_match),
        at.Predicate(committed_games_must_match),
        at.Predicate(total_games_must_match),
        at.Predicate(flags_must_match),
        # An unfinished run has neither played out its games nor closed its
        # SPRT.
        at.Predicate(unfinished_run_is_undecided),
    ]
)

cache_entry_schema = Validator(
    {
        # The run itself is validated where it is written and where it is read
        # back, so the cache is checked for its own shape only.
        "run": dict,
        "is_changed": bool,  # Indicates if the run has changed since last_sync_time.
        "last_sync_time": timestamp,  # Last sync time (reading from or writing to db). If never synced then creation time.
        "last_access_time": timestamp,  # Last time the cache entry was touched (via buffer() or get_run()).
        "priority": integer,  # Entries with higher priority are synced first.
    }
)

cache_schema = Validator({run_id: cache_entry_schema})

wtt_map_schema = Validator(
    {short_worker_name: tuple[Annotated[object, run_id], Annotated[object, task_id]]}
)

# A predicate checks an address, and no clause is keyed by a predicate, so the
# key shape stands beside the mapping.
connections_counter_schema = intersection({str: suint}, keys_in(ip_address))

unfinished_runs_schema = Validator(set[Annotated[object, run_id]])

# A record with a typed catch-all: "last_run" names a run, and every other key
# is itself a run the worker has taken part in.
worker_runs_entry_schema = Validator({"last_run": run_id, run_id: True})

worker_runs_schema = Validator({short_worker_name: worker_runs_entry_schema})


def total_is_white_plus_black(book_doc):
    return book_doc["total"] == book_doc["white"] + book_doc["black"]


# The fields this server reads from a book's metadata.
book_fields = {
    "total": uint,
    "white": uint,
    "black": uint,
    "min_depth": uint | None,
    "max_depth": uint | None,
    "sri": sri384,
}

# Every position in a book opens with one side or the other.
book_schema = Validator(
    Annotated[dict, Validator(book_fields), at.Predicate(total_is_white_plus_black)]
)

books_schema = Validator({book: book_schema})

# books.json as the books repository serves it. A book there may describe more
# than this server reads, so the download's records are open ones, under the
# same rule, and the stored copy is the download projected onto `book_fields`.
# The keys stay book names: the mapping has no clause over any other key.
served_book_schema = Validator(
    Annotated[dict, open_record(book_fields), at.Predicate(total_is_white_plus_black)]
)
books_download_schema = Validator({book: served_book_schema})
