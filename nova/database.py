"""What Nova has to remember: conversations, the refund log and hand-overs to a human.

There are two versions with the same methods. This one keeps everything in one SQLite file, or in memory
for the experiments. The one in dynamo.py uses Amazon DynamoDB, so that several copies of the service can
work at the same time. Neither of them knows what the store allows: that is in store.py, once for both.
"""

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS refunds (
    request TEXT PRIMARY KEY,       -- id of the tool call that asked for it
    customer TEXT NOT NULL, order_id TEXT NOT NULL, amount REAL NOT NULL, approved_by TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS handovers (
    request TEXT PRIMARY KEY, customer TEXT NOT NULL, summary TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, customer TEXT NOT NULL, unfinished INTEGER NOT NULL DEFAULT 0,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, messages INTEGER NOT NULL);
"""


def today():
    return datetime.now(timezone.utc).date().isoformat()


class Database:
    def __init__(self, path=":memory:"):
        self.path = str(path)
        self._lock, self._busy, self._checkpoints = threading.RLock(), set(), None
        self._db = self._connect(isolation_level=None)  # nothing is a transaction unless _transaction() says so
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def _connect(self, **options):
        return sqlite3.connect(self.path, check_same_thread=False, timeout=30, **options)

    @contextmanager
    def _transaction(self):
        """All or nothing, and only one at a time: across threads (the lock) and across processes that
        use the same file (BEGIN IMMEDIATE)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _run(self, sql, *values):
        with self._lock:
            return self._db.execute(sql, values).fetchall()

    # ----------------------------------------------------------------- refunds and hand-overs

    def pay(self, request, customer, order, amount, approve):
        """Pay a refund, once per `request`: if it is already in the log, that is the result.

        `approve` gets the sum that was refunded for this order before. It returns who approves the
        refund, or raises an exception to stop it. Asking and paying are one step, so two refunds of
        the same order can never both see an empty log."""
        with self._transaction():
            paid = self._run("SELECT order_id AS 'order', amount, approved_by FROM refunds WHERE request = ?", request)
            if paid:
                return dict(paid[0])
            already, = self._run("SELECT TOTAL(amount) FROM refunds WHERE customer = ? AND order_id = ?", customer, order)
            approved_by = approve(already[0])
            self._run("INSERT INTO refunds (request, customer, order_id, amount, approved_by) VALUES (?, ?, ?, ?, ?)",
                      request, customer, order, amount, approved_by)
        return {"order": order, "amount": amount, "approved_by": approved_by}

    def refunds(self, *customers):
        """The refund log of these customers, oldest first."""
        return self._log("customer, order_id AS 'order', amount, approved_by, at FROM refunds", customers)

    def hand_over(self, request, customer, summary):
        self._run("INSERT OR IGNORE INTO handovers (request, customer, summary) VALUES (?, ?, ?)",
                  request, customer, summary)

    def handovers(self, *customers):
        return self._log("customer, summary, at FROM handovers", customers)

    def _log(self, what, customers):
        places = ", ".join("?" * len(customers))
        return [dict(row) for row in self._run(f"SELECT {what} WHERE customer IN ({places}) ORDER BY rowid", *customers)]

    # ----------------------------------------------------------------- conversations

    def start(self, conversation, customer):
        self._run("INSERT INTO conversations (id, customer) VALUES (?, ?)", conversation, customer)

    def customer_of(self, conversation):
        """None if there is no such conversation."""
        rows = self._run("SELECT customer FROM conversations WHERE id = ?", conversation)
        return rows[0]["customer"] if rows else None

    def begin_turn(self, conversation):
        """Reserve a conversation for one run. Returns what end_turn() needs, or None if another run has
        the conversation. From now on it counts as unfinished, also after a crash, until end_turn() says
        otherwise."""
        with self._lock:
            if conversation in self._busy or not self.customer_of(conversation):
                return None
            self._run("UPDATE conversations SET unfinished = 1 WHERE id = ?", conversation)
            self._busy.add(conversation)    # in memory: when this process dies, nobody has the conversation
            return conversation

    def end_turn(self, turn, finished):
        with self._lock:
            self._busy.discard(turn)
            if finished:
                self._run("UPDATE conversations SET unfinished = 0 WHERE id = ?", turn)

    def unfinished(self):
        """[(conversation, customer)] where a refund may be waiting for a supervisor."""
        return [tuple(row) for row in self._run("SELECT id, customer FROM conversations WHERE unfinished ORDER BY rowid")]

    def count_message(self, limit):
        """Count a message; False, and not counted, if there were already `limit` today."""
        return bool(self._run("INSERT INTO days VALUES (?, 1) ON CONFLICT DO UPDATE SET messages = messages + 1 "
                              "WHERE messages < ? RETURNING messages", today(), limit))

    def checkpointer(self):
        """Where LangGraph keeps the messages and the paused runs: in the same file, in tables of its own."""
        from langgraph.checkpoint.sqlite import SqliteSaver
        if not self._checkpoints:
            self._checkpoints = SqliteSaver(self._connect())
            self._checkpoints.setup()   # now, not during the first request: it needs the file for itself
        return self._checkpoints

    def close(self):
        if self._checkpoints:
            self._checkpoints.conn.close()
        self._db.close()

    __del__ = close
