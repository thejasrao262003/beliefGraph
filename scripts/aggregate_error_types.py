"""Pool the error-type replays (scripts/error_types.py) over models, per dataset.

For each structural error type: the share of memories with that error, how many of them hurt
revision when swapped alone into the gold graph, and the stale and over-invalidation
memory-step events they cause. Prints a text table and a LaTeX table body.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

TYPES = [
    "no support", "wrong rule", "missing alternative", "extra alternative",
    "AND read as OR", "OR read as AND", "missing premise", "extra premise", "wrong premise",
]
DATASETS = [("long", "Long"), ("pw", "ProofWriter"), ("stale", "STALE v2")]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="data/beliefgraph/error-types")
    ap.add_argument("--models", nargs="*", default=None, help="restrict to these models")
    args = ap.parse_args()

    pooled: dict[str, dict] = {}
    per_model: dict[str, dict[str, dict]] = defaultdict(dict)
    for ds, _ in DATASETS:
        agg = {t: defaultdict(int) for t in TYPES + ["correct"]}
        mem = 0
        full = defaultdict(float)
        models = []
        for f in sorted(Path(args.dir).glob(f"{ds}-*.json")):
            d = json.loads(f.read_text())
            if args.models and d["model"] not in args.models:
                continue
            models.append(d["model"])
            mem += d["memories"]
            for t, v in d["types"].items():
                for k, x in v.items():
                    agg[t][k] += x
            for k in ("stale_rate", "over_invalidation_rate"):
                full[k] += d["full_graph"][k]
            per_model[ds][d["model"]] = d
        if not models:
            continue
        pooled[ds] = {"memories": mem, "models": models, "types": agg,
                      "full": {k: v / len(models) for k, v in full.items()}}

    for ds, name in DATASETS:
        if ds not in pooled:
            continue
        p = pooled[ds]
        print(f"\n== {name}: {len(p['models'])} models, {p['memories']} memory-graphs; "
              f"mean full-graph stale {p['full']['stale_rate']:.3f}, "
              f"over-inv {p['full']['over_invalidation_rate']:.3f}")
        tot_s = sum(p["types"][t]["stale_events"] for t in TYPES) or 1
        tot_o = sum(p["types"][t]["over_events"] for t in TYPES) or 1
        print(f"{'type':22s} {'%mem':>6s} {'harm%':>6s} {'stale':>7s} {'%st':>5s} {'over':>6s} {'%ov':>5s}")
        for t in ["correct"] + TYPES:
            v = p["types"][t]
            n = v["memories"]
            print(f"{t:22s} {100 * n / p['memories']:6.1f} "
                  f"{(100 * v['harmful'] / n if n and t != 'correct' else 0):6.0f} "
                  f"{v['stale_events']:7d} {100 * v['stale_events'] / tot_s:5.0f} "
                  f"{v['over_events']:6d} {100 * v['over_events'] / tot_o:5.0f}")

    # LaTeX body: per type, % of memories and share of stale / over-invalidation events, per dataset
    print("\n% LaTeX rows: type & (%mem & %stale & %over) x datasets")
    for t in TYPES:
        cells = []
        for ds, _ in DATASETS:
            if ds not in pooled:
                cells += ["--"] * 3
                continue
            p = pooled[ds]
            tot_s = sum(p["types"][x]["stale_events"] for x in TYPES) or 1
            tot_o = sum(p["types"][x]["over_events"] for x in TYPES) or 1
            v = p["types"][t]
            cells += [f"{100 * v['memories'] / p['memories']:.1f}",
                      f"{100 * v['stale_events'] / tot_s:.0f}",
                      f"{100 * v['over_events'] / tot_o:.0f}"]
        print(f"{t} & " + " & ".join(cells) + r" \\")


if __name__ == "__main__":
    main()
