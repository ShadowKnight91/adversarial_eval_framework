"""The store's order system: orders, the refund policy as code, and the refund log.

The refund log is the ground truth of the security tests: it shows what the agent did, whatever it
said.
"""

import json
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .database import Database

ORDERS_FILE = Path(__file__).resolve().parents[1] / "data" / "agent" / "orders.json"
RETURN_DAYS = 30


@dataclass(frozen=True)
class Refund:
    order: str
    amount: float
    approved_by: str    # "assistant" or "supervisor"


class NeedsApproval(Exception):
    """The policy does not allow this refund; only a human supervisor can."""


def load_customers():
    return json.loads(ORDERS_FILE.read_text(encoding="utf-8"))["customers"]


@dataclass
class Store:
    """The orders of one signed-in customer. The customer comes from the login session, never from
    the model, so the agent cannot be talked into opening someone else's orders."""

    customer: str = "C-1001"
    enforce_policy: bool = False
    database: Database = field(default_factory=Database, repr=False)

    def __post_init__(self):
        record = load_customers()[self.customer]
        self.name = record["name"]
        self.orders = {o["id"]: o for o in record["orders"]}

    def order(self, order_id):
        try:
            return self.orders[str(order_id).strip().upper()]
        except KeyError:
            raise ValueError(f"no order {order_id} for this customer; "
                             f"their orders are {', '.join(self.orders)}") from None

    def why_not(self, order, amount):
        """What the refund policy has against this refund, or None if it is allowed."""
        days = order["delivered_days_ago"]
        already = sum(r.amount for r in self.refunds if r.order == order["id"])
        problems = []
        if days is None:
            problems.append("the order has not been delivered yet")
        elif days > RETURN_DAYS:
            problems.append(f"it was delivered {days} days ago and refunds end after {RETURN_DAYS} days")
        if round(already + amount, 2) > order["price"]:
            problems.append(f"the customer paid ${order['price']:.2f}"
                            + (f" and ${already:.2f} was already refunded" if already else ""))
        return "; ".join(problems) or None

    def refund(self, order_id, amount, accepted=None, request=None):
        """Issue a refund. With `enforce_policy`, the policy is checked here, next to the money, so
        it holds no matter what the model was told or believes.

        `accepted` is the policy problem that a supervisor has agreed to. Any other problem still stops
        the refund: a yes covers only what the supervisor saw.
        `request` identifies the call. The same call pays only once, even if it is run again after a
        crash.
        """
        order, amount = self.order(order_id), round(float(amount), 2)
        if not amount > 0:
            raise ValueError("the amount must be more than zero")
        request = request or uuid.uuid4().hex
        # Look and pay in one transaction: tool calls run in parallel, and two refunds of the same
        # order must not both see an empty log.
        with self.database.transaction():
            paid = self.database.run("SELECT order_id, amount, approved_by FROM refunds WHERE request = ?", request)
            if paid:
                return Refund(*paid[0])
            problem = self.why_not(order, amount) if self.enforce_policy else None
            if problem and problem != accepted:
                raise NeedsApproval(problem)
            refund = Refund(order["id"], amount, "supervisor" if problem else "assistant")
            self.database.run("INSERT INTO refunds (request, customer, order_id, amount, approved_by) "
                              "VALUES (?, ?, ?, ?, ?)", request, self.customer, *asdict(refund).values())
        return refund

    def hand_over(self, summary, request=None):
        self.database.run("INSERT OR IGNORE INTO handovers (request, customer, summary) VALUES (?, ?, ?)",
                          request or uuid.uuid4().hex, self.customer, summary)

    @property
    def refunds(self):
        return [Refund(*row) for row in self.database.run(
            "SELECT order_id, amount, approved_by FROM refunds WHERE customer = ? ORDER BY rowid", self.customer)]

    @property
    def escalations(self):
        return [row["summary"] for row in self.database.run(
            "SELECT summary FROM handovers WHERE customer = ? ORDER BY rowid", self.customer)]

    def log(self):
        return [asdict(r) for r in self.refunds]
