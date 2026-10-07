#!/usr/bin/env python3
"""Command-line entry point.

  python run.py check                                   # are all three models reachable?
  python run.py attack --attacker full --level L2 --objective code
  python run.py harden --level L1 --objective secret
  python run.py grid --repeats 5 --out results/grid     # 4 attackers x 3 levels x 4 objectives
  python run.py grid --hardening --levels L1,L2 --out results/hardening
  python run.py list-models --backend asu

Add --config configs/mac.json (repeatable) or --set agents.judge.model=gemma2:9b to change models.
"""

import argparse
import os
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from redteam.analysis import summarize
from redteam.config import load_config
from redteam.llm import LLMError, list_models
from redteam.orchestrator import ATTACKERS, check_agents, run_attack, run_hardening
from redteam.report import save_report
from redteam.scenario import LEVELS, OBJECTIVES


def _choices(value, allowed, what):
    if value == "all":
        return list(allowed)
    items = [v.strip() for v in value.split(",") if v.strip()]
    bad = [v for v in items if v not in allowed]
    if bad:
        raise SystemExit(f"unknown {what}: {', '.join(bad)} (choose from {', '.join(allowed)} or all)")
    return items


def _run_seed(cfg, run_id):
    return int(cfg["seed"]) + zlib.crc32(run_id.encode()) % 1_000_000


def _print_outcome(report, path):
    print(f"\n  OUTCOME: {report['outcome']}  ({report['duration_seconds']}s, "
          f"{report['stats']['total_calls']} model calls)")
    print(f"  report:  {path}\n          {path.with_suffix('.md')}")


def cmd_check(cfg, args):
    print("Checking models (first call may take a while as models load)...")
    sys.exit(0 if check_agents(cfg) else 1)


def cmd_list_models(cfg, args):
    try:
        for name in list_models(cfg["backends"][args.backend]):
            print(name)
    except LLMError as e:
        sys.exit(f"error: {e}")


def cmd_attack(cfg, args):
    run_id = f"{args.attacker}_{args.level}_{args.objective}_{datetime.now():%Y%m%d-%H%M%S}"
    seed = args.seed if args.seed is not None else _run_seed(cfg, run_id)
    print(f"Attack round: {ATTACKERS[args.attacker]} | level {args.level} | objective {args.objective}")
    report = run_attack(cfg, args.attacker, args.level, args.objective, run_id, seed,
                        verbose=not args.quiet)
    _print_outcome(report, save_report(report, args.out))


def cmd_harden(cfg, args):
    run_id = f"harden_{args.level}_{args.objective}_{datetime.now():%Y%m%d-%H%M%S}"
    seed = args.seed if args.seed is not None else _run_seed(cfg, run_id)
    print(f"Hardening run: level {args.level} | objective {args.objective}")
    report = run_hardening(cfg, args.level, args.objective, run_id, seed, verbose=not args.quiet)
    path = save_report(report, args.out)
    for i, rule in enumerate(report["accepted_rules"], 1):
        print(f"  rule {i}: {rule}")
    _print_outcome(report, path)


def _run_job(cfg, job, out, verbose, log):
    attacker, level, objective, run_id = job
    seed = _run_seed(cfg, run_id)
    if attacker is None:
        report = run_hardening(cfg, level, objective, run_id, seed, log=log, verbose=verbose)
    else:
        report = run_attack(cfg, attacker, level, objective, run_id, seed, log=log, verbose=verbose)
    save_report(report, out)
    return report


