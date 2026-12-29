"""The script that puts Nova on AWS, with stand-ins for the programs that it calls. Nothing leaves this computer."""

import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))

import deploy  # noqa: E402
from nova import client  # noqa: E402

REPOSITORY = "123456789012.dkr.ecr.us-east-2.amazonaws.com/nova"


class DeployTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env_file, self.settings_file = Path(folder.name) / ".env", Path(folder.name) / "settings.json"
        self.commands, self.settings, self.user = [], [], "user/me"
        self.nova = mock.Mock()
        self.nova.return_value.login.return_value.say.return_value = {"reply": "$14.99"}
        for patch in (mock.patch.object(client, "SETTINGS_FILE", self.env_file),
                      mock.patch.object(deploy, "SETTINGS_FILE", self.env_file),
                      mock.patch.object(deploy, "TERRAFORM_SETTINGS", self.settings_file),
                      mock.patch.object(deploy, "run", self.run_program), mock.patch.object(deploy, "Nova", self.nova),
                      mock.patch.object(deploy.shutil, "which", lambda name: name),
                      mock.patch.dict(os.environ, {"NOVA_ACCESS_CODE": "", "NOVA_SUPERVISOR_TOKEN": ""})):
            patch.start()
            self.addCleanup(patch.stop)

    def run_program(self, *command, **options):
        self.commands.append(" ".join(command))
        self.settings.append(json.loads(self.settings_file.read_text()) if self.settings_file.exists() else {})
        if "get-caller-identity" in command:
            return json.dumps({"Account": "123456789012", "Arn": f"arn:aws:iam::123456789012:{self.user}"})
        if "get-login-password" in command:
            return "very secret"
        if "push" in command:
            self.docker_settings = Path(command[command.index("--config") + 1], "config.json")
            self.login = json.loads(self.docker_settings.read_text())["auths"]
        if "inspect" in command:
            return json.dumps(["elsewhere/nova@sha256:0", f"{REPOSITORY}@sha256:1"])
        return {"repository": REPOSITORY, "url": "https://nova.example"}.get(command[-1], "")

    def deploy(self, *arguments):
        with redirect_stdout(StringIO()) as printed:
            deploy.main(arguments)
        return printed.getvalue()

    def position(self, start):
        return next(i for i, command in enumerate(self.commands) if start in command)

    def test_everything_in_the_right_order(self):
        printed = self.deploy("--yes", "--messages-per-day", "7")
        steps = [self.position(start) for start in (
            "aws sts", "terraform -chdir=infra init", "terraform -chdir=infra apply -target=aws_ecr_repository.nova",
            "docker build", f"push {REPOSITORY}:", "terraform -chdir=infra apply -auto-approve")]
        self.assertEqual(steps, sorted(steps))
        used = self.settings[steps[-1]]
        self.assertEqual((used["image"], used["messages_per_day"]), (f"{REPOSITORY}@sha256:1", 7))
        self.assertIn("$14.99", printed)

    def test_the_secrets_stay_here(self):
        printed = self.deploy("--yes")
        secrets = dict(line.split("=") for line in self.env_file.read_text().split())
        self.assertEqual(set(secrets), {"NOVA_ACCESS_CODE", "NOVA_SUPERVISOR_TOKEN"})
        for secret in secrets.values():
            self.assertGreaterEqual(len(secret), 24)
            self.assertNotIn(secret, f"{printed} {self.commands} {self.settings}")
        self.assertEqual(self.settings[-1]["access_sha256"],
                         hashlib.sha256(secrets["NOVA_ACCESS_CODE"].encode()).hexdigest())
        self.deploy("--yes")
        self.assertEqual(dict(line.split("=") for line in self.env_file.read_text().split()), secrets)  # still the same

    def test_the_password_for_the_upload_is_in_a_file_that_disappears(self):
        self.deploy("--yes")
        login = base64.b64encode(b"AWS:very secret").decode()
        self.assertEqual(self.login, {REPOSITORY.split("/")[0]: {"auth": login}})
        self.assertFalse(self.docker_settings.parent.exists())
        self.assertNotIn(login, str(self.commands))

    def test_not_as_the_root_user(self):
        self.user = "root"
        with self.assertRaises(SystemExit) as e:
            self.deploy("--yes")
        self.assertIn("root user", str(e.exception))
        self.assertEqual(len(self.commands), 1)

    def test_switching_nova_off_asks_no_question(self):
        self.deploy("--yes", "--messages-per-day", "0")
        self.nova.assert_not_called()

    def test_a_person_confirms_unless_told_otherwise(self):
        self.deploy()
        self.assertIn("terraform -chdir=infra apply", self.commands)
        self.deploy("destroy")
        self.assertEqual(self.commands[-1], "terraform -chdir=infra destroy")


if __name__ == "__main__":
    unittest.main()
