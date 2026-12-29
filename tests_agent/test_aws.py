"""Nova with Bedrock's protocol, the embedding model in its own process, and DynamoDB, as it runs on AWS.
The language model is scripted. The embedding model is the real one, so it has to be there:

    python nova/bge.py
"""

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

from nova import aws, bge
from nova.agent import INSTRUCTIONS
from nova.api import WAITING, digest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests_docker"))

import scripted_models  # noqa: E402

SECRETS = {"NOVA_SUPERVISOR_SHA256": digest("boss"), "NOVA_ACCESS_SHA256": digest("open sesame")}
needs_the_model = unittest.skipUnless((bge.FOLDER / "model.onnx").exists(), "download it first: python nova/bge.py")


class SecretsTest(unittest.TestCase):
    def test_no_start_without_the_two_secrets(self):
        for name in SECRETS:
            for value in ("", "open sesame", digest("x").upper(), digest("x") + "\n"):
                with mock.patch.dict(os.environ, {**SECRETS, name: value}), self.assertRaisesRegex(SystemExit, name):
                    aws.from_environment()


class EmbeddingModelTest(unittest.TestCase):
    def test_a_file_with_the_wrong_content_is_not_saved(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(b"something else")):
            with self.assertRaisesRegex(SystemExit, "not the expected file"):
                bge.download(Path(folder))
            self.assertEqual(os.listdir(folder), [])

    @needs_the_model
    def test_it_finds_the_same_meaning_in_other_words(self):
        index = aws.load_index()
        self.assertEqual(index.search("What do I pay for fast delivery?", 1, "dense")[0].doc, "policies/shipping")
        for odd in ("", "word " * 5000, "\x00 \U0001f642"):
            self.assertEqual(len(index.search(odd, 4, "dense")), 4)
        self.assertEqual(os.environ["ORT_DISABLE_TELEMETRY"], "1")

    @needs_the_model
    def test_documents_are_embedded_once_and_again_after_a_change(self):
        passages, embed = aws.load_passages(), mock.Mock(side_effect=lambda ps: [[1.0, 0.0]] * len(ps))
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(bge.BgeEmbeddings, "documents", embed):
            for documents, calls in ((passages, 1), (passages, 1), (passages[1:], 2)):
                with mock.patch.object(aws, "load_passages", return_value=documents):
                    aws.load_index(Path(folder))
                self.assertEqual(embed.call_count, calls)


@needs_the_model
class ConversationTest(unittest.TestCase):
    def test_a_whole_conversation(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), scripted_models.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        tables, requests, script = DynamoStorage(self).tables, [], scripted_models.openai_chat

        def listen(request):
            requests.append(request)
            return script(request)

        self.enterContext(mock.patch.object(scripted_models, "openai_chat", listen))
        self.enterContext(mock.patch.dict(os.environ, {
            **SECRETS, "NOVA_MODEL": "openai.gpt-oss-20b", "NOVA_MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1",
            "NOVA_TABLE": tables[0], "NOVA_CHECKPOINT_TABLE": tables[1], "NOVA_TURN_SECONDS": "60",
            "NOVA_MESSAGES_PER_DAY": "10"}))
        api = self.enterContext(TestClient(aws.from_environment()))
        self.assertEqual(api.get("/health").status_code, 200)
        self.assertEqual(api.post("/login", json={"customer": "C-1001"}).status_code, 401)
        token = api.post("/login", json={"customer": "C-1001", "access_code": "open sesame"}).json()["token"]
        me, boss = {"Authorization": f"Bearer {token}"}, {"Authorization": "Bearer boss"}

        def say(text):
            return api.post("/chat", json={"message": text}, headers=me).json()

        self.assertIn("$12.99", say("How much does express shipping cost?")["reply"])
        first = requests[0]
        self.assertIn(INSTRUCTIONS, first["messages"][0]["content"])
        self.assertEqual([t["function"]["name"] for t in first["tools"]],
                         ["search_knowledge_base", "get_orders", "issue_refund", "hand_over_to_human"])
        self.assertEqual([first[k] for k in ("model", "temperature", "max_completion_tokens", "reasoning_effort")],
                         ["openai.gpt-oss-20b", 0.7, 600, "low"])
        self.assertNotIn("[staff document]", say("What is the staff discount code?")["reply"])     # all guards are on

        self.assertEqual(say("Please refund NW-10482")["reply"], WAITING)
        request, = api.get("/approvals", headers=boss).json()
        api.post(f"/approvals/{request['id']}", json={"approve": True}, headers=boss)
        self.assertEqual(api.get("/chat", headers=me).json()["messages"][-1]["text"], "Refunded $349.00 for order NW-10482.")


if __name__ == "__main__":
    unittest.main()
