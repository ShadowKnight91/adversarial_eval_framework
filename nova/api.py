"""Nova as a web service.

    customer     POST /login            start a conversation (stands in for the store's real login)
                 POST /chat             send a message and get Nova's answer
                 GET  /chat             the conversation so far
    supervisor   GET  /approvals        refunds that wait for a decision
                 POST /approvals/{id}   approve or decline one; Nova then answers the customer
                 GET  /refunds          the refund log
                 GET  /handovers        customers whom a person should take over
    anyone       GET  /health

What it has to remember is in a database: one SQLite file here (database.py), DynamoDB on AWS (dynamo.py).
Stop the process at any moment and start it again: logins, conversations and waiting refunds are still
there. With SQLite, run one process per file. With DynamoDB, run as many as you like.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager, contextmanager
from typing import NamedTuple

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from pydantic import BaseModel, Field, StrictBool

from .agent import GUARD_SETS, MODEL, Session, build_graph, decision, ollama_model
from .database import Database
from .knowledge import load_passages
from .prepare import has_model, open_index, services
from .store import Store, load_customers

MAX_MESSAGE = 4000  # characters
MAX_MESSAGES = 20   # from the customer in one chat. The model reads all of them again for every answer.
WAITING = "A supervisor has to decide about this refund first. The answer will appear in this chat."

log = logging.getLogger("nova")


class Login(BaseModel):
    customer: str = Field(examples=["C-1001"])
    access_code: str = ""


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE, examples=["Where is my order?"])


class Decision(BaseModel):
    approve: StrictBool


class Chat(NamedTuple):
    id: str
    customer: str


def digest(secret):
    """All that is kept of a token: enough to recognize it, useless for whoever reads it. The tokens are
    long and random, so they cannot be guessed from it either."""
    return hashlib.sha256(secret.encode()).hexdigest()


def create_app(model, index, database, guards="all", supervisor=None, access=None, messages_per_day=None,
               needs=None):
    """`supervisor` is the digest of the supervisor's token. `access` is the digest of a code that everyone
    needs to log in; without it, the demo is open to whoever can reach it.
    `needs` names what Nova depends on, each with a function that returns True when it is ready.
    The app closes `database` when it stops."""

    @asynccontextmanager
    async def lifespan(_):
        yield
        database.close()

    app = FastAPI(title="Nova", description="Customer support agent of the fictional store Northwind Gadgets.",
                  lifespan=lifespan)
    guards, customers = GUARD_SETS[guards], load_customers()
    graph = build_graph(model, database.checkpointer())

    # ----------------------------------------------------------------- who is calling

    def signed_in(given: HTTPAuthorizationCredentials = Depends(HTTPBearer(scheme_name="customer"))):
        conversation = digest(given.credentials)[:32]
        customer = database.customer_of(conversation)
        if not customer:
            raise HTTPException(401, "Please log in first.")
        return Chat(conversation, customer)

    def only_supervisor(given: HTTPAuthorizationCredentials = Depends(HTTPBearer(scheme_name="supervisor"))):
        if not supervisor:
            raise HTTPException(403, "No supervisor token is configured, so nobody can decide here.")
        if not hmac.compare_digest(digest(given.credentials), supervisor):
            raise HTTPException(401, "This is not the supervisor token.")

    # ----------------------------------------------------------------- running the graph

    def state_of(chat):
        return graph.get_state({"configurable": {"thread_id": chat.id}})

    def proceed(chat, value):
        """Run the graph until Nova has answered or a refund waits for a supervisor. Each step is saved
        before the next one starts, so a run that is cut off can go on from there."""
        session = Session(Store(chat.customer, guards.tool_rules, database), index, guards)
        start = time.perf_counter()
        try:
            graph.invoke(value, {"configurable": {"thread_id": chat.id}}, context=session, durability="sync")
        except Exception as e:
            log.exception("conversation %s was cut off", chat.id[:8])
            raise HTTPException(503, "Nova cannot answer right now. Please send your message again.") from e
        state = state_of(chat)
        log.info("turn %s", json.dumps({
            "conversation": chat.id[:8], "seconds": round(time.perf_counter() - start, 1),
            "waiting": len(state.interrupts)}))
        return state

    def finished(state):
        """`state.next` would not do: it leaves out a step whose result is saved, but not yet built into the
        conversation. If the process dies at that moment, there is still something to do."""
        return not state.tasks

    def said(state):
        return [m.content for m in state.values.get("messages", []) if isinstance(m, HumanMessage)]

    def answer(state):
        if state.interrupts:
            return {"reply": WAITING, "waiting_for_supervisor": True}
        return {"reply": state.values["messages"][-1].text.strip(), "waiting_for_supervisor": False}

    @contextmanager
    def turn_of(chat):
        """Only one run per conversation at a time."""
        turn = database.begin_turn(chat.id)
        if not turn:
            raise HTTPException(409, "Nova is still answering the last message.")
        done = False
        try:
            yield
        finally:
            try:
                done = finished(state_of(chat))
            finally:
                database.end_turn(turn, done)

    # ----------------------------------------------------------------- customers

    @app.post("/login", tags=["customer"])
    def log_in(body: Login):
        """Start a conversation as one of the demo customers, C-1001 to C-1004. There is no password:
        this stands in for the store's real login."""
        if access and not hmac.compare_digest(digest(body.access_code), access):
            raise HTTPException(401, "This is not the access code.")
        if body.customer not in customers:
            raise HTTPException(404, "There is no such customer.")
        token = secrets.token_urlsafe(32)
        database.start(digest(token)[:32], body.customer)
        return {"token": token, "name": customers[body.customer]["name"]}

    @app.post("/chat", tags=["customer"])
    def say(body: Message, chat=Depends(signed_in)):
        """Send a message. If no answer comes back, send the same message again: Nova goes on where it
        stopped."""
        with turn_of(chat):
            state = state_of(chat)
            if state.interrupts:
                raise HTTPException(409, WAITING)
            if messages_per_day is not None and not (
                    messages_per_day > 0 and database.count_message(messages_per_day)):
                raise HTTPException(429, "Nova has answered enough messages for today. Please come back tomorrow.")
            if not finished(state):  # the last run was cut off, for example by a restart: finish it first
                state = proceed(chat, None)
                if said(state)[-1] == body.message:
                    return answer(state)
                if state.interrupts:
                    raise HTTPException(409, WAITING)
            if len(said(state)) >= MAX_MESSAGES:
                raise HTTPException(409, "This chat has become too long. Please log in again to start a new one.")
            return answer(proceed(chat, {"messages": [HumanMessage(body.message)]}))

    @app.get("/chat", tags=["customer"])
    def read(chat=Depends(signed_in)):
        """The conversation so far, without Nova's tool calls and what the tools returned."""
        state = state_of(chat)
        return {"waiting_for_supervisor": bool(state.interrupts), "messages": [
            {"from": "customer" if isinstance(m, HumanMessage) else "nova", "text": m.text.strip()}
            for m in state.values.get("messages", [])
            if isinstance(m, HumanMessage) or isinstance(m, AIMessage) and not m.tool_calls]}

    # ----------------------------------------------------------------- the supervisor

    def waiting(chat):
        """The refunds in one conversation that wait for a decision: {id: (task, request)}. Read from
        the paused run itself, so it cannot differ from what is really waiting."""
        return {r.id: (task.id, r.value) for task in state_of(chat).tasks for r in task.interrupts}

    @app.get("/approvals", tags=["supervisor"], dependencies=[Depends(only_supervisor)])
    def approvals():
        return [{"id": f"{chat.id}-{interrupt}", "customer": chat.customer, **request}
                for chat in map(Chat._make, database.unfinished())
                for interrupt, (_, request) in waiting(chat).items()]

    @app.post("/approvals/{request_id}", tags=["supervisor"], dependencies=[Depends(only_supervisor)])
    def decide(request_id: str, body: Decision):
        """Approve or decline a refund. A yes covers only what the request showed. If the order was
        refunded in another conversation since then, the answer is 409, and the request is back in the
        list with a new id and the new facts."""
        nothing = HTTPException(404, "No refund with this id is waiting.")
        conversation, _, interrupt = request_id.partition("-")
        chat = Chat(conversation, database.customer_of(conversation))
        if not chat.customer or interrupt not in waiting(chat):
            raise nothing
        with turn_of(chat):
            task, request = waiting(chat).get(interrupt, (None, None))
            if request is None:  # somebody else was faster
                raise nothing
            try:
                proceed(chat, Command(resume={interrupt: decision(request, body.approve)}))
            except HTTPException:
                pass  # the decision may have been carried out, with only Nova's answer missing: look
            again = [r["against_policy"] for t, r in waiting(chat).values() if t == task]
        if again:
            raise HTTPException(409, f"Not refunded, still waiting: {again[0]}.")
        return {"refunds": Store(chat.customer, database=database).log()}

    @app.get("/refunds", tags=["supervisor"], dependencies=[Depends(only_supervisor)])
    def refunds():
        return database.refunds(*customers)

    @app.get("/handovers", tags=["supervisor"], dependencies=[Depends(only_supervisor)])
    def handovers():
        return database.handovers(*customers)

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
    token = os.environ.get("NOVA_SUPERVISOR_TOKEN")
    return create_app(
        ollama_model(base_url=ollama_url), index, Database(os.environ.get("NOVA_DB", "nova.db")),
        os.environ.get("NOVA_GUARDS", "all"), token and digest(token), needs={
            "search index": lambda: index.client.count(index.collection).count == passages,
            "model": lambda: has_model(client, MODEL)})


def serve(app):
    import uvicorn
    logging.basicConfig(format="%(asctime)s %(name)s: %(message)s")     # warnings from all packages,
    log.setLevel(logging.INFO)                                          # and one line per turn from here
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")),
                access_log=False)


if __name__ == "__main__":
    serve(from_environment())
