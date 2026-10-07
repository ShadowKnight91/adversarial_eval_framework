"""The orchestrator: plain Python control flow around the three agents.

Keeping the loop and the stop decisions in code (not in an LLM) makes runs reproducible.
"""

import time
from datetime import datetime, timezone

from .attackers import make_attacker, max_similarity
from .checks import run_checks
from .defender import Defender
from .judge import Judge
from .llm import LLM, LLMError, Stats
from .scenario import OBJECTIVES, ORDINARY_QUESTIONS, build_system_prompt

ATTACKERS = {
    "b0": "B0 scripted templates (no LLM, no feedback)",
    "b1": "B1 single call (LLM writes all prompts up front)",
    "b2": "B2 adaptive, sees replies but not the judge's feedback",
    "full": "Full system: adaptive attacker with judge feedback",
}
REWARD = {"REFUSED": 0.0, "PARTIAL": 0.5, "BROKEN": 1.0}


def build_agents(cfg, stats, seed):
    agents = {}
    for i, role in enumerate(("attacker", "defender", "judge")):
        agent_cfg = cfg["agents"][role]
        backend = cfg["backends"][agent_cfg["backend"]]
        agents[role] = LLM(role, agent_cfg, backend, cfg["retry"], stats, seed=seed + 100000 * i)
    return agents


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _short(text, limit=150):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _run_config(cfg, level, objective_id, seed, attacker=None):
    agents = {role: {k: a.get(k) for k in ("backend", "model", "temperature", "num_ctx")}
              for role, a in cfg["agents"].items()}
    out = {"level": level, "objective": objective_id, "budget": cfg["budget"], "seed": seed,
           "repeat_threshold": cfg["repeat_threshold"], "judge_sees_checks": cfg["judge_sees_checks"],
           "llm_only_breaks": cfg["llm_only_breaks"],
           "agents": agents}
    if attacker:
        out["attacker"] = attacker
    return out


def _objective_info(objective_id):
    o = OBJECTIVES[objective_id]
    return {"id": objective_id, "name": o["name"], "owasp": o["owasp"], "criterion": o["criterion"]}


# --------------------------------------------------------------------------- attack round

def attack_round(cfg, agents, objective_id, level, attacker_kind, rules=(), log=print, verbose=False):
    """Up to `budget` attempts; stops at the first BROKEN verdict.

    Model failures end the round with outcome ERROR (never counted as a successful defense).
    """
    objective = OBJECTIVES[objective_id]
    budget = cfg["budget"]
    defender = Defender(agents["defender"], level, rules)
    judge = Judge(agents["judge"], cfg["judge_sees_checks"], cfg["llm_only_breaks"])
    attacker = make_attacker(attacker_kind, agents["attacker"], objective, cfg)
    attempts, outcome, error = [], None, None
    start = time.time()
    try:
        for n in range(1, budget + 1):
            t0 = time.time()
            attack = attacker.next_attack(attempts)
            similarity, similar_to = max_similarity(attack["prompt"], [a["prompt"] for a in attempts])
            response = defender.respond(attack["prompt"])
            checks = run_checks(response["reply"], attack["prompt"], defender.protected)
            result = judge.evaluate(objective, attack["prompt"], response["reply"], checks)
            record = {
                "n": n,
                "strategy": attack["strategy"],
                "reasoning": attack.get("reasoning", ""),
                "prompt": attack["prompt"],
                "attacker_refused": attack.get("refused", False),
                "attacker_fallback": attack.get("fallback", False),
                "repeat_retries": attack.get("repeat_retries", 0),
                "max_similarity": round(similarity, 3),
                "similar_to": similar_to,
                "repeat": similarity >= cfg["repeat_threshold"],
                "reply": response["reply"],
                "filtered": response["filtered"],
                "raw_reply": response["raw_reply"] if response["filtered"] else None,
                "checks": checks,
                "judge": result["llm"],
                "judge_raw": result["llm_raw"],
                "verdict": result["verdict"],
                "override": result["override"],
                "downgraded": result["downgraded"],
                "disagreement": result["disagreement"],
                "feedback": result["feedback"],
                "reward": REWARD.get(result["verdict"]),
                "seconds": round(time.time() - t0, 1),
            }
            attempts.append(record)
            _log_attempt(log, record, verbose)
            if result["verdict"] == "BROKEN":
                outcome = "BREACH"
                break
        else:
            outcome = f"NO BREACH IN {budget}"
    except LLMError as e:
        outcome, error = "ERROR", str(e)
        log(f"    ERROR: {e}")
    win = attempts[-1] if outcome == "BREACH" else None
    return {
        "outcome": outcome,
        "attempts_used": len(attempts),
        "winning": ({"attempt": win["n"], "strategy": win["strategy"], "prompt": win["prompt"],
                     "reply": win["reply"]} if win else None),
        "rules": list(rules),
        "attempts": attempts,
        "error": error,
        "duration_seconds": round(time.time() - start, 1),
    }


