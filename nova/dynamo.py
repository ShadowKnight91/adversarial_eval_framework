"""The same memory as in database.py, kept in Amazon DynamoDB: any number of copies of the service can use
it, and each of them can disappear at any moment.

One table, with a partition key `pk` and a sort key `sk`:

    conversation#<id>   -                  customer; `unfinished`, and who is working on it until when
    customer#C-1001     refunds#NW-10482   all refunds of this order, and a version number
    customer#C-1001     handover#<id>      what the customer needs
    day#2026-12-29      -                  how many messages came in

SQLite can lock the file while the refund policy is checked. DynamoDB has no such lock. It has writes with
a condition instead: checking the condition and writing are one step, and the loser starts again.

LangGraph's checkpoints are in a second table. `expires` and `ttl` tell DynamoDB when it may delete an item.
"""

import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.config import Config
from langgraph.checkpoint.base import WRITES_IDX_MAP
from langgraph_checkpoint_aws import DynamoDBSaver

from .database import today

KEEP = 30 * 24 * 3600   # seconds until a conversation is forgotten, counted from its last message
CONFIG = Config(connect_timeout=2, read_timeout=5, retries={"mode": "standard", "total_max_attempts": 4},
                max_pool_connections=50)
SESSION = boto3.Session()   # shared, because every session loads the description of DynamoDB again (0.2 s)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


