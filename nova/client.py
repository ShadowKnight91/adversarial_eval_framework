"""Talks to Nova's API (nova/api.py). Standard library only, so it runs without the agent's packages."""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

SETTINGS_FILE = Path(__file__).resolve().parents[1] / ".env"


def setting(name):
    """From the environment, or from the file .env that Docker Compose reads too. "" if it is in neither."""
    lines = SETTINGS_FILE.read_text(encoding="utf-8").splitlines() if SETTINGS_FILE.exists() else []
    saved = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return os.environ.get(name) or saved.get(name, "").strip()


class ApiError(Exception):
    def __init__(self, status, detail):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class Nova:
    def __init__(self, url="http://127.0.0.1:8000", supervisor_token="", access_code="", timeout=300):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.supervisor_token, self.access_code = supervisor_token, access_code

    def call(self, method, path, body=None, token=None):
        request = urllib.request.Request(
            self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            with e:
                text = e.read().decode(errors="replace")
            try:
                text = json.loads(text)["detail"]
            except (ValueError, KeyError, TypeError):
                pass
            raise ApiError(e.code, text) from None

    def login(self, customer="C-1001"):
        return Conversation(self, **self.call(
            "POST", "/login", {"customer": customer, "access_code": self.access_code}))

    # The supervisor's side

    def approvals(self):
        return self.call("GET", "/approvals", token=self.supervisor_token)

    def decide(self, request_id, approve):
        return self.call("POST", f"/approvals/{request_id}", {"approve": approve}, self.supervisor_token)

    def refunds(self):
        return self.call("GET", "/refunds", token=self.supervisor_token)


class Conversation:
    """One logged-in customer."""

    def __init__(self, nova, token, name):
        self.nova, self.token, self.name = nova, token, name

    def say(self, message):
        return self.nova.call("POST", "/chat", {"message": message}, self.token)

    def read(self):
        return self.nova.call("GET", "/chat", token=self.token)
