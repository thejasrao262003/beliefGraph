"""Paired statistics over stores: BeliefGraph against each baseline on the same stores.

For every (run, baseline) pair: the mean per-store balanced accuracy of both methods, the mean
difference with a paired bootstrap 95% CI (stores resampled, 10,000 draws, fixed seed), the
Wilcoxon signed-rank p-value, wins/ties/losses, and Holm-adjusted p-values over all comparisons
printed together. Stores where either method's balanced accuracy is undefined are left out,
as in the pooled numbers.

    uv run python scripts/paired_stats.py --runs long-v08-r3-gemma-4-12b-it pw-v08-r3-gemma-4-12b-it
    uv run python scripts/paired_stats.py --runs long-v08-r3-gemma-4-12b-it \
        --external Mem0=long-mem0-gemma-4-12b-it Graphiti=long-graphiti-gemma-4-12b-it
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
from scipy.stats import wilcoxon

ROOT = Path("data/beliefgraph")


def per_store(run: str, method: str) -> dict[str, float]:
    sizes = json.loads((ROOT / run / "results.json").read_text())["sizes"]
    return {k: v["final"][method]["balanced"] for k, v in sizes.items()
            if method in v["final"] and v["final"][method].get("balanced") is not None}


def compare(a: dict[str, float], b: dict[str, float], draws: int = 10_000, seed: int = 0) -> dict:
    keys = sorted(set(a) & set(b))
    x, y = np.array([a[k] for k in keys]), np.array([b[k] for k in keys])
    d = x - y
    rng = np.random.default_rng(seed)
    boot = d[rng.integers(0, len(d), size=(draws, len(d)))].mean(axis=1)
    p = wilcoxon(x, y).pvalue if np.any(d != 0) else 1.0
    return {"n": len(keys), "bg": x.mean(), "base": y.mean(), "diff": d.mean(),
            "lo": np.percentile(boot, 2.5), "hi": np.percentile(boot, 97.5), "p": p,
            "w": int((d > 0).sum()), "t": int((d == 0).sum()), "l": int((d < 0).sum())}


def holm(ps: list[float]) -> list[float]:
    order = sorted(range(len(ps)), key=lambda i: ps[i])
    adj, running = [0.0] * len(ps), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(ps) - rank) * ps[i]))
        adj[i] = running
    return adj


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", nargs="+", required=True, help="run_stream runs (BeliefGraph + its baselines)")
    ap.add_argument("--baselines", nargs="+", default=["LLM-direct", "LLM-RAG"])
    ap.add_argument("--external", nargs="*", default=[], help="Method=run, compared against the first --runs run")
    ap.add_argument("--json", default=None, help="also write the rows here")
    args = ap.parse_args()

    rows = []
    for run in args.runs:
        bg = per_store(run, "BeliefGraph")
        for m in args.baselines:
            base = per_store(run, m)
            if base:
                rows.append({"run": run, "baseline": m, **compare(bg, base)})
    for spec in args.external:
        m, run = spec.split("=", 1)
        rows.append({"run": f"{args.runs[0]} vs {run}", "baseline": m,
                     **compare(per_store(args.runs[0], "BeliefGraph"), per_store(run, m))})
    for r, p in zip(rows, holm([r["p"] for r in rows])):
        r["p_holm"] = p
    print(f"{'run':44s} {'baseline':10s} {'n':>3s} {'BG':>6s} {'base':>6s} {'diff':>7s} {'95% CI':>17s} "
          f"{'W/T/L':>9s} {'p':>9s} {'p_holm':>9s}")
    for r in rows:
        print(f"{r['run'][:44]:44s} {r['baseline']:10s} {r['n']:3d} {r['bg']:6.3f} {r['base']:6.3f} "
              f"{r['diff']:+7.3f} [{r['lo']:+.3f}, {r['hi']:+.3f}] {r['w']:3d}/{r['t']:2d}/{r['l']:2d} "
              f"{r['p']:9.2e} {r['p_holm']:9.2e}")
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=1, default=float))


if __name__ == "__main__":
    main()