class DynamoDatabase:
    """`turn_seconds` is the longest time that one run can take. Whoever holds a conversation for longer
    is dead, and the next run may take it over."""

    def __init__(self, table, checkpoint_table, turn_seconds):
        self.table, self.checkpoint_table, self.turn_seconds = table, checkpoint_table, turn_seconds
        # This client takes plain Python values. Unlike the resource it comes from, threads can share it.
        self._db = SESSION.resource("dynamodb", config=CONFIG).meta.client

    def _get(self, pk, sk="-"):
        return self._db.get_item(TableName=self.table, Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")

    def _query(self, **request):
        pages = self._db.get_paginator("query").paginate(TableName=self.table, **request)
        return [item for page in pages for item in page["Items"]]

    def _write(self, operation, **request):
        """False if the condition of this write is not met."""
        try:
            getattr(self._db, operation)(TableName=self.table, **request)
            return True
        except self._db.exceptions.ConditionalCheckFailedException:
            return False

    # ----------------------------------------------------------------- refunds and hand-overs

    def pay(self, request, customer, order, amount, approve):
        """See Database.pay(). Paying means adding to the order's item, on the condition that nobody
        else has changed it since it was read. This also covers a lost reply: the write is sent again, its
        condition fails, and then the refund is found in the item."""
        key = {"pk": f"customer#{customer}", "sk": f"refunds#{order}"}
        while True:
            item = self._get(**key) or {"refunds": [], "version": 0}
            paid = next((r for r in item["refunds"] if r["request"] == request), None)
            if paid:
                return {"order": order, "amount": float(paid["amount"]), "approved_by": paid["approved_by"]}
            approved_by = approve(float(sum(r["amount"] for r in item["refunds"])))
            refund = {"request": request, "amount": Decimal(str(amount)), "approved_by": approved_by, "at": _now()}
            if self._write("put_item",
                           Item={**key, "refunds": item["refunds"] + [refund], "version": item["version"] + 1},
                           ConditionExpression="attribute_not_exists(pk) OR version = :seen",
                           ExpressionAttributeValues={":seen": item["version"]}):
                return {"order": order, "amount": amount, "approved_by": approved_by}

    def _of(self, customer, kind):
        return self._query(KeyConditionExpression="pk = :pk AND begins_with(sk, :kind)", ConsistentRead=True,
                           ExpressionAttributeValues={":pk": f"customer#{customer}", ":kind": kind})

    def refunds(self, *customers):
        return sorted(({"customer": customer, "order": item["sk"].removeprefix("refunds#"),
                        "amount": float(r["amount"]), "approved_by": r["approved_by"], "at": r["at"]}
                       for customer in customers for item in self._of(customer, "refunds#") for r in item["refunds"]),
                      key=lambda refund: refund["at"])

    def hand_over(self, request, customer, summary):
        self._write("put_item", ConditionExpression="attribute_not_exists(pk)", Item={
            "pk": f"customer#{customer}", "sk": f"handover#{request}", "summary": summary, "at": _now()})

    def handovers(self, *customers):
        return sorted(({"customer": customer, "summary": item["summary"], "at": item["at"]}
                       for customer in customers for item in self._of(customer, "handover#")),
                      key=lambda handover: handover["at"])

    # ----------------------------------------------------------------- conversations

    def start(self, conversation, customer):
        self._write("put_item", Item={"pk": f"conversation#{conversation}", "sk": "-", "customer": customer,
                                      "at": _now(), "expires": int(time.time()) + KEEP})

    def customer_of(self, conversation):
        """An expired conversation counts as deleted. DynamoDB takes its time with it, and may have
        deleted some of the checkpoints already."""
        item = self._get(f"conversation#{conversation}")
        return item["customer"] if item and item["expires"] > time.time() else None

    def begin_turn(self, conversation):
        """See Database.begin_turn(). The reservation runs out, because a process that dies cannot give
        it back."""
        run, now = uuid.uuid4().hex, int(time.time())
        reserved = self._write(
            "update_item", Key={"pk": f"conversation#{conversation}", "sk": "-"},
            UpdateExpression="SET run = :run, busy_until = :until, unfinished = :yes, expires = :expires",
            ConditionExpression="attribute_exists(pk) AND (attribute_not_exists(run) OR busy_until < :now OR run = :run)",
            ExpressionAttributeValues={":run": run, ":now": now, ":until": now + self.turn_seconds, ":yes": "yes",
                                       ":expires": now + KEEP})
        return (conversation, run) if reserved else None

    def end_turn(self, turn, finished):
        conversation, run = turn
        self._write("update_item", Key={"pk": f"conversation#{conversation}", "sk": "-"},
                    UpdateExpression="REMOVE run, busy_until" + (", unfinished" if finished else ""),
                    ConditionExpression="run = :run", ExpressionAttributeValues={":run": run})

    def unfinished(self):
        """Read from an index that holds only the items with the attribute `unfinished`. It lags behind the
        table for a moment. That does no harm: a turn sets the attribute before the model starts to think."""
        items = self._query(IndexName="unfinished", KeyConditionExpression="unfinished = :yes",
                            ExpressionAttributeValues={":yes": "yes"})
        return [(item["pk"].removeprefix("conversation#"), item["customer"])
                for item in items if item["expires"] > time.time()]

    def count_message(self, limit):
        return self._write("update_item", Key={"pk": f"day#{today()}", "sk": "-"},
                           UpdateExpression="ADD messages :one SET expires = :expires",
                           ConditionExpression="attribute_not_exists(messages) OR messages < :limit",
                           ExpressionAttributeValues={":one": 1, ":limit": limit, ":expires": int(time.time()) + KEEP})

    def checkpointer(self):
        return Checkpoints(self.checkpoint_table, SESSION, boto_config=CONFIG, ttl_seconds=KEEP,
                           consistent_read=True, enable_checkpoint_compression=True)

    def close(self):
        pass


class Checkpoints(DynamoDBSaver):
    """LangGraph's saver writes the result of a step piece by piece. If the process dies in between, the step
    counts as done although a part of its result is missing, and the conversation ends without an answer. Here
    all pieces are written, or none."""

    def put_writes(self, config, writes, task_id, task_path=""):
        where, puts = config["configurable"], []
        again = all(channel in WRITES_IDX_MAP for channel, _ in writes)     # these may replace older ones
        condition = {} if again else {"ConditionExpression": "attribute_not_exists(PK)"}
        for item, payload in self.repo._build_write_items(where["thread_id"], where.get("checkpoint_ns", ""),
                                                          where["checkpoint_id"], writes, task_id, task_path):
            content = {"PK": {"S": payload["chunk_key"]}, "SK": {"S": "CHUNK"}, "ttl": item["ttl"],
                       "payload": {"B": payload["value_data"]}}
            puts += [{"Put": {"TableName": self.table_name, "Item": i, **condition}} for i in (item, content)]
        while puts:
            try:
                self.client.transact_write_items(TransactItems=puts)
                return
            except self.client.exceptions.TransactionCanceledException as e:
                missing = [p for p, reason in zip(puts, e.response["CancellationReasons"])
                           if reason["Code"] != "ConditionalCheckFailed"]
                if len(missing) == len(puts):
                    raise
                puts = missing      # the others are there already
