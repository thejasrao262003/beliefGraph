"""Score the human validation packet (scripts/make_annotation_packet.py).

For each question: Cohen's kappa between the two annotators, each annotator's agreement with
the key, and, on the uncorrupted items, how often both annotators accept the gold label
(the number that validates the benchmark). Broken down by dataset.

    uv run python scripts/score_annotation.py --key data/annotation/v1/key.json A.csv B.csv
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, defaultdict


def kappa(a: list[str], b: list[str]) -> float:
    n = len(a)
    if n == 0:
        return float("nan")
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def load(path: str) -> dict[str, dict]:
    with open(path, newline="") as f:
        return {r["item"]: {q: r[q].strip().lower() for q in ("Q1", "Q2", "Q3")} for r in csv.DictReader(f)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", required=True)
    ap.add_argument("annotators", nargs=2)
    args = ap.parse_args()
    key = json.loads(open(args.key).read())
    A, B = (load(p) for p in args.annotators)
    for q in ("Q1", "Q2", "Q3"):
        groups = defaultdict(list)
        for iid, k in key.items():
            if q in k and A.get(iid, {}).get(q) and B.get(iid, {}).get(q):
                groups[k["dataset"]].append(iid)
                groups["all"].append(iid)
        print(f"\n{q}")
        print(f"{'dataset':12s} {'n':>4s} {'kappa':>6s} {'A=key':>6s} {'B=key':>6s} {'gold ok':>8s}")
        for ds, ids in sorted(groups.items(), key=lambda x: x[0] != "all"):
            a = [A[i][q] for i in ids]
            b = [B[i][q] for i in ids]
            g = [key[i][q] for i in ids]
            # uncorrupted items: J items shown as gold, U items paired with their gold target
            clean = [i for i in ids if key[i].get("corruption", "gold") == "gold"
                     and key[i].get("fact", key[i].get("gold_target")) == key[i].get("gold_target")]
            ok = sum(A[i][q] == key[i][q] and B[i][q] == key[i][q] for i in clean)
            print(f"{ds:12s} {len(ids):4d} {kappa(a, b):6.2f} {sum(x == y for x, y in zip(a, g)) / len(ids):6.2f} "
                  f"{sum(x == y for x, y in zip(b, g)) / len(ids):6.2f} "
                  f"{(ok / len(clean) if clean else float('nan')):8.2f}")


if __name__ == "__main__":
    main()
