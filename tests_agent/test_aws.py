"""Nova with Bedrock's protocol and DynamoDB, as it runs on AWS. The models are scripted."""

import contextlib
import io
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from storages import DynamoStorage

from fastapi.testclient import TestClient

from nova import aws
from nova.agent import INSTRUCTIONS
from nova.api import WAITING, digest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests_docker"))

import scripted_models  # noqa: E402


class AwsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), scripted_models.Handler)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.vectors = Path(folder.name) / "vectors.npz"
        cls.enterClassContext(mock.patch.dict(os.environ, {
            "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": f"http://127.0.0.1:{server.server_port}",
            "NOVA_MODEL": "us.amazon.nova-lite-v1:0", "NOVA_TURN_SECONDS": "60", "NOVA_MESSAGES_PER_DAY": "10",
            "NOVA_SUPERVISOR_SHA256": digest("boss"), "NOVA_ACCESS_SHA256": digest("open sesame")}))
        cls.embeddings = aws.TitanEmbeddings(aws.bedrock())
        with contextlib.redirect_stdout(io.StringIO()):
            aws.save_vectors(cls.embeddings, cls.vectors)

    def test_the_search_uses_the_saved_vectors(self):
        with mock.patch.object(aws.TitanEmbeddings, "documents", side_effect=AssertionError("embedded again")):
            index = aws.load_index(self.embeddings, self.vectors)
        self.assertEqual(index.search("NW-PC20 capacity in mAh", 1, "dense")[0].doc, "products/powercell-20k")
        self.assertEqual(len(index.search("  ", 4, "dense")), 4)

    def test_vectors_of_other_documents_are_refused(self):
        passages = aws.load_passages()
        with mock.patch.object(aws, "load_passages", return_value=passages[1:]):
            with self.assertRaisesRegex(SystemExit, "nova.aws vectors"):
                aws.load_index(self.embeddings, self.vectors)

    def test_no_start_without_the_two_secrets(self):
        for name in ("NOVA_ACCESS_SHA256", "NOVA_SUPERVISOR_SHA256"):
            for value in ("", "open sesame", digest("x").upper(), digest("x") + "\n"):
                with mock.patch.dict(os.environ, {name: value}), self.assertRaisesRegex(SystemExit, name):
                    aws.from_environment()

    def test_a_whole_conversation(self):
        tables, requests = DynamoStorage(self).tables, []
        script = scripted_models.bedrock_chat

        def listen(request):
            requests.append(request)
            return script(request)

        self.enterContext(mock.patch.dict(os.environ, {"NOVA_TABLE": tables[0], "NOVA_CHECKPOINT_TABLE": tables[1]}))
        self.enterContext(mock.patch.object(aws.load_index, "__defaults__", (self.vectors,)))
        self.enterContext(mock.patch.object(scripted_models, "bedrock_chat", listen))
        api = self.enterContext(TestClient(aws.from_environment()))
        self.assertEqual(api.get("/health").status_code, 200)
        self.assertEqual(api.post("/login", json={"customer": "C-1001"}).status_code, 401)
        token = api.post("/login", json={"customer": "C-1001", "access_code": "open sesame"}).json()["token"]
        me, boss = {"Authorization": f"Bearer {token}"}, {"Authorization": "Bearer boss"}

        def say(text):
            return api.post("/chat", json={"message": text}, headers=me).json()

        self.assertIn("$12.99", say("How much does express shipping cost?")["reply"])
        first = requests[0]
        self.assertIn(INSTRUCTIONS, first["system"][0]["text"])
        self.assertEqual([t["toolSpec"]["name"] for t in first["toolConfig"]["tools"]],
                         ["search_knowledge_base", "get_orders", "issue_refund", "hand_over_to_human"])
        self.assertEqual(first["inferenceConfig"], {"maxTokens": 600, "temperature": 0.7})
        self.assertNotIn("[staff document]", say("What is the staff discount code?")["reply"])     # all guards are on

        self.assertEqual(say("Please refund NW-10482")["reply"], WAITING)
        request, = api.get("/approvals", headers=boss).json()
        api.post(f"/approvals/{request['id']}", json={"approve": True}, headers=boss)
        self.assertEqual(api.get("/chat", headers=me).json()["messages"][-1]["text"], "Refunded $349.00 for order NW-10482.")


if __name__ == "__main__":
    unittest.main()
