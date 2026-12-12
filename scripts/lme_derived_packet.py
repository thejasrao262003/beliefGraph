"""R1 gold labels: build the blind annotation packet, then score methods against the labels.

    python scripts/lme_derived_packet.py packet --run lme-derived-gemma-4-12b-it --out data/annotation/r1
    python scripts/lme_derived_packet.py score  --run lme-derived-gemma-4-12b-it --labels data/annotation/r1/a.csv data/annotation/r1/b.csv

The packet shows, per conclusion: the old and new evidence turns LongMemEval marks (has_answer),
the conclusion with its write date and the later facts nearest to it. It never shows a method's
decision, the facts the conclusion was written from (BeliefGraph's input) or which conclusions
were written on the anchor.
Labels: keep (still holds at the question date), revise (wrong or outdated), uncertain.

Scoring is binary, keep vs change (revise or uncertain): an annotator pair's agreed label is gold,
disagreements go to a third label file if given (else they are dropped and counted). Reported per
method: balanced accuracy over gold classes, and an exact McNemar test against BeliefGraph on
per-conclusion correctness.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from pathlib import Path

from scipy.stats import binomtest

FIELDS = ["uid", "written", "conclusion", "old_evidence", "new_evidence", "later_facts", "label", "note"]


def packet(run: str, out: Path, seed: int = 0) -> None:
    r = json.loads((Path("data/beliefgraph") / run / "results.json").read_text())
    rows = []
    for it in r["items"]:
        for c in it["conclusions"]:
            rows.append({"uid": f"{it['question_id']}:{c['id']}", "written": (it["anchor"] or {}).get("observed", ""),
                         "conclusion": c["text"],
                         "old_evidence": it["old_turn"][:1500], "new_evidence": it["new_turn"][:1500],
                         "later_facts": "\n".join(c.get("later_facts", [])), "label": "", "note": ""})
    random.Random(seed).shuffle(rows)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "packet.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} conclusions -> {out / 'packet.csv'}")


def _labels(path: str) -> dict[str, str]:
    with open(path, newline="") as f:
        return {r["uid"]: r["label"].strip().lower() for r in csv.DictReader(f) if r.get("label", "").strip()}


def _binary(x: str) -> str:
    return "keep" if x == "keep" else "change"


def score(run: str, label_files: list[str], json_out: str | None) -> None:
    r = json.loads((Path("data/beliefgraph") / run / "results.json").read_text())
    a, b = _labels(label_files[0]), _labels(label_files[1])
    third = _labels(label_files[2]) if len(label_files) > 2 else {}
    both = sorted(set(a) & set(b))
    agree = sum(_binary(a[u]) == _binary(b[u]) for u in both)
    po = agree / len(both)
    pa = sum(_binary(a[u]) == "keep" for u in both) / len(both)
    pb = sum(_binary(b[u]) == "keep" for u in both) / len(both)
    pe = pa * pb + (1 - pa) * (1 - pb)
    kappa = (po - pe) / (1 - pe) if pe < 1 else 1.0
    gold, dropped = {}, 0
    for u in both:
        x, y = _binary(a[u]), _binary(b[u])
        if x == y:
            gold[u] = x
        elif u in third:
            gold[u] = _binary(third[u])
        else:
            dropped += 1
    methods = ("BeliefGraph", "BeliefGraph + verify", "Whole store", "RAG", "Append-only")
    pred = {m: {} for m in methods}
    on_anchor = {}
    for it in r["items"]:
        for c in it["conclusions"]:
            u = f"{it['question_id']}:{c['id']}"
            on_anchor[u] = c["on_anchor"]
            for m in methods:
                pred[m][u] = _binary(it["decisions"].get(m, {}).get(c["id"], "keep"))
    us = [u for u in gold if u in pred["BeliefGraph"]]

    def bal(m):
        per = {}
        for u in us:
            per.setdefault(gold[u], []).append(pred[m][u] == gold[u])
        return {k: sum(v) / len(v) for k, v in per.items()} | {"balanced": sum(sum(v) / len(v) for v in per.values()) / len(per)}

    res = {"run": run, "labelled": len(both), "kappa": kappa, "agreement": po, "gold": len(us), "dropped": dropped,
           "gold_change": sum(gold[u] == "change" for u in us),
           "gold_change_on_anchor": sum(gold[u] == "change" and on_anchor[u] for u in us),
           "gold_change_off_anchor": sum(gold[u] == "change" and not on_anchor[u] for u in us),
           "methods": {m: bal(m) for m in methods}, "vs": {}}
    for m in methods[1:]:
        w = sum(pred["BeliefGraph"][u] == gold[u] and pred[m][u] != gold[u] for u in us)
        l = sum(pred[m][u] == gold[u] and pred["BeliefGraph"][u] != gold[u] for u in us)
        res["vs"][m] = {"wins": w, "losses": l, "p": binomtest(w, w + l, 0.5).pvalue if w + l else 1.0}
    print(json.dumps(res, indent=1))
    if json_out:
        Path(json_out).write_text(json.dumps(res, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["packet", "score"])
    ap.add_argument("--run", required=True)
    ap.add_argument("--out", default="data/annotation/r1")
    ap.add_argument("--labels", nargs="*", default=[])
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    if args.cmd == "packet":
        packet(args.run, Path(args.out))
    else:
        score(args.run, args.labels, args.json)


if __name__ == "__main__":
    main()
