"""Ablation table for v0.8 on Gemma-4-12B: each ablation against the full system on the same
stores, with the paired bootstrap CI of the difference (scripts/paired_stats.py).

    uv run python scripts/ablation_table.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from paired_stats import compare, per_store  # noqa: E402

M = "gemma-4-12b-it"
BASE = {"long": f"long-v08-r3-{M}", "pw": f"pw-v08-r3-{M}", "stale": f"stale2-v08-{M}"}
ABLATIONS = [
    ("greedy", "greedy routing (no joint assignment)"),
    ("embedding-route", "embedding routing (no model call)"),
    ("one-order", "one option order"),
    ("one-sample", "one grounding sample"),
    ("no-reliability", "no source reliability"),
]


def main() -> None:
    print(f"{'ablation':40s} " + " ".join(f"{d:>28s}" for d in BASE))
    base_cells = []
    for ds, run in BASE.items():
        p = json.loads((Path("data/beliefgraph") / run / "results.json").read_text())["pooled"]["BeliefGraph"]
        base_cells.append(f"{p['final_balanced']:.3f}")
    print(f"{'full v0.8':40s} " + " ".join(f"{c:>28s}" for c in base_cells))
    for ab, name in ABLATIONS:
        cells = []
        for ds, run in BASE.items():
            r = Path("data/beliefgraph") / f"abl-{ab}-{ds}-{M}" / "results.json"
            if not r.exists():
                cells.append("--")
                continue
            c = compare(per_store(r.parent.name, "BeliefGraph"), per_store(run, "BeliefGraph"))
            cells.append(f"{c['bg']:.3f} {c['diff']:+.3f} [{c['lo']:+.3f},{c['hi']:+.3f}]")
        print(f"{name:40s} " + " ".join(f"{c:>28s}" for c in cells))


if __name__ == "__main__":
    main()
