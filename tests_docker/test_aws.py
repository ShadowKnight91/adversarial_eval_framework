"""Nova as it runs on AWS: any number of copies, and each of them can disappear at any moment. Two copies in
containers share one DynamoDB (compose.aws.yaml). Needs Docker and any Python 3, no packages and no AWS account:

    python tests_docker/test_aws.py
"""

import hashlib
import os
import secrets
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from nova.client import ApiError, Conversation, Nova  # noqa: E402

CODE, TOKEN = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
ENV = {**os.environ, **{name: hashlib.sha256(secret.encode()).hexdigest()
                        for name, secret in (("NOVA_ACCESS_SHA256", CODE), ("NOVA_SUPERVISOR_SHA256", TOKEN))}}


def compose(*args):
    done = subprocess.run(["docker", "compose", "-f", "tests_docker/compose.aws.yaml", *args], cwd=ROOT, env=ENV,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{done.stderr[-3000:]}")
    return done.stdout


class TwoCopiesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compose("down", "--volumes", "--timeout", "1")
        cls.addClassCleanup(compose, "down", "--volumes", "--timeout", "1")
        try:
            compose("up", "--build", "--wait", "one", "two")
        except RuntimeError:
            print(compose("logs", "--tail", "50"), file=sys.stderr)
            raise
        cls.one, cls.two = (Nova(f"http://127.0.0.1:{port}", TOKEN, CODE, timeout=60) for port in (8097, 8098))

    @staticmethod
    def on(nova, customer):
        """The same chat, but the next message goes to this copy."""
        return Conversation(nova, customer.token, customer.name)

    def refunds(self, order):
        return [(r["amount"], r["approved_by"]) for r in self.one.refunds() if r["order"] == order]

    def refused(self, status, function, *args):
        with self.assertRaises(ApiError) as e:
            function(*args)
        self.assertEqual(e.exception.status, status, e.exception)

    def test_a_chat_goes_on_at_the_other_copy(self):
        me = self.one.login("C-1001")
        self.assertTrue(me.say("Please refund NW-10482")["waiting_for_supervisor"])
        self.refused(409, self.on(self.two, me).say, "Hello?")
        request, = [r for r in self.two.approvals() if r["order"] == "NW-10482"]
        self.two.decide(request["id"], True)
        self.assertEqual(self.refunds("NW-10482"), [(349.0, "supervisor")])
        self.assertEqual(me.read()["messages"][-1], {"from": "nova", "text": "Refunded $349.00 for order NW-10482."})
        self.refused(404, self.one.decide, request["id"], True)

    def test_a_copy_dies_after_paying_and_the_other_one_answers(self):
        me, message = self.one.login("C-1003"), "Please refund NW-10490, but take your time"
        other = self.on(self.two, me)

        def say():
            with self.assertRaises(OSError):
                me.say(message)

        waiting = threading.Thread(target=say)
        waiting.start()
        while not self.refunds("NW-10490"):     # paid; now the model writes its answer, slowly
            time.sleep(0.05)
        compose("kill", "one")
        self.addCleanup(compose, "up", "--no-deps", "--wait", "one")
        waiting.join()
        self.refused(409, other.say, message)   # nobody knows yet that the other copy is dead
        start = time.monotonic()
        while time.monotonic() - start < 30:
            try:
                reply = other.say(message)["reply"]
                break
            except ApiError as e:
                self.assertEqual(e.status, 409)
                time.sleep(0.5)
        self.assertEqual(reply, "Refunded $159.00 for order NW-10490.")
        self.assertEqual([r["amount"] for r in self.two.refunds() if r["order"] == "NW-10490"], [159.0])
        self.assertEqual([m["from"] for m in other.read()["messages"]], ["customer", "nova"])

    def test_one_order_is_paid_once_however_many_ask_at_the_same_time(self):
        chats = [(self.one, self.two)[n % 2].login("C-1001") for n in range(12)]
        ready = threading.Barrier(len(chats))

        def ask(chat):
            ready.wait()
            return chat.say("Please refund NW-10377")["waiting_for_supervisor"]

        with ThreadPoolExecutor(len(chats)) as pool:
            waiting = list(pool.map(ask, chats))
        self.assertEqual(sorted(waiting), [False] + [True] * 11)
        self.assertEqual(self.refunds("NW-10377"), [(199.0, "assistant")])
        requests = [r for r in self.two.approvals() if r["order"] == "NW-10377"]
        self.assertEqual(len(requests), 11)
        self.assertTrue(all("already refunded" in r["against_policy"] for r in requests))

    def test_only_with_the_access_code(self):
        for nova in (self.one, self.two):
            for code in ("", "wrong", ENV["NOVA_ACCESS_SHA256"]):
                self.refused(401, Nova(nova.url, access_code=code).login)
            self.refused(401, Nova(nova.url, "wrong").approvals)

    def test_the_daily_limit_counts_the_messages_of_both_copies(self):
        # Pretend that it was a busy day.
        compose("exec", "-T", "one", "python", "-c", """
import boto3
from nova.database import today
boto3.client("dynamodb").update_item(TableName="nova-nova", Key={"pk": {"S": f"day#{today()}"}, "sk": {"S": "-"}},
    UpdateExpression="SET messages = :n", ExpressionAttributeValues={":n": {"N": "98"}})""")
        me = self.one.login("C-1002")
        me.say("How much does express shipping cost?")
        self.on(self.two, me).say("And how long does it take?")
        for nova in (self.one, self.two):
            self.refused(429, self.on(nova, me).say, "Thanks!")
        compose("exec", "-T", "one", "python", "-c", """
import boto3
from nova.database import today
boto3.client("dynamodb").delete_item(TableName="nova-nova", Key={"pk": {"S": f"day#{today()}"}, "sk": {"S": "-"}})""")


if __name__ == "__main__":
    unittest.main()
