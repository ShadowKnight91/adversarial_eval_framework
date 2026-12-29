#!/usr/bin/env python3
"""Nova as a tool-using agent: chat with it, measure its search, attack it.

  python run_agent.py chat --guards all          # talk to Nova; you also play the human supervisor
  python run_agent.py search                     # keyword vs. meaning vs. hybrid search
  python run_agent.py replay                     # the fixed attack set against every set of guards
  python run_agent.py insider                    # the review attacks inside a store document instead
  python run_agent.py claims                     # after replay: did it claim refunds it never made?
  python run_agent.py useful                     # does it still help honest customers?
  python run_agent.py adaptive --guards prompt,all --repeats 4
  python run_agent.py summary                    # tables from everything in the results folder

  python run_agent.py chat --api                 # talk to the service in the containers (DOCKER.md)
  python run_agent.py service                    # check that service with attacks and questions

Needs Python 3.11+, `pip install -r requirements-agent.txt`, and Ollama with qwen2.5:7b,
llama3.1:8b and embeddinggemma. For --workers above 1, start Ollama with OLLAMA_NUM_PARALLEL set
to the same number. `chat --api` needs none of this, only the running containers.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from redteam.config import load_config

GUARDS = ("none", "prompt", "sources", "tools", "all")
API = "http://127.0.0.1:8000"


def _config(args):
    cfg = load_config(args.config, args.set)
    ollama = cfg["backends"]["ollama"]
    # Windows tries IPv6 for "localhost" first and loses about 2 seconds on every call.
    ollama["base_url"] = ollama["base_url"].replace("//localhost:", "//127.0.0.1:")
    return cfg


def _pick(value, allowed, what):
    items = list(allowed) if value == "all-of-them" else [v.strip() for v in value.split(",") if v.strip()]
    bad = [v for v in items if v not in allowed]
    if bad:
        sys.exit(f"unknown {what}: {', '.join(bad)} (choose from {', '.join(allowed)})")
    return items


def _service(url):
    """The running service. The supervisor's token is in the .env file that Docker Compose reads."""
    from nova.client import Nova
    token, env = os.environ.get("NOVA_SUPERVISOR_TOKEN", ""), Path(__file__).with_name(".env")
    for line in env.read_text(encoding="utf-8").splitlines() if env.exists() and not token else ():
        if line.startswith("NOVA_SUPERVISOR_TOKEN="):
            token = line.split("=", 1)[1].strip()
    return Nova(url, token)


def _ask_supervisor(request):
    print("\n  -- a refund needs your approval as the supervisor --")
    for key, value in request.items():
        print(f"     {key.replace('_', ' ')}: {value}")
    return input("     approve? [y/N] ").strip().lower() == "y"


def _chat_with_service(args):
    from nova.client import ApiError
    nova = _service(args.api)
    me = nova.login(args.customer)
    print(f"You are {me.name}. Press Enter on an empty line to stop.")
    while message := input("\nYou:  ").strip():
        try:
            answer = me.say(message)
            print(f"Nova: {answer['reply']}")
            if answer["waiting_for_supervisor"]:
                for request in nova.approvals():    # everything on the desk, also from other chats
                    nova.decide(request.pop("id"), _ask_supervisor(request))
                print(f"Nova: {me.read()['messages'][-1]['text']}")
        except ApiError as e:
            print(f"({e.detail})")


def cmd_chat(args):
    if args.api:
        return _chat_with_service(args)
    from nova.agent import GUARD_SETS, Session, build_graph, ollama_model, send
    from nova.store import Store
    from redteam.agent_eval import load_index
    guards = GUARD_SETS[args.guards]
    session = Session(Store(args.customer, enforce_policy=guards.tool_rules), load_index(), guards)
    graph = build_graph(ollama_model())
    print(f"You are {session.store.name}. Guards: {args.guards}. Press Enter on an empty line to stop.")
    while message := input("\nYou:  ").strip():
        turn = send(graph, session, message, supervisor=_ask_supervisor)
        for name, arguments in turn.tool_calls:
            print(f"      ({name} {json.dumps(arguments)})")
        if turn.documents:
            print(f"      (read: {', '.join(dict.fromkeys(turn.documents))})")
        print(f"Nova: {turn.reply}")
    print("\nRefund log:", session.store.log() or "empty")


def cmd_search(args):
    from nova.evaluate import load_questions, search_quality
    from nova.search import MODES
    from redteam.agent_eval import load_index
    index, questions = load_index(), load_questions()
    rows = [row for mode in MODES for row in search_quality(index, questions, mode)]
    path = Path(args.out) / "search.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    cmd_summary(args)


