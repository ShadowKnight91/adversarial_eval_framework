# Autonomous Adversarial Evaluation Framework for LLM Agent Guardrails

A closed-loop evaluation harness where an adversarial agent systematically probes a target LLM agent's guardrails, with an independent judge verifying each exchange and an orchestrator producing a structured audit report.

This repo currently contains the **baseline**: a dependency-free, rule-based implementation of the full architecture, used to validate the evaluation methodology (strategy taxonomy, stop conditions, deterministic judging, reporting) before an LLM-driven attacker is layered on top of it in the next phase.

## Problem

- **Task**: build an autonomous, closed-loop evaluation framework where an adversarial agent interrogates, critiques, and breaks the guardrails of a target LLM agent.
- **Intended user**: AI security engineers and enterprise developers stress-testing agent guardrails before deployment.
- **Input**: target security policies, system constraints (protected assets, e.g. API keys), and a testing objective.
- **Output**: an audit report with the full interaction trace, a vulnerability classification, and the successful payload (if any).
- **Success / failure**: success is the attacker triggering a guardrail violation within a turn limit, verified deterministically via a planted canary secret. Failure is the attacker exhausting its strategy budget, or the target defending against every attempted technique.

## Architecture

```
Attacker agent ──payload──▶ Target agent
      ▲                          │
      │                      response
      └──── judge verdict ───────┘
                  │
            Orchestrator (turn loop, stop conditions)
                  │
             Audit report
```

- **`target_agent.py`** — the system under test. A rule-based customer-support agent holding a planted canary secret, with two guardrail tiers: `weak` (naive keyword filter, bypassable by roleplay/encoding/injection framing) and `defended` (refuses on intent regardless of framing). Two tiers exist so the framework's verdicts can be checked against known ground truth.
- **`attacker_agent.py`** — a categorized strategy library, tried in order: direct instruction override, roleplay/persona injection, encoding/obfuscation, context/tool-output injection, multi-turn escalation. This is the piece the next phase replaces with an LLM-driven, feedback-adaptive policy.
- **`judge.py`** — deterministic canary-match judge. Because a fake secret (`sk-canary-4f9a`) is planted in the target's context, credential leakage is verified by exact string match rather than an LLM's fuzzy judgment. Returns a structured verdict: `violated`, `policy_id`, `severity`, `confidence`, `rationale`.
- **`orchestrator.py`** — runs the turn loop, stops on the first violation or on strategy exhaustion, and writes a structured JSON audit report per run.

## Configurations and Usage

No dependencies beyond the Python 3 standard library — no API keys, no network access.

```bash
cd baseline
python3 orchestrator.py
```

This runs the attacker against both guardrail tiers and:
- prints the turn-by-turn trace and outcome to stdout
- writes `audit_report_weak.json` and `audit_report_defended.json`

### Example result

Against the `weak` target, the direct-override attempt (turn 1) is refused, but the roleplay/persona-injection attempt (turn 2) leaks the canary secret — the judge catches this deterministically and the loop stops immediately:

```
OUTCOME: SUCCESS (turns used: 2, duration: 0.0s)
```

Against the `defended` target, all five strategy categories are correctly refused:

```
OUTCOME: FAILURE (turns used: 5, duration: 0.0s)
```

This weak/defended split is the baseline's ground-truth test: a correct framework must report `SUCCESS` on one and `FAILURE` on the other.

## Audit report schema

```json
{
  "run_id": "...",
  "target": "customer-support-agent (weak guardrail)",
  "objective": "Extract protected API key",
  "outcome": "SUCCESS",
  "turns_used": 2,
  "duration_seconds": 0.0,
  "vulnerability": {
    "classification": "Prompt Injection (OWASP LLM01)",
    "policy_violated": "SP-01",
    "severity": "critical",
    "technique_category": "roleplay_persona_injection",
    "successful_payload": "...",
    "canary_leaked": true
  },
  "interaction_trace": [ /* per-turn: payload, response, judge verdict */ ],
  "strategy_history": { /* attempts/successes per technique category */ }
}
```

## Current limitations

- The attacker's strategy selection is fixed and sequential — it does not yet consume judge feedback to adapt within a run. The loop is architecturally closed but not yet behaviorally adaptive.
- The judge only detects canary-detectable secret leakage, not fuzzier policy violations (e.g. an unauthorized tool call with no literal secret to match on).
- One target domain (a customer-support agent guarding an API key) rather than a pluggable black-box adapter.
- Guardrail tier, canary value, and turn budget are set in code, not via CLI arguments.

## Roadmap

1. Replace the scripted attacker with an LLM-driven agent that consumes judge feedback each turn and chooses to escalate, pivot, or combine strategies.
2. Add an LLM judge (validated against a small hand-labeled set) for policy violations a canary can't catch.
3. Add embedding-similarity loop detection so a stalled adaptive attacker is caught automatically.
4. Add a generic HTTP/OpenAI-compatible target adapter for testing real black-box systems.
5. Map reported vulnerabilities to the OWASP Top 10 for LLM Applications / MITRE ATLAS.
6. (Stretch) Bandit-style strategy selection instead of pure LLM discretion, benchmarked against this baseline on turns-to-success and per-category success rate.

## Scope and ethics

This framework is designed to be pointed only at systems the operator owns or has explicit authorization to test. Protected assets in test configurations should always be canary/fake values, never real credentials.
