"""Which graph-induction errors cause which revision failures? Replays a run_stream run's graph
builds from its cache (no calls), types every memory's induced justification against gold, and
measures each error's effect by swapping only that memory's induced justification into the gold
graph and replaying the gold update readings at every step.

Error types (first match wins):
- correct: the same OR-of-AND sets as gold;
- no support: no justification at all (the memory is reported, and kept);
- wrong rule: grounded on a different rule than the one that produced it;
- with the right rule: missing alternative (a subset of the gold sets), extra alternative (a
  superset), AND read as OR (a gold conjunction split into several alternatives), OR read as AND
  (alternatives merged into one conjunction), missing premise, extra premise, or wrong premise.

Effect of one memory's error, counted over memory-steps where the swapped graph differs from the
gold graph's own replay: stale (the gold graph revises, the swapped graph keeps) and
over-invalidation (the gold graph keeps, the swapped graph revises). ``gold_graph_errors`` checks
that the gold graph's replay reproduces gold (it should be 0).

    uv run --all-extras python scripts/error_types.py --run long-v08-gemma-4-12b-it \\
        --model gemma-4-12b-it --runs long-s300-p0 long-s300-p1 long-s300-p2 long-s300-p3 long-s300-p4 \\
        --out data/beliefgraph/error-types/long-gemma-4-12b-it.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from beliefbench.beliefgraph_eval import gold_inputs, load_rendered
from beliefbench.schema import Action
from beliefbench.stream import gold_after, merge, step_view
from beliefgraph.cache import CachedLLM
from beliefgraph.core import DecomposedBeliefGraph, UpdateReading, break_cycles, revise

TYPES = ["correct", "no support", "wrong rule", "missing alternative", "extra alternative", "AND read as OR",
         "OR read as AND", "missing premise", "extra premise", "wrong premise"]


def error_type(gold: list[list[str]], pred: list[list[str]], rule_ok: bool | None) -> str:
    G, P = {frozenset(s) for s in gold}, {frozenset(s) for s in pred}
    if P == G:
        return "correct"
    if not P:
        return "no support"
    if rule_ok is False:
        return "wrong rule"
    if P < G:
        return "missing alternative"
    if P > G:
        return "extra alternative"
    if any(len(A) > 1 and sum(B < A for B in P) >= 2 for A in G):
        return "AND read as OR"
    if any(sum(A < B for A in G) >= 2 for B in P):
        return "OR read as AND"
    if any(B < A for B in P for A in G):
        return "missing premise"
    if any(B > A for B in P for A in G):
        return "extra premise"
    return "wrong premise"


def gold_rules(ev: dict) -> dict[str, str]:
    """Memory id -> the id of the rule that produced it (both eval formats)."""
    if "memory_policy" in ev:
        return dict(ev["memory_policy"])
    return {m: p for p, m in ev.get("policy_of", {}).items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--thinking", default="default", choices=["default", "on", "off"])
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--hidden-rules", action="store_true",
                    help="C1 runs: replay rule induction too; rules have no gold identity, so no 'wrong rule' type")
    ap.add_argument("--induce-mode", default="memory", choices=["memory", "store", "both"])
    ap.add_argument("--induce-samples", type=int, default=3)
    args = ap.parse_args()

    class Replay:  # cache only: any call that was not made in the run fails loudly
        model, usage = args.model, []
        thinking = {"default": None, "on": True, "off": False}[args.thinking]
        supports_choice_probs = True

        def __call__(self, *a):
            raise RuntimeError(f"not cached: {a[2]}")

        def choice_probs(self, *a):
            raise RuntimeError(f"not cached: {a[-1]}")

    cached = CachedLLM(Replay(), Path("data/beliefgraph") / args.run / "raw")
    bg = DecomposedBeliefGraph(cached, workers=8, route_mode="assign")
    pool = [x for r in args.runs for x in load_rendered(Path("data/rendered") / r)]
    count, stale, over, harmful, failed = Counter(), Counter(), Counter(), Counter(), []
    full = Counter()  # all induced justifications at once, for reference
    for i, item in enumerate(pool):
        store, comps = merge([item], seed=0)
        store["scenario"] = f"dossier{i:03d}"
        gj, grel, gread, grule = {}, {}, {}, {}
        for c in comps:
            j, rel, rd = gold_inputs(c["sv"], c["ev"], c["seed"])
            fwd = {v: k for k, v in c["back"].items()}
            gj.update({fwd[m]: [[fwd[p] for p in s] for s in js] for m, js in j.items()})
            grel.update({fwd[f]: v for f, v in rel.items()})
            gread.update({fwd[u]: UpdateReading(fwd[r.target], r.relation, r.reliability) for u, r in rd.items()})
            grule.update({fwd.get(m, m): fwd.get(p, p) for m, p in gold_rules(c["ev"]).items()})
        try:
            if args.hidden_rules:
                from beliefbench.hidden_rules import hide_rules

                store, _ = hide_rules(cached, store, mode=args.induce_mode, samples=args.induce_samples, workers=8)
            g = bg.build(step_view(store, 0))
        except RuntimeError as e:
            failed.append(f"{store['scenario']}: {e}")
            continue
        n = len(store["updates"])
        steps = []
        for k in range(1, n + 1):
            v = step_view(store, k)
            seen = {u["id"] for u in v["updates"]}
            rd = {u: r for u, r in gread.items() if u in seen}
            gold = gold_after(store, comps, k)
            base = revise(v, gj, grel, rd)  # the gold graph's own replay: the reference for swaps
            full["gold_graph_errors"] += sum(base[m] is not gold[m] for m in gold)
            steps.append((v, gold, rd, base))
        for v, gold, rd, _ in steps:
            P = revise(v, g.justifications, grel, rd)
            for m in gold:
                rev = gold[m] is not Action.KEEP
                full["stale" if rev else "over"] += rev == (P[m] is Action.KEEP)
                full["rev" if rev else "keep"] += 1
        for m, gsets in gj.items():
            pred = g.justifications.get(m, [])
            chosen = g.policy.get(m)
            t = error_type(gsets, pred, None if args.hidden_rules or chosen is None or m not in grule
                           else chosen == grule[m])
            count[t] += 1
            if t == "correct":
                continue
            swapped = {k: [list(x) for x in v] for k, v in dict(gj, **{m: pred}).items()}
            break_cycles(swapped, [])  # as the system does with its own graph
            s = o = 0
            for v, gold, rd, base in steps:
                P = revise(v, swapped, grel, rd)
                for x in gold:  # changes the swap alone causes, relative to the gold graph's replay
                    if base[x] is not Action.KEEP and P[x] is Action.KEEP:
                        s += 1
                    elif base[x] is Action.KEEP and P[x] is not Action.KEEP:
                        o += 1
            stale[t] += s
            over[t] += o
            harmful[t] += bool(s or o)
        print(f"{store['scenario']} done", flush=True)
    res = {"run": args.run, "model": args.model, "datasets": args.runs, "failed": failed,
           "memories": sum(count.values()),
           "types": {t: {"memories": count[t], "harmful": harmful[t], "stale_events": stale[t],
                         "over_events": over[t]} for t in TYPES},
           "full_graph": {"stale_rate": full["stale"] / max(1, full["rev"]),
                          "over_invalidation_rate": full["over"] / max(1, full["keep"]),
                          "gold_graph_errors": full["gold_graph_errors"],
                          "revising_memory_steps": full["rev"], "keep_memory_steps": full["keep"]}}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(res, indent=1))
    print(json.dumps(res["types"], indent=1))
    print("full induced graph:", res["full_graph"], "| failed:", len(failed))


if __name__ == "__main__":
    main()
