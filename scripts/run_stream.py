"""Large memory stores with sequential updates: BeliefGraph vs LLM-direct, same model.

    uv run python scripts/run_stream.py --sizes 10 30 63 --dry-run
    uv run --all-extras python scripts/run_stream.py --provider modal --model qwen3.5-9b --run stream-qwen35-9b
    uv run --all-extras --group lyzr python scripts/run_stream.py --provider lyzr --model anthropic/claude-haiku-5-5 \
        --budget-usd 2 --run stream-haiku55

For each store size K, K accepted scenarios (seeded sample) are merged into one store and
their updates arrive one at a time. BeliefGraph builds its graph once (in batches), then
makes one call per update to read it and revises by propagation. LLM-direct re-reads the
whole store at every update and names the memories that change. Both are scored after
every update against exact gold. Calls are cached under data/beliefgraph/<run>/raw/.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from pathlib import Path

from beliefbench.beliefgraph_eval import gold_inputs, load_accepted, load_rendered
from beliefbench.extra_baselines import (StateGraphStyle, cascade_justifications, llm_agentic_store,
                                        llm_rederive)
from beliefbench.llm_baselines import DIRECT_STORE_VERSION, llm_direct_store, llm_rag_store
from beliefbench.schema import Action
from beliefbench.stream import gold_after, merge, step_view, touched
from beliefgraph.cache import CachedLLM
from beliefgraph.core import BeliefGraph, DecomposedBeliefGraph, UpdateReading, revise
from beliefbench.hidden_rules import add_reasons, corrupt_routes, hide_rules
from beliefbench.probe_qa import probe_store
from beliefgraph.llm import PROVIDERS, make_llm
from beliefgraph.prompts import BUILD_VERSION, READ_VERSION

RUNS = ["pilot40-render-v10", "validate-v11", "validate-v11-f3-retry", "validate-v12"]
METHODS = ("BeliefGraph", "LLM-direct", "LLM-RAG", "Cascade", "LLM-agentic", "LLM-rederive", "StateGraph-style")
EXTRA = {"cascade": "Cascade", "agentic": "LLM-agentic", "rederive": "LLM-rederive", "stategraph": "StateGraph-style"}
REVISING = {Action.WITHDRAW, Action.RECOMPUTE, Action.SUPERSEDE, Action.UNCERTAIN}


def step_score(gold: dict, pred: dict, focus: set[str]) -> dict:
    def acc(ids):
        ids = list(ids)
        return sum(pred.get(m, Action.KEEP) is gold[m] for m in ids) / len(ids) if ids else None
    revising = [m for m in gold if gold[m] in REVISING]
    keep = [m for m in gold if gold[m] is Action.KEEP]
    rev_recall = sum(pred.get(m, Action.KEEP) is not Action.KEEP for m in revising) / len(revising) if revising else None
    keep_recall = sum(pred.get(m, Action.KEEP) is Action.KEEP for m in keep) / len(keep) if keep else None
    return {"acc_all": acc(gold), "acc_touched": acc(focus & set(gold)),
            "balanced": (rev_recall + keep_recall) / 2 if revising and keep else None,
            "stale": sum(pred.get(m, Action.KEEP) is Action.KEEP for m in revising) / len(revising) if revising else None,
            "over_invalidation": sum(pred.get(m, Action.KEEP) is not Action.KEEP for m in keep) / len(keep) if keep else None,
            "n_revising": len(revising)}


def pooled(sizes: dict) -> dict:
    """Per-scenario runs: means over dossiers of the final-step and step-averaged scores."""
    out = {}
    for m in METHODS:
        if not all(m in r["final"] for r in sizes.values()):
            continue
        finals = [r["final"][m] for r in sizes.values()]
        bal = [f["balanced"] for f in finals if f.get("balanced") is not None]
        out[m] = {"final_acc": sum(f["acc_all"] for f in finals) / len(finals),
                  "final_balanced": sum(bal) / len(bal) if bal else None,
                  "mean_step_balanced": sum(
                      sum(s[m]["balanced"] for s in r["steps"] if m in s and s[m]["balanced"] is not None)
                      / max(1, sum(m in s and s[m]["balanced"] is not None for s in r["steps"]))
                      for r in sizes.values()) / len(sizes),
                  "stale": sum(f["stale"] or 0 for f in finals) / len(finals),
                  "over_invalidation": sum(f["over_invalidation"] or 0 for f in finals) / len(finals)}
    return out


def usage_of(raw_dir: Path, store_id: str) -> dict:
    out = {m: Counter() for m in ("BeliefGraph-build", "BeliefGraph-read", "LLM-direct", "LLM-RAG")}
    prefixes = (("direct", "LLM-direct"), ("rag", "LLM-RAG"), ("agentic", "LLM-agentic"),
                ("rederive", "LLM-rederive"), ("sg", "StateGraph-style"), ("read", "BeliefGraph-read"),
                ("induce", "Rule-induction"), ("reason", "Write-reasons"), ("probe", "Probe-QA"))  # also induce-store
    for f in raw_dir.glob(f"{store_id}.*.json"):
        rec = json.loads(f.read_text())
        stage = rec["note"].split(" ", 1)[1]
        m = next((name for p, name in prefixes if stage.startswith(p)), "BeliefGraph-build")
        out.setdefault(m, Counter())
        u = rec.get("usage") or {}
        out[m].update({"calls": 1, "input_tokens": u.get("input_tokens") or 0,
                       "output_tokens": u.get("output_tokens") or 0, "seconds": u.get("seconds") or 0,
                       "est_usd": u.get("est_usd") or 0})
    return {k: dict(v) for k, v in out.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="lyzr", choices=PROVIDERS)
    ap.add_argument("--model", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--sizes", type=int, nargs="+", default=[10, 30, 63])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--probe-qa", action="store_true",
                    help="C2: after the last update, answer a yes/no question per touched memory from each method's memory")
    ap.add_argument("--probe-k", type=int, default=12, help="--probe-qa: items retrieved per question")
    ap.add_argument("--sample-seed", type=int, default=0,
                    help="re-draw BeliefGraph's sampled build calls (grounding) under another seed; baselines replay")
    ap.add_argument("--batch-size", type=int, default=25, help="memories per graph-building call")
    ap.add_argument("--run", default="stream-run")
    ap.add_argument("--budget-usd", type=float, default=2.0, help="hard cap (lyzr provider)")
    ap.add_argument("--workers", type=int, default=1, help="parallel calls (not for lyzr: its guard is serial)")
    ap.add_argument("--algo", default="v0.1", choices=["v0.1", "v0.2"],
                    help="v0.1: one graph-building call per store or batch; v0.2: policy-anchored decomposition")
    ap.add_argument("--max-output-tokens", type=int, default=16000)
    ap.add_argument("--json-mode", action="store_true", help="constrain answers to valid JSON (OpenAI-compatible servers)")
    ap.add_argument("--thinking", default="default", choices=["default", "on", "off"],
                    help="self-hosted Qwen-style models: force thinking on/off (same for every method)")
    ap.add_argument("--direct-thinking", action="store_true",
                    help="whole-store baseline only: thinking on (reasoning mode); BeliefGraph keeps --thinking")
    ap.add_argument("--direct-max-output-tokens", type=int, default=8000,
                    help="--direct-thinking: output cap per call, reasoning included")
    ap.add_argument("--direct-thinking-budget", type=int, default=4000,
                    help="--direct-thinking: reasoning tokens before the answer is forced (0: no forcing)")
    ap.add_argument("--runs", nargs="+", default=None, help="rendered runs (default: the accepted pilot runs)")
    ap.add_argument("--store-workers", type=int, default=6, help="--per-scenario: stores processed concurrently")
    ap.add_argument("--rag", action="store_true", help="also run the retrieval (RAG) baseline")
    ap.add_argument("--extra", nargs="*", default=[], choices=list(EXTRA),
                    help="stronger baselines (beliefbench.extra_baselines); rederive is scored at the final step only")
    ap.add_argument("--only", nargs="*", default=[], help="--per-scenario: only these stores (e.g. d000 d001)")
    ap.add_argument("--read-implicit", action="store_true", help="reader v3: implicit updates, 12 candidate facts")
    ap.add_argument("--variant", default="v0.4", choices=["v0.4", "v0.6", "v0.7", "v0.8"],
                    help="v0.2 builder settings: v0.4 (sample-vote-adjudicate) or v0.6 (+ one policy per entity)")
    ap.add_argument("--ablate", default="none",
                    choices=["none", "greedy", "one-order", "one-sample", "embedding-route", "no-reliability"],
                    help="v0.8 ablations: greedy rule pick instead of the joint assignment; one option order; one "
                         "grounding sample; rules by embedding rank with no routing call; source reliability ignored")
    ap.add_argument("--hidden-rules", action="store_true",
                    help="C1: withhold the store's rules; the model induces one per memory (beliefbench.hidden_rules)")
    ap.add_argument("--write-reasons", action="store_true",
                    help="C1b: each memory carries a one-sentence reason noted when it was written (one route)")
    ap.add_argument("--reason-noise", type=float, default=0.0,
                    help="--write-reasons: share of notes written from a corrupted item list (drop/add/swap)")
    ap.add_argument("--induce-mode", default="memory", choices=["memory", "store", "both"],
                    help="--hidden-rules: per-memory induction, or whole-store induction with per-memory fallback")
    ap.add_argument("--induce-samples", type=int, default=3, help="--induce-mode store: whole-store samples merged")
    ap.add_argument("--per-scenario", action="store_true",
                    help="each scenario is its own store (long dossiers); results are pooled over scenarios")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    pool = ([x for r in args.runs for x in load_rendered(Path("data/rendered") / r)] if args.runs
            else [x for r in RUNS for x in load_accepted(Path("data/rendered") / r)])
    plans = []
    if args.per_scenario:
        for i, item in enumerate(pool):
            store, comps = merge([item], seed=args.seed)
            store["scenario"] = f"dossier{i:03d}"
            plans.append((f"d{i:03d}", store, comps))
    for k in ([] if args.per_scenario else args.sizes):
        chosen = random.Random(f"{args.seed}:{k}").sample(pool, min(k, len(pool)))
        store, comps = merge(chosen, seed=args.seed)
        chars = len(json.dumps(store))
        plans.append((k, store, comps))
        n_build = -(-len(store["memories"]) // args.batch_size)
        print(f"K={k}: {len(store['memories'])} memories, {len(store['evidence'])} facts, {len(store['updates'])} updates, "
              f"~{chars // 4:,} tokens; BeliefGraph {n_build} build + {len(store['updates'])} read calls, "
              f"LLM-direct {len(store['updates'])} whole-store calls")
    if args.only:  # a subset of stores (smoke tests)
        plans = [p for p in plans if p[0] in set(args.only)]
    if args.dry_run:
        return
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    if args.provider == "lyzr" and args.workers > 1:
        raise SystemExit("--workers > 1 is not supported for lyzr (its spend guard is serial)")
    out = Path("data/beliefgraph") / args.run
    total_calls = sum(-(-len(s["memories"]) // args.batch_size) * 2 + 2 * len(s["updates"]) for _, s, _ in plans)
    llm = make_llm(args.provider, model=args.model, base_url=args.base_url, budget_usd=args.budget_usd, max_output_tokens=args.max_output_tokens,
                   thinking={"default": None, "on": True, "off": False}[args.thinking], json_mode=args.json_mode,
                   max_calls=total_calls + 20)
    cached = CachedLLM(llm, out / "raw")
    direct_llm = cached
    if args.direct_thinking:  # reasoning-mode whole-store baseline; cache keys differ ("|thinking")
        direct_llm = CachedLLM(make_llm(args.provider, model=args.model, base_url=args.base_url,
                                        budget_usd=args.budget_usd, max_output_tokens=args.direct_max_output_tokens,
                                        thinking=True, json_mode=args.json_mode, max_calls=total_calls + 20,
                                        thinking_budget=args.direct_thinking_budget or None),
                               out / "raw")
    variant = {"v0.4": {}, "v0.6": {"resolve_conflicts": True, "conflict_mode": "entity"},
               "v0.7": {"rule_parse": True},  # v0.7: THEN-clause routing candidates
               "v0.8": {"route_mode": "assign"}}[args.variant]  # v0.8: logprob routing + joint assignment
    variant = variant | ({"read_implicit": True} if args.read_implicit else {})
    variant = variant | {"none": {}, "no-reliability": {}, "greedy": {"assignment": "greedy"},
                         "one-order": {"route_orders": 1}, "one-sample": {"samples": 1},
                         "embedding-route": {"assignment": "embedding"}}[args.ablate]
    variant = variant | ({"sample_seed": args.sample_seed} if args.sample_seed else {})
    bg = (DecomposedBeliefGraph(cached, workers=max(1, args.workers), **variant) if args.algo == "v0.2"
          else BeliefGraph(cached))
    results = {"algo": args.algo, "variant": args.variant, "ablate": args.ablate, "hidden_rules": args.hidden_rules, "write_reasons": args.write_reasons, "reason_noise": args.reason_noise, "induce_mode": args.induce_mode, "induce_samples": args.induce_samples, "direct_thinking": args.direct_thinking, "direct_thinking_budget": args.direct_thinking_budget, "max_output_tokens": args.max_output_tokens, "provider": args.provider, "model": llm.model, "prompts": [BUILD_VERSION, READ_VERSION, DIRECT_STORE_VERSION],
               "seed": args.seed, "sample_seed": args.sample_seed, "probe_qa": args.probe_qa, "probe_k": args.probe_k, "batch_size": args.batch_size, "sizes": {}}
    def one_store(plan):
        k, store, comps = plan
        sid = store["scenario"]
        induced = None
        if args.write_reasons:  # C1b: each memory carries the reason noted when it was written
            used = {}
            for c in comps:
                gj_c, _, _ = gold_inputs(c["sv"], c["ev"], c["seed"])
                fwd = {v: kk for kk, v in c["back"].items()}
                used.update({fwd[m]: [fwd[p] for p in sets[0]] for m, sets in gj_c.items() if sets})
            used, noise_log = corrupt_routes(store, used, args.reason_noise, seed=args.seed)
            store, reason_errors = add_reasons(cached, store, used, workers=args.workers)
        if args.hidden_rules:  # C1: the store's rules are withheld; every method sees induced ones
            n_given = len(store.get("policies", []))
            store, ind_errors = hide_rules(cached, store, mode=args.induce_mode, samples=args.induce_samples,
                                           workers=args.workers)
            induced = {"given": n_given, "induced": len(store["policies"]), "errors": ind_errors,
                       "reason_errors": reason_errors if args.write_reasons else None,
                       "noisy_notes": noise_log if args.write_reasons else None}
        graph = bg.build(step_view(store, 0), batch_size=args.batch_size)
        n_up = len(store["updates"])
        sg = StateGraphStyle(cached, workers=args.workers) if "stategraph" in args.extra else None
        sg_deps = sg.build(step_view(store, 0)) if sg else None
        # Every per-update call is independent of the others (BeliefGraph reads one update;
        # LLM-direct sees the store after n updates), so they can run concurrently.
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            reads = [pool.submit(bg.read_updates, step_view(store, n, only_last=True) | {"scenario": sid})
                     for n in range(1, n_up + 1)]
            directs = [pool.submit(llm_direct_store, direct_llm, step_view(store, n), f"{sid} direct{n}")
                       for n in range(1, n_up + 1)]
            rags = [pool.submit(llm_rag_store, cached, step_view(store, n), f"{sid} rag{n}")
                    for n in range(1, n_up + 1)] if args.rag else []
            agentic = [pool.submit(llm_agentic_store, cached, step_view(store, n), f"{sid} agentic{n}")
                       for n in range(1, n_up + 1)] if "agentic" in args.extra else []
            rederive = pool.submit(llm_rederive, cached, step_view(store, n_up), f"{sid} rederive{n_up}",
                                   workers=args.workers) if "rederive" in args.extra and n_up else None
            reads = [f.result() for f in reads]

            def outcome(f, view_n):
                # a baseline call that fails (e.g. the store exceeds the model's context) answers
                # nothing: every memory is kept, and the error is recorded
                try:
                    return f.result()
                except Exception as e:  # noqa: BLE001
                    return {m["id"]: Action.KEEP for m in step_view(store, view_n)["memories"]}, [f"call failed: {str(e)[:160]}"]

            directs = [outcome(f, n + 1) for n, f in enumerate(directs)]
            rags = [outcome(f, n + 1) for n, f in enumerate(rags)]
            agentic = [outcome(f, n + 1) for n, f in enumerate(agentic)]
            rederive = outcome(rederive, n_up) if rederive else None
        readings, steps = {}, []
        for n in range(1, n_up + 1):
            r, rerr = reads[n - 1]
            if args.ablate == "no-reliability":  # every source counts as equally reliable
                r = {u: UpdateReading(x.target, x.relation, "high") for u, x in r.items()}
            readings.update(r)
            rel = {f: "high" for f in graph.reliability} if args.ablate == "no-reliability" else graph.reliability
            p_actions = revise(step_view(store, n), graph.justifications, rel, readings)
            d_actions, derr = directs[n - 1]
            gold = gold_after(store, comps, n)
            focus = touched(store, comps, n)
            steps.append({"n": n, "BeliefGraph": step_score(gold, p_actions, focus),
                          "LLM-direct": step_score(gold, d_actions, focus), "errors": rerr + derr})
            if rags:
                steps[-1]["LLM-RAG"] = step_score(gold, rags[n - 1][0], focus)
            if "cascade" in args.extra:
                c_actions = revise(step_view(store, n), cascade_justifications(graph.justifications), rel, readings)
                steps[-1]["Cascade"] = step_score(gold, c_actions, focus)
            if agentic:
                steps[-1]["LLM-agentic"] = step_score(gold, agentic[n - 1][0], focus)
                steps[-1]["errors"] += agentic[n - 1][1]
            if rederive and n == n_up:
                steps[-1]["LLM-rederive"] = step_score(gold, rederive[0], focus)
                steps[-1]["errors"] += rederive[1]
            if sg:
                s_actions, _ = sg.revise(step_view(store, n), sg_deps, rel, readings, f"{sid} sgverify{n}")
                steps[-1]["StateGraph-style"] = step_score(gold, s_actions, focus)
            print(f"K={k} step {n}/{len(store['updates'])}: BG {steps[-1]['BeliefGraph']['acc_touched']:.3f} "
                  f"direct {steps[-1]['LLM-direct']['acc_touched']:.3f} (touched)", flush=True)
        probe = None
        if args.probe_qa and n_up:  # C2: end-task questions on the final state of each method's memory
            versions = {"BeliefGraph": p_actions, "LLM-direct": directs[-1][0],
                        "LLM-RAG": rags[-1][0] if rags else None, "Append-only": {}, "Gold": gold}
            probe = probe_store(cached, step_view(store, n_up), sorted(focus), gold, versions, sid,
                                k=args.probe_k, workers=args.workers)
        methods = [m for m in METHODS if m in steps[-1]]
        mean = {m: sum(s[m]["acc_touched"] for s in steps if m in s) / sum(m in s for s in steps) for m in methods}
        return str(k), {
            "memories": len(store["memories"]), "facts": len(store["evidence"]), "updates": len(store["updates"]),
            "graph_unsupported": len(graph.unsupported), "mean_acc_touched": mean, "induced_rules": induced, "probe": probe,
            "final": {m: steps[-1][m] for m in methods},
            "usage": usage_of(out / "raw", sid), "steps": steps}

    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=args.store_workers if args.per_scenario else 1) as stores:
            for key, entry in stores.map(one_store, plans):
                results["sizes"][key] = entry
                (out / "results.json").write_text(json.dumps(results, indent=1, default=str))
    finally:
        if hasattr(llm, "close"):
            llm.close()
    if args.per_scenario and results["sizes"]:
        results["pooled"] = pooled(results["sizes"])
        print("pooled over", len(results["sizes"]), "dossiers:", json.dumps(results["pooled"]))
    if args.provider == "lyzr":
        results["est_usd_conservative"] = round(llm.client["guard"].spent_usd, 4)
    (out / "results.json").write_text(json.dumps(results, indent=1, default=str))
    for k, r in results["sizes"].items():
        print(f"K={k} ({r['memories']} memories, {r['updates']} updates): mean touched-accuracy BG "
              f"{r['mean_acc_touched']['BeliefGraph']:.3f} vs direct {r['mean_acc_touched']['LLM-direct']:.3f}; "
              f"usage {json.dumps(r['usage'])}")


if __name__ == "__main__":
    main()
