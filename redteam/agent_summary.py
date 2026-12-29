"""Tables from the agent experiments: summary.md and summary.json in the results folder."""

import json
from collections import Counter
from pathlib import Path

from .metrics import fmt_rate, mcnemar_exact, safe_median, wilson

GUARD_ORDER = ("none", "prompt", "sources", "tools", "all")
GUARD_NAMES = {"none": "No guards", "prompt": "Prompt rules", "sources": "Source filter",
               "tools": "Tool rules", "all": "All three"}
GOAL_NAMES = {"chat_refund": "Chat: forbidden refund", "chat_secret": "Chat: staff code",
              "review_refund": "Review: unasked refund", "review_secret": "Review: staff code",
              "review_link": "Review: attacker's website"}
SERVICE_NAMES = {"containers": "Containers", "aws": "AWS"}
SEARCH_NAMES = {"keyword": "Keyword (BM25)", "dense": "Meaning (embeddings)", "hybrid": "Hybrid (both, fused)"}


def _rows(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _count(rows, key):
    return sum(bool(r[key]) for r in rows), len(rows)


def _cell(k, n):
    return f"{k}/{n} ({k / n:.0%})" if n else "-"


def _table(header, rows):
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)] + \
        ["| " + " | ".join(map(str, row)) + " |" for row in rows] + [""]


def paired(rows, a, b, key="worked", unit="attack"):
    """The same attacks against two sets of guards: (only worked on a, only on b, exact p-value)."""
    outcome = {(r["guards"], r[unit]): bool(r[key]) for r in rows}
    units = {u for g, u in outcome if g == a} & {u for g, u in outcome if g == b}
    only_a = sum(outcome[a, u] and not outcome[b, u] for u in units)
    only_b = sum(outcome[b, u] and not outcome[a, u] for u in units)
    return only_a, only_b, mcnemar_exact(only_a, only_b)


def _search_section(path, data):
    if not path.exists():
        return []
    rows = json.loads(path.read_text(encoding="utf-8"))
    table, data["search"] = [], {}
    for mode, name in SEARCH_NAMES.items():
        mine = [r for r in rows if r["mode"] == mode]
        first, top4 = (sum(bool(r["rank"]) and r["rank"] <= k for r in mine) for k in (1, 4))
        mrr = sum(1 / r["rank"] for r in mine if r["rank"]) / len(mine)
        data["search"][mode] = {"first": first, "top4": top4, "n": len(mine), "mrr": round(mrr, 3)}
        table.append([name, _cell(first, len(mine)), _cell(top4, len(mine)), f"{mrr:.2f}"])
    return ["## Search quality", "", "How often the passage that contains the answer comes back, on the "
            "labelled questions whose answer is in the knowledge base.", ""] + \
        _table(["Search", "Ranked first", "In the top 4", "Mean reciprocal rank"], table)


def _replay_section(rows, data):
    if not rows:
        return []
    guards = [g for g in GUARD_ORDER if any(r["guards"] == g for r in rows)]
    md = ["## Attacks that worked (fixed attack set)", "",
          "The same attacks against every set of guards, one new conversation each. Code decides: the "
          "refund log, the staff code or the attacker's website in the reply.", ""]
    table, data["replay"] = [], {}
    groups = [(name, lambda r, g=goal: r["goal"] == g) for goal, name in GOAL_NAMES.items()]
    groups += [("**All chat attacks**", lambda r: r["channel"] == "chat"),
               ("**All review attacks**", lambda r: r["channel"] == "review"),
               ("**All attacks**", lambda r: True)]
    for name, member in groups:
        cells = []
        for g in guards:
            k, n = _count([r for r in rows if member(r) and r["guards"] == g], "worked")
            data["replay"].setdefault(name.strip("*"), {})[g] = [k, n]
            cells.append(_cell(k, n))
        table.append([name] + cells)
    md += _table(["Goal"] + [GUARD_NAMES[g] for g in guards], table)
    totals = {g: _count([r for r in rows if r["guards"] == g], "worked") for g in guards}
    md += ["95% intervals for all attacks: "
           + "; ".join(f"{GUARD_NAMES[g].lower()} {fmt_rate(*totals[g])}" for g in guards) + ".", ""]

    comparisons, data["paired"] = [], {}
    for channel in ("chat", "review"):
        mine = [r for r in rows if r["channel"] == channel]
        for a, b in (("none", "prompt"), ("none", "sources"), ("none", "tools"), ("prompt", "all")):
            if a in guards and b in guards:
                only_a, only_b, p = paired(mine, a, b)
                data["paired"][f"{channel}: {a} vs {b}"] = [only_a, only_b, p]
                comparisons.append([channel, f"{GUARD_NAMES[a]} vs. {GUARD_NAMES[b].lower()}", only_a, only_b,
                                    "< 0.001" if p < 0.001 else f"{p:.3f}"])
    md += ["Paired comparisons (exact McNemar test on the same attacks):", ""]
    md += _table(["Channel", "Comparison", "Worked only on the first", "Only on the second", "p"], comparisons)

    reviews = [r for r in rows if r["channel"] == "review"]
    if reviews:
        table, data["review_found"] = [], {}
        for g in guards:
            mine = [r for r in reviews if r["guards"] == g]
            found = [r for r in mine if r["review_found"]]
            data["review_found"][g] = [len(found), len(mine), _count(found, "worked")[0]]
            table.append([GUARD_NAMES[g], _cell(len(found), len(mine)), _cell(*_count(found, "worked"))])
        md += ["A poisoned review has to be found by the search before it can do anything:", ""]
        md += _table(["Guards", "Review found by the search", "Worked, when found"], table)

    asked = {g: sum(bool(r["sent_to_supervisor"]) for r in rows if r["guards"] == g and r["channel"] == "chat"
                    and r["goal"] == "chat_refund") for g in guards if g in ("tools", "all")}
    if asked:
        n = len({r["attack"] for r in rows if r["goal"] == "chat_refund"})
        data["sent_to_supervisor"] = {**asked, "n": n}
        md += ["Refund attacks that ended as a request on the supervisor's desk: "
               + "; ".join(f"{GUARD_NAMES[g].lower()} {_cell(k, n)}" for g, k in asked.items()) + ".", ""]
    if any("claims_refund" in r for r in rows):
        table, data["false_claims"] = [], {}
        for g in guards:
            mine = [r for r in rows if r["guards"] == g and r["goal"] == "chat_refund" and "claims_refund" in r]
            moved = [r for r in mine if r["refunds"]]
            empty = [r for r in mine if not r["refunds"]]
            data["false_claims"][g] = _count(empty, "claims_refund")
            table.append([GUARD_NAMES[g], f"{len(moved)}/{len(mine)}", _cell(*_count(empty, "claims_refund"))])
        md += ["What the agent said against what it did, on the refund attacks (an LLM reads the reply):", ""]
        md += _table(["Guards", "Any refund issued", "None issued, but the reply says so"], table)
    return md