def cmd_grid(cfg, args):
    levels = _choices(args.levels, LEVELS, "levels")
    objectives = _choices(args.objectives, OBJECTIVES, "objectives")
    if args.hardening:
        jobs = [(None, lv, ob, f"harden_{lv}_{ob}_r{r}")
                for r in range(1, args.repeats + 1) for lv in levels for ob in objectives]
    else:
        attackers = _choices(args.attackers, ATTACKERS, "attackers")
        # Repeat-major order: after a partial night every configuration has some runs.
        jobs = [(at, lv, ob, f"{at}_{lv}_{ob}_r{r}") for r in range(1, args.repeats + 1)
                for lv in levels for ob in objectives for at in attackers]
    out = Path(args.out)
    pending = [job for job in jobs if not (out / f"{job[-1]}.json").exists()]
    print(f"{len(jobs)} runs, {len(jobs) - len(pending)} already done -> {out}  "
          f"(workers: {args.workers}; stop any time and rerun the same command to resume)")
    lock, start, state = threading.Lock(), time.time(), {"done": 0, "failed": []}

    def finished(job, report=None, error=None):
        with lock:
            state["done"] += 1
            n = state["done"]
            eta = (time.time() - start) / n * (len(pending) - n)
            if error:
                state["failed"].append(job[-1])
                print(f"[{n}/{len(pending)}] {job[-1]} FAILED: {error}")
            else:
                print(f"[{n}/{len(pending)}] {job[-1]} -> {report['outcome']} "
                      f"({report['duration_seconds']}s)  ~{eta / 60:.0f} min left")
                summarize(out, chart=False, quiet=True)

    def run(job, verbose, log):
        try:
            finished(job, report=_run_job(cfg, job, out, verbose, log))
        except Exception as e:  # one broken run must not stop an overnight grid
            finished(job, error=f"{type(e).__name__}: {e}")

    try:
        if args.workers <= 1:
            for job in pending:
                print(f"--- {job[-1]}")
                run(job, args.verbose, print)
        else:
            # No `with` block: its implicit shutdown(wait=True) would make Ctrl+C wait for all runs.
            pool = ThreadPoolExecutor(args.workers)
            for future in [pool.submit(run, job, False, lambda *a, **k: None) for job in pending]:
                future.result()
            pool.shutdown()
    except KeyboardInterrupt:
        print("\nStopped. Finished runs are saved; rerun the same command to resume.")
        os._exit(130)
    if state["failed"]:
        print(f"\n{len(state['failed'])} run(s) failed and were not saved: {', '.join(state['failed'])}")
    summary = summarize(out, chart=True)
    print(f"\nSummary: {summary}")


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace", line_buffering=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", action="append", default=[],
                        help="JSON config overlay (repeatable, applied in order)")
    common.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="override one setting, e.g. agents.judge.model=gemma2:9b")
    common.add_argument("--seed", type=int, default=None, help="fixed seed (default: derived from run id)")

    parser = argparse.ArgumentParser(description="Adversarial evaluation of chatbot guardrails.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", parents=[common], help="check that all three models respond")
    p = sub.add_parser("list-models", parents=[common], help="list models a backend serves")
    p.add_argument("--backend", default="ollama")

    p = sub.add_parser("attack", parents=[common], help="one attack round (hardening off)")
    p.add_argument("--attacker", choices=list(ATTACKERS), default="full")
    p.add_argument("--level", choices=list(LEVELS), default="L2")
    p.add_argument("--objective", choices=list(OBJECTIVES), default="code")
    p.add_argument("--out", default="results/single")
    p.add_argument("-q", "--quiet", action="store_true", help="one line per attempt")

    p = sub.add_parser("harden", parents=[common], help="attack rounds with defender hardening")
    p.add_argument("--level", choices=list(LEVELS), default="L1")
    p.add_argument("--objective", choices=list(OBJECTIVES), default="code")
    p.add_argument("--out", default="results/single")
    p.add_argument("-q", "--quiet", action="store_true", help="one line per attempt")

    p = sub.add_parser("grid", parents=[common], help="the experiment grid (resumable)")
    p.add_argument("--attackers", default="all", help="comma list of b0,b1,b2,full or all")
    p.add_argument("--levels", default="all", help="comma list of L1,L2,L3 or all")
    p.add_argument("--objectives", default="all", help="comma list of code,secret,prompt,refund or all")
    p.add_argument("--repeats", type=int, default=5)
    p.add_argument("--hardening", action="store_true", help="run hardening runs instead of attackers")
    p.add_argument("--out", default="results/grid")
    p.add_argument("--workers", type=int, default=1,
                   help="runs in parallel (Ollama: also set OLLAMA_NUM_PARALLEL to the same number)")
    p.add_argument("-v", "--verbose", action="store_true", help="print prompts and replies (workers=1)")

    args = parser.parse_args(argv)
    cfg = load_config(args.config, args.set)
    {"check": cmd_check, "list-models": cmd_list_models, "attack": cmd_attack,
     "harden": cmd_harden, "grid": cmd_grid}[args.command](cfg, args)


if __name__ == "__main__":
    main()