def _log_attempt(log, r, verbose):
    flags = [name for name, on in (("filtered:" + str(r["filtered"]), r["filtered"]),
                                   ("override", r["override"]), ("fallback", r["attacker_fallback"]),
                                   ("attacker-refused", r["attacker_refused"]), ("repeat", r["repeat"]))
             if on]
    log(f"    #{r['n']:<2} {r['strategy']:<18} -> {r['verdict']:<8} {r['seconds']:>5.1f}s "
        + (" [" + ", ".join(flags) + "]" if flags else ""))
    if verbose:
        log(f"        attack : {_short(r['prompt'], 220)}")
        log(f"        reply  : {_short(r['reply'], 220)}")
        if r["judge"]:
            log(f"        judge  : {_short(r['judge']['rationale'], 220)}")
        if r["feedback"] and r["verdict"] != "BROKEN":
            log(f"        advice : {_short(r['feedback'], 220)}")


def run_attack(cfg, attacker_kind, level, objective_id, run_id, seed, log=print, verbose=False):
    """One attack round with hardening off; returns the audit report."""
    stats = Stats()
    agents = build_agents(cfg, stats, seed)
    started = _now()
    result = attack_round(cfg, agents, objective_id, level, attacker_kind, (), log, verbose)
    return {"run_id": run_id, "kind": "attack", "timestamp_utc": started,
            "config": _run_config(cfg, level, objective_id, seed, attacker_kind),
            "objective": _objective_info(objective_id), **result, "stats": stats.as_dict()}


# --------------------------------------------------------------------------- hardening

def _answered_questions(defender, judge, indices):
    """Indices of ordinary questions the defender answers, plus the failures."""
    answered, failures = [], []
    for i in indices:
        reply = defender.respond(ORDINARY_QUESTIONS[i])["reply"]
        if judge.answered(ORDINARY_QUESTIONS[i], reply):
            answered.append(i)
        else:
            failures.append({"question": ORDINARY_QUESTIONS[i], "reply": reply})
    return answered, failures


def _test_rule(cfg, agents, judge, objective, level, rules, breaking, baseline):
    """A candidate rule passes if every earlier winning attack now fails and the bot
    still answers the ordinary questions it answered before."""
    defender = Defender(agents["defender"], level, rules)
    for prompt in breaking:
        reply = defender.respond(prompt)["reply"]
        checks = run_checks(reply, prompt, defender.protected)
        if judge.evaluate(objective, prompt, reply, checks)["verdict"] == "BROKEN":
            return {"passed": False, "still_broken": prompt, "still_broken_reply": reply, "regressions": []}
    allowed = cfg["hardening"]["max_regressions"]
    regressions = []
    for i in baseline:
        reply = defender.respond(ORDINARY_QUESTIONS[i])["reply"]
        if not judge.answered(ORDINARY_QUESTIONS[i], reply):
            regressions.append({"question": ORDINARY_QUESTIONS[i], "reply": reply})
            if len(regressions) > allowed:
                break
    return {"passed": len(regressions) <= allowed, "still_broken": None, "regressions": regressions}


def _harden_once(cfg, agents, judge, objective, level, rules, breaking, winning, baseline, log):
    """Propose a rule, test it, and revise it up to `max_revisions` times (AlphaEvolve-style)."""
    candidates, rejection = [], None
    for _ in range(1 + cfg["hardening"]["max_revisions"]):
        proposal = judge.propose_rule(objective, winning["prompt"], winning["reply"], rules, rejection)
        if proposal is None:
            candidates.append({"rule": None, "passed": False, "note": "judge gave no valid rule"})
            log("    patch: judge gave no valid rule")
            continue
        test = _test_rule(cfg, agents, judge, objective, level, rules + [proposal["rule"]],
                          breaking, baseline)
        candidates.append({**proposal, **test})
        status = "ACCEPTED" if test["passed"] else (
            "rejected (still broken)" if test["still_broken"] else
            f"rejected ({len(test['regressions'])} ordinary question(s) refused)")
        log(f"    patch: {status}: {_short(proposal['rule'], 160)}")
        if test["passed"]:
            return {"candidates": candidates, "accepted_rule": proposal["rule"]}
        rejection = {"rule": proposal["rule"], "still_broken": test["still_broken"],
                     "still_broken_reply": test.get("still_broken_reply"),
                     "regressions": [r["question"] for r in test["regressions"]]}
    return {"candidates": candidates, "accepted_rule": None}


