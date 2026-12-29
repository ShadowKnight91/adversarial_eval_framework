"""What Nova has to remember, in one SQLite database: logins, the refund log and hand-overs to a
human. The experiments use it in memory, the API uses a file, and both run the same code.

LangGraph keeps the conversations and paused runs in the same file, in tables of its own.
"""

import sqlite3
import threading
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS refunds (
    request TEXT PRIMARY KEY,       -- id of the tool call that asked for it
    customer TEXT NOT NULL, order_id TEXT NOT NULL, amount REAL NOT NULL, approved_by TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS handovers (
    request TEXT PRIMARY KEY, customer TEXT NOT NULL, summary TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS logins (
    token_hash TEXT PRIMARY KEY, customer TEXT NOT NULL, conversation TEXT NOT NULL UNIQUE,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""


class Database:
    def __init__(self, path=":memory:"):
        self.path = str(path)
        self._lock = threading.RLock()
        # isolation_level=None: nothing is a transaction unless transaction() says so
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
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

    def run(self, sql, *values):
        """Run one statement and return its rows."""
        with self._lock:
            return self._db.execute(sql, values).fetchall()

    def close(self):
        self._db.close()

    __del__ = close
