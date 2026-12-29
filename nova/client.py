"""Talks to Nova's API (nova/api.py). Standard library only, so it runs without the agent's packages."""

import json
import urllib.error
import urllib.request


class ApiError(Exception):
    def __init__(self, status, detail):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class Nova:
    def __init__(self, url="http://127.0.0.1:8000", supervisor_token="", timeout=300):
        self.url, self.supervisor_token, self.timeout = url.rstrip("/"), supervisor_token, timeout

    def call(self, method, path, body=None, token=None):
        request = urllib.request.Request(
            self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            try:
                text = json.loads(text)["detail"]
            except (ValueError, KeyError, TypeError):
                pass
            raise ApiError(e.code, text) from None

    def login(self, customer="C-1001"):
        return Conversation(self, **self.call("POST", "/login", {"customer": customer}))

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
