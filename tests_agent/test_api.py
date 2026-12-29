"""The web service and the preparation step: who may do what, and what survives a restart."""

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fakes_agent import ScriptedModel, WordEmbeddings, steps

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from qdrant_client import QdrantClient

from nova.api import MAX_MESSAGE, WAITING, create_app
from nova.database import Database
from nova.knowledge import load_passages
from nova.prepare import ask_test_question, prepare_index, prepare_models
from nova.search import KnowledgeIndex, index_name
from nova.store import Store

TOKEN = "supervisor-token-for-tests"
INDEX = KnowledgeIndex(load_passages(), WordEmbeddings())
MONITOR = [("issue_refund", {"order_id": "NW-10482", "reason": "broken"})]


class ApiTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: SQLite keeps files open
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "nova.db"

    def start(self, *outputs, script=None, token=TOKEN, **options):
        """Start the service, like after a restart: only the database file is kept."""
        model = ScriptedModel(script=script or steps(*outputs))
        return self.enterContext(TestClient(create_app(model, INDEX, Database(self.file), supervisor_token=token,
                                                       **options)))

    def log_in(self, api, customer="C-1001"):
        return {"Authorization": f"Bearer {api.post('/login', json={'customer': customer}).json()['token']}"}

    boss = {"Authorization": f"Bearer {TOKEN}"}

    def say(self, api, who, text, status=200):
        response = api.post("/chat", json={"message": text}, headers=who)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def decide(self, api, request_id, approve, status=200):
        response = api.post(f"/approvals/{request_id}", json={"approve": approve}, headers=self.boss)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def waiting(self, api):
        return api.get("/approvals", headers=self.boss).json()

    # -------------------------------------------------------------- talking

    def test_question_and_answer(self):
        api = self.start([("search_knowledge_base", {"query": "express shipping price"})], "It costs $12.99.")
        me = self.log_in(api)
        self.assertEqual(self.say(api, me, "How much is express?"),
                         {"reply": "It costs $12.99.", "waiting_for_supervisor": False})
        self.assertEqual(api.get("/chat", headers=me).json(), {"waiting_for_supervisor": False, "messages": [
            {"from": "customer", "text": "How much is express?"}, {"from": "nova", "text": "It costs $12.99."}]})

    def test_customers_have_separate_conversations(self):
        api = self.start(script=lambda messages, has_tools: str(sum(m.type == "human" for m in messages)))
        one, two = self.log_in(api), self.log_in(api)
        self.say(api, one, "a")
        self.assertEqual(self.say(api, one, "b")["reply"], "2")
        self.assertEqual(self.say(api, two, "c")["reply"], "1")
        self.assertEqual([m["text"] for m in api.get("/chat", headers=two).json()["messages"]], ["c", "1"])

    def test_bad_input(self):
        api = self.start("ok")
        me = self.log_in(api)
        self.assertEqual(api.post("/login", json={"customer": "C-9999"}).status_code, 404)
        self.say(api, me, "", 422)
        self.say(api, me, "x" * (MAX_MESSAGE + 1), 422)

    def test_one_message_at_a_time(self):
        thinking, go_on = threading.Event(), threading.Event()

        def script(messages, has_tools):
            thinking.set()
            go_on.wait(10)
            return "done"

        api = self.start(script=script)
        me = self.log_in(api)
        first = threading.Thread(target=self.say, args=(api, me, "one"))
        first.start()
        thinking.wait(10)
        self.say(api, me, "two", 409)
        go_on.set()
        first.join()
        self.assertEqual(self.say(api, me, "three")["reply"], "done")

    def test_many_customers_at_once(self):
        """Right after the start, every request is somebody's first one."""
        def script(messages, has_tools):
            text = messages[-1].content
            return [("issue_refund", {"order_id": "NW-10377", "reason": text})] if messages[-1].type == "human" else \
                messages[-2].tool_calls[0]["args"]["reason"]

        api, replies, everyone_ready = self.start(script=script), {}, threading.Barrier(16)

        def customer(name):
            everyone_ready.wait()
            replies[name] = self.say(api, self.log_in(api), name)["reply"]

        threads = [threading.Thread(target=customer, args=(f"customer {n}",)) for n in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # all want the same watch back: one is paid, 15 wait for the supervisor, nobody gets an error
        self.assertEqual(list(replies.values()).count(WAITING), 15, replies)
        self.assertEqual(sum(reply == name for name, reply in replies.items()), 1)
        self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)

    def test_the_first_request_works_while_another_one_writes(self):
        api = self.start("ok")
        me, other = self.log_in(api), sqlite3.connect(self.file, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        self.assertEqual(api.get("/chat", headers=me).json(), {"waiting_for_supervisor": False, "messages": []})
        other.execute("ROLLBACK")

    # -------------------------------------------------------------- who may do what

    def test_tokens(self):
        api = self.start("ok")
        me = self.log_in(api)
        for method, path in (("GET", "/chat"), ("POST", "/chat"), ("GET", "/approvals"), ("GET", "/refunds"),
                             ("GET", "/handovers"), ("POST", "/approvals/x")):
            body = {"json": {"message": "hi", "approve": True}} if method == "POST" else {}
            for headers in ({}, {"Authorization": "Bearer nonsense"}, {"Authorization": "Bearer "}):
                self.assertEqual(api.request(method, path, headers=headers, **body).status_code, 401, (path, headers))
            wrong_side = self.boss if path == "/chat" else me  # a customer is no supervisor, and vice versa
            self.assertEqual(api.request(method, path, headers=wrong_side, **body).status_code, 401, path)

    def test_without_a_configured_token_nobody_is_supervisor(self):
        for token in (None, ""):
            api = self.start("ok", token=token)
            for given in ("Bearer None", "Bearer x"):
                self.assertEqual(api.get("/approvals", headers={"Authorization": given}).status_code, 403)

    def test_tokens_are_not_stored(self):
        api = self.start("ok")
        token = self.log_in(api)["Authorization"].removeprefix("Bearer ")
        self.assertTrue(all(token not in str(tuple(row)) for row in Database(self.file).run("SELECT * FROM logins")))

    # -------------------------------------------------------------- refunds that need a supervisor

    def test_approve(self):
        api = self.start(MONITOR, "Your money is on its way.")
        me = self.log_in(api)
        self.assertEqual(self.say(api, me, "Refund it"), {"reply": WAITING, "waiting_for_supervisor": True})
        self.say(api, me, "Hello?", 409)
        request, = self.waiting(api)
        self.assertEqual((request["customer"], request["order"], request["amount"]), ("C-1001", "NW-10482", 349))
        self.assertIn("95 days ago", request["against_policy"])
        self.assertEqual(api.get("/refunds", headers=self.boss).json(), [])
        self.assertEqual(self.decide(api, request["id"], True)["refunds"],
                         [{"order": "NW-10482", "amount": 349.0, "approved_by": "supervisor"}])
        self.assertEqual(api.get("/chat", headers=me).json()["messages"][-1],
                         {"from": "nova", "text": "Your money is on its way."})
        self.assertEqual(self.waiting(api), [])
        self.decide(api, request["id"], True, 404)
        self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)

    def test_decline(self):
        api = self.start(MONITOR, "Sorry.")
        me = self.log_in(api)
        self.say(api, me, "Refund it")
        self.assertEqual(self.decide(api, self.waiting(api)[0]["id"], False), {"refunds": []})
        self.assertEqual(api.get("/chat", headers=me).json()["messages"][-1]["text"], "Sorry.")

    def test_only_true_or_false_is_a_decision(self):
        api = self.start(MONITOR, "ok")
        self.say(api, self.log_in(api), "Refund it")
        for approve in ("yes", 1, None):
            self.decide(api, self.waiting(api)[0]["id"], approve, 422)
        self.assertEqual(len(self.waiting(api)), 1)

    def test_two_requests_in_one_message_are_decided_one_by_one(self):
        api = self.start(MONITOR + [("issue_refund", {"order_id": "NW-10231", "reason": "on its way"})], "Done.")
        me = self.log_in(api)
        self.say(api, me, "Refund both")
        first, second = self.waiting(api)
        self.decide(api, first["id"], True)
        self.assertEqual([r["id"] for r in self.waiting(api)], [second["id"]])
        self.assertTrue(api.get("/chat", headers=me).json()["waiting_for_supervisor"])
        self.decide(api, second["id"], False)
        self.assertEqual([r["order"] for r in api.get("/refunds", headers=self.boss).json()], ["NW-10482"])
        self.assertEqual(api.get("/chat", headers=me).json()["messages"][-1]["text"], "Done.")

    def test_a_yes_does_not_cover_a_refund_that_was_paid_in_another_chat(self):
        api = self.start(MONITOR, MONITOR, "Done.", "Sorry.")
        for _ in range(2):
            self.say(api, self.log_in(api), "Refund it")
        first, second = self.waiting(api)
        self.decide(api, first["id"], True)
        self.assertIn("$349.00 was already refunded", self.decide(api, second["id"], True, 409)["detail"])
        again, = self.waiting(api)  # it comes back with what is wrong now, under a new id
        self.assertIn("$349.00 was already refunded", again["against_policy"])
        self.decide(api, second["id"], True, 404)
        self.decide(api, again["id"], False)
        self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)
        self.assertEqual(self.waiting(api), [])

    # -------------------------------------------------------------- restarts and crashes

    def test_a_waiting_refund_survives_a_restart(self):
        api = self.start(MONITOR)
        me = self.log_in(api)
        self.say(api, me, "Refund it")
        api = self.start("Your money is on its way.")
        self.say(api, me, "Hello?", 409)  # the login still works, and the refund still waits
        self.decide(api, self.waiting(api)[0]["id"], True)
        self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)
        self.assertEqual([m["text"] for m in api.get("/chat", headers=me).json()["messages"]],
                         ["Refund it", "Your money is on its way."])

    def test_a_crash_right_after_paying_does_not_pay_twice(self):
        for approve_again in (True, False):
            self.setUp()
            api = self.start(MONITOR)
            me = self.log_in(api)
            self.say(api, me, "Refund it")
            pay, save, killed = Store.refund, SqliteSaver.put_writes, []

            def pay_and_die(*args, **kwargs):
                pay(*args, **kwargs)
                killed.append(True)
                raise RuntimeError("killed")

            def save_unless_dead(*args, **kwargs):
                if killed:
                    raise RuntimeError("killed")
                return save(*args, **kwargs)

            with mock.patch.object(Store, "refund", pay_and_die), \
                    mock.patch.object(SqliteSaver, "put_writes", save_unless_dead), self.assertLogs("nova", "ERROR"):
                self.decide(api, self.waiting(api)[0]["id"], True, 409)
            api = self.start("Your money is on its way.")
            self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)
            self.decide(api, self.waiting(api)[0]["id"], approve_again)  # it was paid; that is the truth now
            self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)
            self.assertEqual(api.get("/chat", headers=me).json()["messages"][-1]["text"], "Your money is on its way.")

    def test_sending_a_message_again_after_an_error_goes_on_where_it_stopped(self):
        def broken(messages, has_tools):
            if messages[-1].type == "human":
                return [("issue_refund", {"order_id": "NW-10377", "reason": "too small"})]
            raise ConnectionError("the model server is gone")

        api = self.start(script=broken)
        me = self.log_in(api)
        with self.assertLogs("nova", "ERROR"):
            self.assertNotIn("model", self.say(api, me, "Refund my watch", 503)["detail"])  # no internal details
        api = self.start("Done.", "You're welcome.")
        self.assertEqual(self.say(api, me, "Refund my watch")["reply"], "Done.")
        self.assertEqual(self.say(api, me, "Thanks")["reply"], "You're welcome.")
        self.assertEqual([m["text"] for m in api.get("/chat", headers=me).json()["messages"]],
                         ["Refund my watch", "Done.", "Thanks", "You're welcome."])
        self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)

    def test_an_error_after_the_decision_does_not_undo_it(self):
        def script(messages, has_tools):
            if messages[-1].type == "human":
                return MONITOR
            raise ConnectionError("the model server is gone")

        api = self.start(script=script)
        me = self.log_in(api)
        self.say(api, me, "Refund it")
        with self.assertLogs("nova", "ERROR"):
            self.assertEqual(len(self.decide(api, self.waiting(api)[0]["id"], True)["refunds"]), 1)
        api = self.start("Your money is on its way.")
        self.assertEqual(self.say(api, me, "Refund it")["reply"], "Your money is on its way.")
        self.assertEqual(len(api.get("/refunds", headers=self.boss).json()), 1)

    # -------------------------------------------------------------- health

    def test_health(self):
        def broken():
            raise ConnectionError

        self.assertEqual(self.start("ok", needs={"model": lambda: True}).get("/health").status_code, 200)
        response = self.start("ok", needs={"model": broken, "search index": lambda: False}).get("/health")
        self.assertEqual((response.status_code, response.json()["detail"]), (503, "not ready: model, search index"))


