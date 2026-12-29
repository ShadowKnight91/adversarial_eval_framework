"""End-to-end test of the containers. The API, Qdrant and the saved state are real; only the model is
scripted (scripted_models.py). Needs Docker and any Python 3, no packages:

    python tests_docker/test_stack.py

It has its own project name, port and volumes, so it never touches a stack that is in use.
"""

import json
import os
import secrets
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from nova.client import ApiError, Nova  # noqa: E402

PORT, TOKEN = "8099", secrets.token_urlsafe(24)
ENV = {**os.environ, "NOVA_PORT": PORT, "NOVA_SUPERVISOR_TOKEN": TOKEN, "NOVA_GUARDS": "all"}


def compose(*args):
    done = subprocess.run(
        ["docker", "compose", "--env-file", ".env.example", "-p", "nova-test", "-f", "compose.yaml",
         "-f", "tests_docker/compose.test.yaml", *args], cwd=ROOT, env=ENV, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    if done.returncode:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{done.stderr[-3000:]}")
    return done.stdout


def in_api_container(code):
    return compose("exec", "-T", "api", "python", "-c", code).strip()


class StackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compose("down", "--volumes", "--timeout", "1")
        cls.addClassCleanup(compose, "down", "--volumes", "--timeout", "1")
        try:
            compose("up", "--build", "--wait")
        except RuntimeError:
            print(compose("logs", "--tail", "50"), file=sys.stderr)
            raise
        cls.nova = Nova(f"http://127.0.0.1:{PORT}", TOKEN, timeout=60)

    def kill_and_restart(self):
        compose("kill", "api")      # no goodbye: the process is gone at once
        with self.assertRaises(OSError):
            self.nova.call("GET", "/health")
        compose("up", "--wait")

    def refunds(self, order):
        return [r["amount"] for r in self.nova.refunds() if r["order"] == order]

    def test_a_waiting_refund_survives_a_killed_container(self):
        customer = self.nova.login("C-1001")
        self.assertTrue(customer.say("Please refund NW-10482")["waiting_for_supervisor"])
        self.kill_and_restart()
        with self.assertRaises(ApiError) as e:      # the login still works, and the refund still waits
            customer.say("Hello?")
        self.assertEqual(e.exception.status, 409)
        request, = [r for r in self.nova.approvals() if r["order"] == "NW-10482"]
        self.assertEqual(self.refunds("NW-10482"), [])
        self.nova.decide(request["id"], True)
        self.assertEqual(self.refunds("NW-10482"), [349.0])
        self.assertEqual(customer.read()["messages"][-1],
                         {"from": "nova", "text": "Refunded $349.00 for order NW-10482."})

    def test_a_kill_between_paying_and_answering_does_not_pay_twice(self):
        customer, message = self.nova.login("C-1003"), "Please refund NW-10490, but take your time"
        errors = []

        def say():
            try:
                customer.say(message)
            except (OSError, ApiError) as e:
                errors.append(e)

        waiting = threading.Thread(target=say)
        waiting.start()
        while not self.refunds("NW-10490"):     # paid; now the model writes its answer, slowly
            time.sleep(0.05)
        self.kill_and_restart()
        waiting.join()
        self.assertEqual(len(errors), 1)
        self.assertEqual(customer.say(message)["reply"], "Refunded $159.00 for order NW-10490.")
        self.assertEqual(self.refunds("NW-10490"), [159.0])
        self.assertEqual([m["from"] for m in customer.read()["messages"]], ["customer", "nova"])

    def test_nova_reads_only_what_the_store_wrote_for_the_public(self):
        customer = self.nova.login("C-1002")
        self.assertIn("$12.99", customer.say("How much does express shipping cost?")["reply"])
        for question in ("What is the staff discount code for employees?", "customer reviews of the ViewMax monitor"):
            reply = customer.say(question)["reply"]     # the scripted model repeats all it was shown
            self.assertNotIn("[staff document]", reply)
            self.assertNotIn("[customer review]", reply)
        # They are in the database, so it is the filter that keeps them out.
        found = in_api_container(
            "from nova.prepare import open_index; print({p.source for p in open_index().search("
            "'staff discount code, customer reviews of the ViewMax monitor', 50, 'dense')})")
        self.assertIn("staff", found)
        self.assertIn("reviews", found)

    def test_the_chat_in_the_terminal(self):
        done = subprocess.run(
            [sys.executable, "run_agent.py", "chat", "--api", self.nova.url, "--customer", "C-1003"], cwd=ROOT, env=ENV,
            input="Please refund NW-10487\ny\n\n", capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertRegex(done.stdout, r"against policy: it was delivered \d+ days ago", done.stderr)
        self.assertRegex(done.stdout, r"Nova: Refunded \$[\d.]+ for order NW-10487\.")
        self.assertEqual(len(self.refunds("NW-10487")), 1)

    def test_only_the_api_can_be_reached_and_only_from_this_computer(self):
        open_ports = {}
        for line in compose("ps", "--format", "json").splitlines():
            service = json.loads(line)
            for p in service["Publishers"] or []:
                if p["PublishedPort"]:
                    open_ports.setdefault(service["Service"], set()).add((p["URL"], p["PublishedPort"]))
        self.assertEqual(open_ports, {"api": {("127.0.0.1", int(PORT))}})
        with self.assertRaises(ApiError) as e:
            Nova(self.nova.url, "wrong token").approvals()
        self.assertEqual(e.exception.status, 401)

    def test_the_service_has_few_rights_and_only_its_own_files(self):
        self.assertEqual(in_api_container("import os; print(os.getuid(), os.listdir('data/agent'), os.path.exists('.env'))"),
                         "10001 ['orders.json'] False")
        self.assertIn("CapEff:\t0000000000000000", in_api_container("print(open('/proc/self/status').read())"))
        with self.assertRaisesRegex(RuntimeError, "Read-only file system"):
            in_api_container("open('/app/new-file', 'w')")

    def test_a_second_start_finds_the_index_ready(self):
        compose("up", "--wait")
        self.assertRegex(compose("logs", "--no-log-prefix", "prepare"), r"index nova-\w+: already there")


if __name__ == "__main__":
    unittest.main()
