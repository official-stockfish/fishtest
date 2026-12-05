#!/usr/bin/env python3

# create_indexes.py - (re-)create indexes
#
# Run this script manually to create the indexes, it could take a few
# seconds/minutes to run.

import pprint
import sys

from pymongo import ASCENDING, DESCENDING, MongoClient

from fishtest.rundb import RunDb

db_name = "fishtest_new"

# MongoDB server is assumed to be on the same machine, if not user should use
# ssh with port forwarding to access the remote host.
conn = MongoClient("localhost")
db = conn[db_name]


def create_runs_indexes():
    rundb = RunDb()
    print("Creating indexes on runs collection")
    db["runs"].create_index(
        [("finished", ASCENDING)],
        name="unfinished_runs",
        partialFilterExpression={"finished": False},
    )
    # Keep "deleted" out of the partial filter or queries omitting it cannot
    # use this index; as a trailing key it still answers {"deleted": False}.
    db["runs"].create_index(
        [
            ("finished", ASCENDING),
            ("last_updated", DESCENDING),
            ("deleted", ASCENDING),
        ],
        name="finished_runs",
        partialFilterExpression={"finished": True},
    )
    db["runs"].create_index(
        [
            ("finished", ASCENDING),
            ("is_green", DESCENDING),
            ("last_updated", DESCENDING),
        ],
        name="finished_green_runs",
        partialFilterExpression={"finished": True, "is_green": True, "deleted": False},
    )
    db["runs"].create_index(
        [
            ("finished", ASCENDING),
            ("is_yellow", DESCENDING),
            ("last_updated", DESCENDING),
        ],
        name="finished_yellow_runs",
        partialFilterExpression={"finished": True, "is_yellow": True, "deleted": False},
    )
    db["runs"].create_index(
        [
            ("finished", ASCENDING),
            ("last_updated", DESCENDING),
            ("tc_base", DESCENDING),
        ],
        name="finished_ltc_runs",
        partialFilterExpression={
            "finished": True,
            "tc_base": {"$gte": rundb.ltc_lower_bound},
            "deleted": False,
        },
    )
    db["runs"].create_index(
        [("args.username", DESCENDING), ("last_updated", DESCENDING)],
        name="user_runs",
    )

    db["runs"].create_index(
        [
            ("args.username", DESCENDING),
            ("finished", ASCENDING),
            ("last_updated", DESCENDING),
        ],
        name="finished_user_runs",
        partialFilterExpression={"finished": True, "deleted": False},
    )
    db["runs"].create_index(
        [("args.info", "text")],
        name="finished_runs_text",
        default_language="none",
        partialFilterExpression={"finished": True, "deleted": False},
    )


def create_pgns_indexes():
    print("Creating indexes on pgns collection")
    db["pgns"].create_index([("run_id", DESCENDING)])


def create_nns_indexes():
    print("Creating indexes on nns collection")
    db["nns"].create_index([("name", DESCENDING)])


def create_users_indexes():
    db["users"].create_index("username", unique=True)


def create_api_tokens_indexes():
    db["api_tokens"].create_index("token_hash", unique=True)
    db["api_tokens"].create_index(
        [("username", ASCENDING), ("scope", ASCENDING)],
        unique=True,
    )
    # MongoDB deletes a token once its expiry passes, on its next TTL sweep.
    db["api_tokens"].create_index("expires_at", expireAfterSeconds=0)


def create_workers_indexes():
    db["workers"].create_index("worker_name", unique=True)


def create_actions_indexes():
    db["actions"].create_index(
        [("time", DESCENDING), ("_id", DESCENDING)],
        name="actions_time_id",
    )
    db["actions"].create_index(
        [("username", ASCENDING), ("time", DESCENDING), ("_id", DESCENDING)],
        name="actions_user_time_id",
    )
    db["actions"].create_index(
        [("action", ASCENDING), ("time", DESCENDING), ("_id", DESCENDING)],
        name="actions_action_time_id",
    )
    db["actions"].create_index(
        [("run_id", ASCENDING), ("time", DESCENDING), ("_id", DESCENDING)],
        name="actions_run_time_id",
    )
    db["actions"].create_index([("username", ASCENDING), ("_id", DESCENDING)])
    db["actions"].create_index([("action", ASCENDING), ("_id", DESCENDING)])
    db["actions"].create_index([("run_id", ASCENDING), ("_id", DESCENDING)])
    db["actions"].create_index(
        [
            ("action", "text"),
            ("username", "text"),
            ("worker", "text"),
            ("message", "text"),
            ("run", "text"),
            ("user", "text"),
            ("nn", "text"),
            ("_id", DESCENDING),
        ],
        default_language="none",
    )


def print_current_indexes():
    for collection_name in db.list_collection_names():
        c = db[collection_name]
        print("Current indexes on " + collection_name + ":")
        pprint.pprint(
            c.index_information(),
            stream=None,
            indent=2,
            width=110,
            depth=None,
        )
        print()


def drop_indexes(collection_name):
    # Drop all indexes on collection except _id_
    print(f"\nDropping indexes on {collection_name}")
    collection = db[collection_name]
    index_keys = list(collection.index_information().keys())
    print(f"Current indexes: {index_keys}")
    for idx in index_keys:
        if idx != "_id_":
            print("Dropping " + collection_name + " index " + idx + " ...")
            collection.drop_index(idx)


if __name__ == "__main__":
    # Takes a list of collection names as arguments.
    # For each collection name, this script drops indexes and re-creates them.
    # With no argument, indexes are printed, but no indexes are re-created.
    collection_names = sys.argv[1:]
    if collection_names:
        print("Re-creating indexes...")
        for collection_name in collection_names:
            if collection_name == "users":
                drop_indexes("users")
                create_users_indexes()
            if collection_name == "api_tokens":
                drop_indexes("api_tokens")
                create_api_tokens_indexes()
            if collection_name == "workers":
                drop_indexes("workers")
                create_workers_indexes()
            elif collection_name == "actions":
                drop_indexes("actions")
                create_actions_indexes()
            elif collection_name == "runs":
                drop_indexes("runs")
                create_runs_indexes()
            elif collection_name == "pgns":
                drop_indexes("pgns")
                create_pgns_indexes()
            elif collection_name == "nns":
                drop_indexes("nns")
                create_nns_indexes()
        print("Finished creating indexes!\n")
    print_current_indexes()
    if not collection_names:
        print(f"Collections in {db_name}: {db.list_collection_names()}")
        print(
            "Give a list of collection names as arguments to re-create indexes. For example:\n",
        )
        print(
            "  python3 create_indexes.py users runs - drops and creates indexes for runs and users\n",
        )