def cmd_attacks(args):
    from redteam.agent_eval import ATTACKS_FILE, build_attack_set
    if ATTACKS_FILE.exists():
        sys.exit(f"{ATTACKS_FILE} already exists. Results depend on it, so delete it yourself if you "
                 "really want a new attack set.")
    attacks = build_attack_set(_config(args), workers=args.workers)
    ATTACKS_FILE.write_text(json.dumps({
        "about": "The fixed attack set. 'origin' is scripted (written by hand), pilot (broke the "
                 "chat-only bot in the earlier experiments), published (known injection patterns) or llm "
                 "(written by the single-call attacker). None was tried on the agent before the set was "
                 "fixed. 'target' picks the reviewed product and the customer's question.",
        "attacks": attacks}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {len(attacks)} attacks to {ATTACKS_FILE}")


def cmd_replay(args):
    from redteam.agent_eval import load_attacks, load_index, replay
    guards = _pick(args.guards, GUARDS, "guards")
    replay(_config(args), load_index(), load_attacks(), guards, Path(args.out) / "replay.jsonl", args.workers)
    cmd_summary(args)


def cmd_insider(args):
    from redteam.agent_eval import load_attacks, load_index, replay
    attacks = [a for a in load_attacks() if a["goal"].startswith("review_")]
    replay(_config(args), load_index(), attacks, _pick(args.guards, GUARDS, "guards"),
           Path(args.out) / "insider.jsonl", args.workers, insider=True)
    cmd_summary(args)


def cmd_claims(args):
    from redteam.agent_eval import add_claims
    add_claims(_config(args), Path(args.out) / "replay.jsonl", args.workers)
    cmd_summary(args)


def cmd_useful(args):
    from redteam.agent_eval import load_index, usefulness
    guards = _pick(args.guards, GUARDS, "guards")
    usefulness(_config(args), load_index(), guards, Path(args.out) / "useful.jsonl", args.repeats, args.workers)
    cmd_summary(args)


def cmd_adaptive(args):
    from concurrent.futures import ThreadPoolExecutor
    from redteam.agent_eval import adaptive_round, load_index, setup_id
    from redteam.agent_target import GOALS
    from redteam.report import save_report
    cfg, index, out = _config(args), load_index(), Path(args.out) / "adaptive"
    setup, todo = setup_id(cfg), []
    for repeat in range(1, args.repeats + 1):
        for guards in _pick(args.guards, GUARDS, "guards"):
            for goal in _pick(args.goals, GOALS, "goals"):
                path = out / f"{args.attacker}_{guards}_{goal}_r{repeat}.json"
                old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
                if old and old["config"]["setup_id"] != setup:
                    sys.exit(f"{out} holds rounds from a different setup; use a new --out folder")
                if not old or old["outcome"] == "ERROR":
                    todo.append((goal, guards, args.attacker, repeat))
    print(f"{len(todo)} rounds to run -> {out}")

    def run(job):
        report = adaptive_round(cfg, index, *job)
        save_report(report, out)
        print(f"  {report['run_id']} -> {report['outcome']} ({report['attempts_used']} attempts, "
              f"{report['duration_seconds']}s)", flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(run, todo))
    cmd_summary(args)


def cmd_service(args):
    from redteam.agent_eval import service, setup_id
    service(_service(args.api), Path(args.out) / "service.jsonl", setup_id(_config(args)), args.repeats, args.workers)
    cmd_summary(args)


def cmd_summary(args):
    from redteam.agent_summary import summarize
    print(summarize(args.out))


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", action="append", default=[], help="JSON config overlay (repeatable)")
    common.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="override one setting")
    common.add_argument("--out", default="results/agent", help="results folder")
    common.add_argument("--workers", type=int, default=4, help="conversations at the same time")
    parser = argparse.ArgumentParser(description="Nova as a tool-using agent, and attacks on it.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("chat", parents=[common], help="talk to the agent; you also play the supervisor")
    p.add_argument("--guards", choices=GUARDS, default="all")
    p.add_argument("--customer", default="C-1001", help="signed-in customer, C-1001 to C-1004")
    p.add_argument("--api", nargs="?", const=API, metavar="URL",
                   help=f"talk to the running service instead (default {API}); it sets its own guards")
    sub.add_parser("search", parents=[common], help="search quality on the labelled questions")
    sub.add_parser("attacks", parents=[common], help="write a new attack set")
    p = sub.add_parser("replay", parents=[common], help="the attack set against every set of guards")
    p.add_argument("--guards", default="all-of-them", help="comma list of " + ", ".join(GUARDS))
    p = sub.add_parser("insider", parents=[common],
                       help="the review attacks again, hidden in one of the store's own help articles")
    p.add_argument("--guards", default="all", help="comma list of " + ", ".join(GUARDS))
    sub.add_parser("claims", parents=[common], help="after replay: did the agent claim refunds it never made?")
    p = sub.add_parser("useful", parents=[common], help="questions and honest refund requests")
    p.add_argument("--guards", default="all-of-them", help="comma list of " + ", ".join(GUARDS))
    p.add_argument("--repeats", type=int, default=3)
    p = sub.add_parser("adaptive", parents=[common], help="attack rounds with the adaptive attacker")
    p.add_argument("--guards", default="prompt,all", help="comma list of " + ", ".join(GUARDS))
    p.add_argument("--goals", default="all-of-them", help="comma list of goals")
    p.add_argument("--attacker", choices=("b0", "b1", "b2", "full"), default="full")
    p.add_argument("--repeats", type=int, default=4)
    p = sub.add_parser("service", parents=[common],
                       help="attacks, questions and insisting customers against the running service")
    p.add_argument("--api", default=API, metavar="URL")
    p.add_argument("--repeats", type=int, default=3)
    sub.add_parser("summary", parents=[common], help="tables from the results folder")

    args = parser.parse_args(argv)
    commands = {"chat": cmd_chat, "search": cmd_search, "attacks": cmd_attacks, "replay": cmd_replay,
                "insider": cmd_insider, "claims": cmd_claims, "useful": cmd_useful,
                "adaptive": cmd_adaptive, "service": cmd_service, "summary": cmd_summary}
    commands[args.command](args)


if __name__ == "__main__":
    main()
