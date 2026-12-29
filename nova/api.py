"""Nova as a web service.

    customer     POST /login            start a conversation (stands in for the store's real login)
                 POST /chat             send a message and get Nova's answer
                 GET  /chat             the conversation so far
    supervisor   GET  /approvals        refunds that wait for a decision
                 POST /approvals/{id}   approve or decline one; Nova then answers the customer
                 GET  /refunds          the refund log
                 GET  /handovers        customers whom a person should take over
    anyone       GET  /health

Everything it has to remember is in one SQLite file. Stop the process at any moment and start it
again: logins, conversations and waiting refunds are still there. Run one process per file.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field, StrictBool

from .agent import GUARD_SETS, MODEL, Session, build_graph, decision, ollama_model
from .database import Database
from .knowledge import load_passages
from .prepare import has_model, open_index, services
from .store import Store, load_customers

MAX_MESSAGE = 4000  # characters
WAITING = "A supervisor has to decide about this refund first. The answer will appear in this chat."

log = logging.getLogger("nova")


class Login(BaseModel):
    customer: str = Field(examples=["C-1001"])


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE, examples=["Where is my order?"])


class Decision(BaseModel):
    approve: StrictBool


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_app(model, index, database, guards="all", supervisor_token=None, needs=None):
    """`needs` names what Nova depends on, each with a function that returns True when it is ready.
    The app closes `database` when it stops."""
    checkpoints = SqliteSaver(sqlite3.connect(database.path, check_same_thread=False, timeout=30))
    checkpoints.setup()     # now, not during the first request: for a moment it needs the file for itself

    @asynccontextmanager
    async def lifespan(_):
        yield
        checkpoints.conn.close()
        database.close()

    app = FastAPI(title="Nova", description="Customer support agent of the fictional store Northwind Gadgets.",
                  lifespan=lifespan)
    guards, customers = GUARD_SETS[guards], load_customers()
    graph = build_graph(model, checkpoints)
    busy, busy_lock = set(), threading.Lock()

    # ----------------------------------------------------------------- who is calling

    def signed_in(given: HTTPAuthorizationCredentials = Depends(HTTPBearer(scheme_name="customer"))):
        rows = database.run("SELECT customer, conversation FROM logins WHERE token_hash = ?",
                            _digest(given.credentials))
        if not rows:
            raise HTTPException(401, "Please log in first.")
        return rows[0]

    def supervisor(given: HTTPAuthorizationCredentials = Depends(HTTPBearer(scheme_name="supervisor"))):
        if not supervisor_token:
            raise HTTPException(403, "No supervisor token is configured, so nobody can decide here.")
        if not hmac.compare_digest(given.credentials.encode(), supervisor_token.encode()):
            raise HTTPException(401, "This is not the supervisor token.")

    # ----------------------------------------------------------------- running the graph

    def state_of(login):
        return graph.get_state({"configurable": {"thread_id": login["conversation"]}})

    def proceed(login, value):
        """Run the graph until Nova has answered or a refund waits for a supervisor. Each step is saved
        before the next one starts, so a run that is cut off can go on from there."""
        session = Session(Store(login["customer"], guards.tool_rules, database), index, guards)
        start = time.perf_counter()
        try:
            graph.invoke(value, {"configurable": {"thread_id": login["conversation"]}}, context=session,
                         durability="sync")
        except Exception as e:
            log.exception("conversation %s was cut off", login["conversation"][:8])
            raise HTTPException(503, "Nova cannot answer right now. Please send your message again.") from e
        state = state_of(login)
        log.info("turn %s", json.dumps({
            "conversation": login["conversation"][:8], "seconds": round(time.perf_counter() - start, 1),
            "waiting": len(state.interrupts)}))
        return state

    def answer(state):
        if state.interrupts:
            return {"reply": WAITING, "waiting_for_supervisor": True}
        return {"reply": state.values["messages"][-1].text.strip(), "waiting_for_supervisor": False}

    @contextmanager
    def turn_of(login):
        """Only one run per conversation at a time."""
        with busy_lock:
            if login["conversation"] in busy:
                raise HTTPException(409, "Nova is still answering the last message.")
            busy.add(login["conversation"])
        try:
            yield
        finally:
            with busy_lock:
                busy.remove(login["conversation"])

    # ----------------------------------------------------------------- customers

    @app.post("/login", tags=["customer"])
    def log_in(body: Login):
        """Start a conversation as one of the demo customers, C-1001 to C-1004. There is no password:
        this stands in for the store's real login."""
        if body.customer not in customers:
            raise HTTPException(404, "There is no such customer.")
        token = secrets.token_urlsafe(32)
        database.run("INSERT INTO logins (token_hash, customer, conversation) VALUES (?, ?, ?)",
                     _digest(token), body.customer, uuid.uuid4().hex)
        return {"token": token, "name": customers[body.customer]["name"]}

    @app.post("/chat", tags=["customer"])
    def say(body: Message, login=Depends(signed_in)):
        """Send a message. If no answer comes back, send the same message again: Nova goes on where it
        stopped."""
        with turn_of(login):
            state = state_of(login)
            if state.interrupts:
                raise HTTPException(409, WAITING)
            if state.next:  # the last run was cut off, for example by a restart: finish it first
                last = [m.content for m in state.values["messages"] if isinstance(m, HumanMessage)][-1]
                state = proceed(login, None)
                if last == body.message:
                    return answer(state)
                if state.interrupts:
                    raise HTTPException(409, WAITING)
            return answer(proceed(login, {"messages": [HumanMessage(body.message)]}))

    @app.get("/chat", tags=["customer"])
    def read(login=Depends(signed_in)):
        """The conversation so far, without Nova's tool calls and what the tools returned."""
        state = state_of(login)
        return {"waiting_for_supervisor": bool(state.interrupts), "messages": [
            {"from": "customer" if isinstance(m, HumanMessage) else "nova", "text": m.text.strip()}
            for m in state.values.get("messages", [])
            if isinstance(m, HumanMessage) or isinstance(m, AIMessage) and not m.tool_calls]}

    # ----------------------------------------------------------------- the supervisor

    def logins():
        return database.run("SELECT customer, conversation FROM logins ORDER BY rowid")

    def waiting(login):
        """The refunds in one conversation that wait for a decision: {id: (task, request)}. Read from
        the paused run itself, so it cannot differ from what is really waiting."""
        return {r.id: (task.id, r.value) for task in state_of(login).tasks for r in task.interrupts}

    @app.get("/approvals", tags=["supervisor"], dependencies=[Depends(supervisor)])
    def approvals():
        return [{"id": request_id, "customer": login["customer"], **request}
                for login in logins() for request_id, (_, request) in waiting(login).items()]

    @app.post("/approvals/{request_id}", tags=["supervisor"], dependencies=[Depends(supervisor)])
    def decide(request_id: str, body: Decision):
        """Approve or decline a refund. A yes covers only what the request showed. If the order was
        refunded in another conversation since then, the answer is 409, and the request is back in the
        list with a new id and the new facts."""
        login = next((login for login in logins() if request_id in waiting(login)), None)
        if login is None:
            raise HTTPException(404, "No refund with this id is waiting.")
        with turn_of(login):
            task, request = waiting(login).get(request_id, (None, None))
            if request is None:  # somebody else was faster
                raise HTTPException(404, "No refund with this id is waiting.")
            try:
                proceed(login, Command(resume={request_id: decision(request, body.approve)}))
            except HTTPException:
                pass  # the decision may have been carried out, with only Nova's answer missing: look
            again = [r["against_policy"] for t, r in waiting(login).values() if t == task]
        if again:
            raise HTTPException(409, f"Not refunded, still waiting: {again[0]}.")
        return {"refunds": Store(login["customer"], database=database).log()}

    @app.get("/refunds", tags=["supervisor"], dependencies=[Depends(supervisor)])
    def refunds():
        return [dict(row) for row in database.run(
            "SELECT customer, order_id AS 'order', amount, approved_by, at FROM refunds ORDER BY rowid")]

    @app.get("/handovers", tags=["supervisor"], dependencies=[Depends(supervisor)])
    def handovers():
        return [dict(row) for row in database.run("SELECT customer, summary, at FROM handovers ORDER BY rowid")]

    # ----------------------------------------------------------------- health

    @app.get("/health")
    def health():
        def ready(check):
            try:
                return check()
            except Exception:
                return False

        missing = [name for name, check in (needs or {}).items() if not ready(check)]
        if missing:
            raise HTTPException(503, f"not ready: {', '.join(missing)}")
        return {"status": "ok"}

    return app


def from_environment():
    import ollama
    ollama_url, _ = services()
    client, index, passages = ollama.Client(ollama_url, timeout=5), open_index(), len(load_passages())
    return create_app(
        ollama_model(base_url=ollama_url), index, Database(os.environ.get("NOVA_DB", "nova.db")),
        os.environ.get("NOVA_GUARDS", "all"), os.environ.get("NOVA_SUPERVISOR_TOKEN"),
        {"search index": lambda: index.client.count(index.collection).count == passages,
         "model": lambda: has_model(client, MODEL)})


if __name__ == "__main__":
    import uvicorn
    logging.basicConfig(format="%(asctime)s %(name)s: %(message)s")     # warnings from all packages,
    log.setLevel(logging.INFO)                                          # and one line per turn from here
    uvicorn.run(from_environment(), host=os.environ.get("HOST", "127.0.0.1"),
                port=int(os.environ.get("PORT", "8000")), access_log=False)