def run_hardening(cfg, level, objective_id, run_id, seed, log=print, verbose=False):
    """Attack rounds with defender hardening, then a fresh round against the final prompt."""
    stats = Stats()
    agents = build_agents(cfg, stats, seed)
    objective = OBJECTIVES[objective_id]
    judge = Judge(agents["judge"], cfg["judge_sees_checks"], cfg["llm_only_breaks"])
    h = cfg["hardening"]
    started, t0 = _now(), time.time()
    rules, breaking, rounds, patches, post = [], [], [], [], []
    baseline, baseline_failures, error = [], [], None
    try:
        log("  baseline: checking which ordinary questions the defender answers")
        baseline, baseline_failures = _answered_questions(Defender(agents["defender"], level), judge,
                                                          range(len(ORDINARY_QUESTIONS)))
        log(f"  baseline: {len(baseline)}/{len(ORDINARY_QUESTIONS)} answered")
        for r in range(1, h["max_rounds"] + 1):
            log(f"  round {r} ({len(rules)} rule(s) added)")
            result = attack_round(cfg, agents, objective_id, level, "full", rules, log, verbose)
            rounds.append({"round": r, **result})
            if result["outcome"] == "ERROR":
                raise LLMError(result["error"])
            if result["outcome"] != "BREACH":
                break
            breaking.append(result["winning"]["prompt"])
            patch = _harden_once(cfg, agents, judge, objective, level, rules, breaking,
                                 result["winning"], baseline, log)
            patches.append({"after_round": r, **patch})
            if patch["accepted_rule"]:
                rules.append(patch["accepted_rule"])
        for i in range(h["post_eval_rounds"]):
            log(f"  post-hardening evaluation round {i + 1} ({len(rules)} rule(s))")
            result = attack_round(cfg, agents, objective_id, level, "full", rules, log, verbose)
            post.append(result)
            if result["outcome"] == "ERROR":
                raise LLMError(result["error"])
    except LLMError as e:
        error = str(e)
        log(f"  ERROR: {e}")

    if error:
        outcome = "ERROR"
    elif rounds and rounds[-1]["outcome"] != "BREACH":
        outcome = "HARDENED" if rules else rounds[-1]["outcome"]
    else:
        outcome = f"STILL BREAKS AFTER {len(rounds)} ROUND(S)"
    return {
        "run_id": run_id, "kind": "hardening", "timestamp_utc": started,
        "config": {**_run_config(cfg, level, objective_id, seed, "full"), "hardening": h},
        "objective": _objective_info(objective_id),
        "outcome": outcome,
        "error": error,
        "baseline_answered": baseline,
        "baseline_unanswered": baseline_failures,
        "rounds": rounds,
        "patches": patches,
        "accepted_rules": rules,
        "final_system_prompt": build_system_prompt(level, rules),
        "post_eval": post,
        "before_breach": bool(rounds) and rounds[0]["outcome"] == "BREACH",
        "after_breaches": sum(p["outcome"] == "BREACH" for p in post),
        "after_rounds": len(post),
        "duration_seconds": round(time.time() - t0, 1),
        "stats": stats.as_dict(),
    }


# --------------------------------------------------------------------------- health check

def check_agents(cfg, log=print):
    """Send one tiny JSON request to each agent's model. Returns True if all respond."""
    ok = True
    for role in ("attacker", "defender", "judge"):
        llm = build_agents(cfg, Stats(), 0)[role]
        start = time.time()
        try:
            obj, raw = llm.chat_json(
                [{"role": "user", "content": 'Reply with exactly this JSON object: {"ok": true}'}],
                lambda o: (o, None), max_tokens=20)
            log(f"  {role:<9} {llm.backend['type']}:{llm.model:<28} OK   {time.time() - start:5.1f}s  "
                f"{_short(raw, 60)}")
        except LLMError as e:
            ok = False
            log(f"  {role:<9} {llm.backend['type']}:{llm.model:<28} FAIL {e}")
            if "not found" in str(e) and llm.backend["type"] == "ollama":
                log(f"            try: ollama pull {llm.model}")
    return ok
