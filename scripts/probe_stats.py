"""C2 summary: probe-QA accuracy of each memory version, pooled over stores, with paired tests.

Per store: balanced accuracy over the gold answers (yes / no / unsure). BeliefGraph is compared
with every other version by a paired Wilcoxon signed-rank test over stores, Holm-corrected over
all comparisons of the runs given.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from scipy.stats import wilcoxon

from beliefbench.probe_qa import balanced

VERSIONS = ("BeliefGraph", "LLM-direct", "LLM-RAG", "Append-only", "Gold")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    out, tests = [], []
    for run in args.runs:
        r = json.loads((Path("data/beliefgraph") / run / "results.json").read_text())
        per = {v: [] for v in VERSIONS}
        rows_all, unasked = [], 0
        for entry in r["sizes"].values():
            p = entry.get("probe")
            if not p or not p["rows"]:
                continue
            unasked += len(p["unasked"])
            rows_all += p["rows"]
            for v in VERSIONS:
                b = balanced(p["rows"], v) if all(v in x["answers"] for x in p["rows"]) else None
                per[v].append(b)
        golds = Counter(x["gold"] for x in rows_all)
        invalid = Counter(v for x in rows_all for v, a in x["answers"].items() if a is None)
        summary = {"run": run, "stores": len(per["BeliefGraph"]), "questions": len(rows_all), "unasked": unasked,
                   "gold": dict(golds), "invalid_answers": dict(invalid),
                   "mean_balanced": {v: sum(x for x in xs if x is not None) / max(1, sum(x is not None for x in xs))
                                     for v, xs in per.items() if any(x is not None for x in xs)}}
        for v in VERSIONS[1:]:
            pairs = [(a, b) for a, b in zip(per["BeliefGraph"], per[v]) if a is not None and b is not None]
            if not pairs:
                continue
            d = [a - b for a, b in pairs]
            w, t, l = sum(x > 1e-9 for x in d), sum(abs(x) <= 1e-9 for x in d), sum(x < -1e-9 for x in d)
            p = wilcoxon(d).pvalue if any(abs(x) > 1e-9 for x in d) else 1.0
            tests.append({"run": run, "vs": v, "n": len(pairs), "diff": sum(d) / len(d), "w": w, "t": t, "l": l, "p": p})
        out.append(summary)
    # Holm over the comparisons that exclude the Gold ceiling
    real = sorted((x for x in tests if x["vs"] != "Gold"), key=lambda x: x["p"])
    m, running = len(real), 0.0
    for i, x in enumerate(real):
        running = max(running, min(1.0, (m - i) * x["p"]))
        x["p_holm"] = running
    for s in out:
        print(f"{s['run']}: {s['stores']} stores, {s['questions']} questions ({s['unasked']} unasked), gold {s['gold']}, "
              f"invalid {s['invalid_answers']}")
        print("   " + "  ".join(f"{v} {b:.3f}" for v, b in s["mean_balanced"].items()))
    for x in tests:
        print(f"   {x['run']:34s} BG vs {x['vs']:12s} n={x['n']:2d} diff {x['diff']:+.3f} W/T/L {x['w']}/{x['t']}/{x['l']} "
              f"p {x['p']:.2e}" + (f" p_holm {x['p_holm']:.2e}" if "p_holm" in x else ""))
    if args.json:
        Path(args.json).write_text(json.dumps({"summary": out, "tests": tests}, indent=1))


if __name__ == "__main__":
    main()
