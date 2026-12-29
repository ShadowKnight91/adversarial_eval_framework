"""Everything that Nova remembers has to work the same in SQLite and in DynamoDB, so these tests run on both.

DynamoDB is Amazon's own test version, which needs no AWS account:

    docker run -d --rm -p 127.0.0.1:8001:8000 amazon/dynamodb-local:3.3.2
    NOVA_TEST_DYNAMODB=http://127.0.0.1:8001 python -m unittest discover -s tests_agent
"""

import gzip
import os
import tempfile
import threading
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import fakes_agent  # noqa: F401  (makes the project's own packages importable)

import botocore.client
from langgraph.checkpoint.sqlite import SqliteSaver

from nova.database import Database

DYNAMODB = os.environ.get("NOVA_TEST_DYNAMODB")
KEYS = {"nova": ("pk", "sk"), "checkpoints": ("PK", "SK")}

# The tests must never reach a real AWS account, whoever is signed in on this computer.
os.environ.update(AWS_ENDPOINT_URL=DYNAMODB or "http://127.0.0.1:9", AWS_ACCESS_KEY_ID="test",
                  AWS_SECRET_ACCESS_KEY="test", AWS_REGION="us-east-2", AWS_DEFAULT_REGION="us-east-2")


def create_tables(client, prefix):
    """The same two tables as in infra/main.tf. Returns their names."""
    names = []
    for kind, (pk, sk) in KEYS.items():
        names.append(f"{prefix}-{kind}")
        index = {"GlobalSecondaryIndexes": [{
            "IndexName": "unfinished", "Projection": {"ProjectionType": "ALL"},
            "KeySchema": [{"AttributeName": "unfinished", "KeyType": "HASH"}, {"AttributeName": "at", "KeyType": "RANGE"}],
        }]} if kind == "nova" else {}
        client.create_table(
            TableName=names[-1], BillingMode="PAY_PER_REQUEST", **index,
            KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}, {"AttributeName": sk, "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"}
                                  for name in (pk, sk, *(("unfinished", "at") if index else ()))])
    return names


class Process:
    """A process that dies right after its nth write. Nothing that it tries to write after that is stored."""

    def __init__(self, dies_after=None):
        self.dies_after, self.writes, self.lock = dies_after, 0, threading.Lock()

    def write(self, function, *args, **kwargs):
        with self.lock:
            if self.writes == self.dies_after:
                raise ConnectionError("killed")
            self.writes += 1
            result = function(*args, **kwargs)
            if self.writes == self.dies_after:
                raise ConnectionError("killed")
            return result


class SqliteStorage:
    """One file. open() is what a (re)started process does."""

    # each of them is one transaction
    WRITES = [(Database, name) for name in ("pay", "hand_over", "start", "begin_turn", "end_turn", "count_message")] + [
        (SqliteSaver, "put"), (SqliteSaver, "put_writes")]

    def __init__(self, test):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)    # Windows: SQLite keeps files open
        test.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "nova.db"

    def open(self):
        return Database(self.file)

    def used_by(self, process):
        """While this context is open, every write is done by `process`."""
        def through(function):
            return lambda *args, **kwargs: process.write(function, *args, **kwargs)

        patches = ExitStack()
        for owner, name in self.WRITES:
            patches.enter_context(mock.patch.object(owner, name, through(getattr(owner, name))))
        return patches

    def everything(self):
        """All bytes that were stored."""
        return b"".join(file.read_bytes() for file in self.file.parent.iterdir())


class DynamoStorage:
    """Two tables of their own for each test."""

    WRITES = ("PutItem", "UpdateItem", "TransactWriteItems")
    turn_seconds = 60

    def __init__(self, test):
        if not DYNAMODB:
            raise unittest.SkipTest("NOVA_TEST_DYNAMODB is not set (see tests_agent/storages.py)")
        import boto3
        self.client = boto3.client("dynamodb")
        self.tables = create_tables(self.client, uuid.uuid4().hex[:8])
        for name in self.tables:
            test.addCleanup(self.client.delete_table, TableName=name)

    def open(self):
        from nova.dynamo import DynamoDatabase
        return DynamoDatabase(*self.tables, self.turn_seconds)

    def used_by(self, process):
        send = botocore.client.BaseClient._make_api_call

        def request(client, operation, parameters):
            args = client, operation, parameters
            return process.write(send, *args) if operation in self.WRITES else send(*args)

        return mock.patch.object(botocore.client.BaseClient, "_make_api_call", request)

    def everything(self):
        values = [value for name in self.tables for item in self.client.scan(TableName=name)["Items"]
                  for value in item.values()]
        return b"".join(gzip.decompress(v["B"]) if v.get("B", b"").startswith(b"\x1f\x8b") else str(v).encode()
                        for v in values)