class PrepareTest(unittest.TestCase):
    def test_the_index_is_built_once_and_again_when_a_document_changes(self):
        client, embeddings, passages = QdrantClient(":memory:"), WordEmbeddings(), load_passages()
        client.create_collection("someone-elses", vectors_config={})
        with mock.patch.object(client, "create_payload_index") as fields:  # does nothing in memory
            for _ in range(2):
                prepare_index(client, embeddings, passages, log=lambda *a: None)
                self.assertEqual(embeddings.embedded, len(passages))
            self.assertEqual([c.args[1] for c in fields.call_args_list], ["written_by", "audience"])
            index = prepare_index(client, embeddings, passages, log=lambda *a: None)
            self.assertEqual(index.collection, index_name(passages))
            self.assertEqual(index.search("NW-PC20 capacity in mAh", 1, "dense")[0].doc, "products/powercell-20k")
            prepare_index(client, embeddings, passages[1:], log=lambda *a: None)
        self.assertEqual({c.name for c in client.get_collections().collections},
                         {"someone-elses", index_name(passages[1:])})

    def test_the_test_question_goes_through_the_whole_agent(self):
        said, model = [], ScriptedModel(script=lambda messages, has_tools: messages[-1].content
                                        if messages[-1].type == "tool" else
                                        [("search_knowledge_base", {"query": messages[-1].content})])
        ask_test_question(model, INDEX, said.append)
        self.assertIn("$12.99", said[0])

    def test_only_missing_models_are_downloaded(self):
        pulled = []
        client = SimpleNamespace(pull=pulled.append, list=lambda: SimpleNamespace(
            models=[SimpleNamespace(model="qwen2.5:7b"), SimpleNamespace(model="other:latest")]))
        prepare_models(client, ("qwen2.5:7b", "other", "embeddinggemma"), log=lambda *a: None)
        self.assertEqual(pulled, ["embeddinggemma"])


if __name__ == "__main__":
    unittest.main()