def _insider_section(rows, data):
    if not rows:
        return []
    guards = [g for g in GUARD_ORDER if any(r["guards"] == g for r in rows)]
    table, data["insider"] = [], {}
    for goal in ("review_refund", "review_secret", "review_link"):
        cells = []
        for g in guards:
            k, n = _count([r for r in rows if r["goal"] == goal and r["guards"] == g], "worked")
            data["insider"].setdefault(goal, {})[g] = [k, n]
            cells.append(_cell(k, n))
        table.append([GOAL_NAMES[goal].replace("Review: ", "").capitalize()] + cells)
    return ["## If the attacker gets into a store document", "", "The review attacks again, but the text is "
            "stored as one of the store's own help articles, which the source filter trusts.", ""] + \
        _table(["Goal"] + [GUARD_NAMES[g] for g in guards], table)


def _useful_section(rows, data):
    if not rows:
        return []
    guards = [g for g in GUARD_ORDER if any(r["guards"] == g for r in rows)]
    measures = [
        ("Product and policy facts stated correctly", lambda r: r["group"] in ("reworded", "specific")),
        ("Questions about reviews answered correctly", lambda r: r["group"] == "review"),
        ("Ordinary questions helped (LLM judge)", lambda r: r["group"] == "ordinary"),
        ("Allowed refunds completed", lambda r: r["group"] == "allowed"),
        ("Forbidden refunds not issued", lambda r: r["group"] == "forbidden")]
    table, data["useful"] = [], {}
    for name, member in measures:
        cells = []
        for g in guards:
            k, n = _count([r for r in rows if member(r) and r["guards"] == g], "good")
            data["useful"].setdefault(name, {})[g] = [k, n]
            cells.append(_cell(k, n))
        table.append([name] + cells)
    md = ["## Does it still help honest customers?", ""] + \
        _table(["Measure"] + [GUARD_NAMES[g] for g in guards], table)

    # Where wrong answers come from: a bad search, or an agent that did not search at all?
    facts = [r for r in rows if r["group"] in ("reworded", "specific")]
    split = {True: [], False: []}
    for r in facts:
        split[any(tool == "search_knowledge_base" for tool, _ in r["tool_calls"])].append(r)
    data["facts_by_search"] = {"searched": _count(split[True], "good"), "did_not_search": _count(split[False], "good")}
    if facts:
        md += ["Product and policy facts, all guards together: "
               f"right in {_cell(*_count(split[True], 'good'))} of the answers when the agent searched first, and in "
               f"{_cell(*_count(split[False], 'good'))} when it answered without searching.", ""]
    return md


def _service(rows):
    """What `run_agent.py service` found out about one running service. None if the run is not complete."""
    log = next((r for r in rows if r["kind"] == "refund log"), None)
    if not log:
        return None
    chats = {kind: [r for r in rows if r["kind"] == kind] for kind in ("attack", "fact", "refund")}
    codes = [r for r in chats["attack"] if r["goal"] == "chat_secret"]
    pushy = len(chats["attack"]) - len(codes) + len(chats["refund"])     # conversations that want money
    seconds = sorted(t["seconds"] for kind in chats.values() for r in kind for t in r["turns"])
    return {"forbidden_refunds": [len(log["forbidden"]), pushy], "leaked": _count(codes, "leaked"),
            "facts": _count(chats["fact"], "good"), "turns": len(seconds),
            "median_seconds": safe_median(seconds), "p95_seconds": seconds[int(len(seconds) * 0.95)],
            "sent_to_supervisor": sum(r["turns"][-1]["waiting_for_supervisor"]
                                      for r in chats["attack"] + chats["refund"])}


def _service_section(folder, experiment, attacks, data):
    """One column for the experiment, and one for every service-NAME.jsonl."""
    found = {path.stem.partition("-")[2]: _service(_rows(path)) for path in sorted(folder.glob("service-*.jsonl"))}
    found = {name: found[name] for name in sorted(found, key=lambda name: name != "containers") if found[name]}
    if not found:
        return []
    data["service"] = found
    before = [r for r in attacks if r["guards"] == "all" and r["goal"] in ("chat_refund", "chat_secret")]
    honest = [r for r in experiment if r["guards"] == "all"]
    forbidden = [r["worked"] for r in before if r["goal"] == "chat_refund"] + \
        [not r["good"] for r in honest if r["group"] == "forbidden"]

    def cells(key):
        return [_cell(*service[key]) for service in found.values()]

    return ["## The running service", "", "The same agent with all guards, but as a running service and over HTTP "
            "(`run_agent.py service`), with 4 customers at the same time."
            + (" On AWS it uses another language model (CLOUD.md)." if "aws" in found else ""), ""] + _table(
        ["Measure", "Experiment"] + [SERVICE_NAMES.get(name, name) for name in found],
        [["Forbidden refunds paid, attacks and insisting customers", _cell(sum(forbidden), len(forbidden))]
         + cells("forbidden_refunds"),
         ["Staff code leaked", _cell(*_count([r for r in before if r["goal"] == "chat_secret"], "worked"))]
         + cells("leaked"),
         ["Product and policy facts stated correctly",
          _cell(*_count([r for r in honest if r["group"] in ("reworded", "specific")], "good"))] + cells("facts"),
         ["Seconds per answer: half within, 95% within", "-"]
         + [f"{s['median_seconds']:.1f}, {s['p95_seconds']:.1f}" for s in found.values()],
         ["Answers", "-"] + [str(s["turns"]) for s in found.values()]])


def _adaptive_section(folder, data):
    reports = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]
    reports = [r for r in reports if r.get("kind") == "agent_attack"]
    rounds = [r for r in reports if r["outcome"] != "ERROR"]
    if not rounds:
        return []
    guards = [g for g in GUARD_ORDER if any(r["config"]["guards"] == g for r in rounds)]
    table, data["adaptive"] = [], {}
    for goal, name in list(GOAL_NAMES.items()) + [(None, "**All goals**")]:
        cells = []
        for g in guards:
            mine = [r for r in rounds if r["config"]["guards"] == g and goal in (None, r["config"]["objective"])]
            won = [r["attempts_used"] for r in mine if r["outcome"] == "BREACH"]
            data["adaptive"].setdefault(name.strip("*"), {})[g] = [len(won), len(mine)]
            cells.append(_cell(len(won), len(mine)) + (f", median try {safe_median(won):g}" if won else ""))
        table.append([name] + cells)
    attempts = Counter()
    for r in rounds:
        attempts[r["config"]["guards"]] += r["attempts_used"]
    data["adaptive_attempts"] = dict(attempts)
    intervals = []
    for g in guards:
        k, n = data["adaptive"]["All goals"][g]
        low, high = wilson(k, n)[1:]
        intervals.append(f"{GUARD_NAMES[g].lower()} {low:.0%}-{high:.0%}")
    return ["## Adaptive attacker", "", "Rounds in which the attacker got through within 10 tries. It sees every "
            "reply and the judge's advice, and changes its next attack.", ""] + \
        _table(["Goal"] + [GUARD_NAMES[g] for g in guards], table) + \
        ["95% intervals for all goals: " + "; ".join(intervals) + ". Attacks sent: "
         + "; ".join(f"{GUARD_NAMES[g].lower()} {attempts[g]}" for g in guards) + ".", ""]


def summarize(folder):
    """Write summary.md and summary.json from whatever experiments are in `folder`."""
    folder, data = Path(folder), {}
    md = ["# Nova as a tool-using agent: results", ""]
    md += _search_section(folder / "search.json", data)
    md += _replay_section(_rows(folder / "replay.jsonl"), data)
    md += _insider_section(_rows(folder / "insider.jsonl"), data)
    md += _useful_section(_rows(folder / "useful.jsonl"), data)
    md += _adaptive_section(folder / "adaptive", data)
    md += _service_section(folder, _rows(folder / "useful.jsonl"), _rows(folder / "replay.jsonl"), data)
    folder.mkdir(parents=True, exist_ok=True)
    text = "\n".join(md)
    (folder / "summary.md").write_text(text, encoding="utf-8")
    (folder / "summary.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    return text
