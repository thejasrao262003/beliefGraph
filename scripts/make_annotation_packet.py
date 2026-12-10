"""Human validation packet for the gold labels (justifications and update readings).

Two kinds of items, drawn per dataset with a fixed seed:

- J items: a memory, the rule that produced it, and a set of facts. Half are a gold
  justification set; half are corrupted (a premise dropped, a distractor fact added, or a
  premise swapped for a distractor). Questions: Q1 "Do these facts, with the rule, establish the
  memory?" (yes/no); Q2 "Is every listed fact needed?" (yes/no).
- U items: an update and one stored fact, either the update's gold target or another fact from
  the same store. Question: Q3 "How does the update bear on the fact?" (retracts / supersedes /
  hedges / unrelated).

Writes ``packet.csv`` (give this to annotators, one copy each), ``key.json`` (keep it away from
annotators) and ``INSTRUCTIONS.md``. Score with scripts/score_annotation.py.

    uv run python scripts/make_annotation_packet.py --out data/annotation/v1
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from pathlib import Path

from beliefbench.beliefgraph_eval import gold_inputs, load_rendered

DATASETS = {
    "long": ["long-s300-p0", "long-s300-p1", "long-s300-p2", "long-s300-p3", "long-s300-p4"],
    "proofwriter": ["proofwriter-v1"],
    "stale": ["stale-v2"],
    "mquake": ["mquake-t-v1"],
}

INSTRUCTIONS = """# Annotation instructions

Open `packet.csv` in a spreadsheet. Fill only the answer columns (`Q1`, `Q2` or `Q3`); leave
the other columns as they are. Work alone: do not discuss items with the other annotator.
Judge from the text shown only, not from world knowledge. About 180 items, 1.5-2 hours.

## J items (`kind` = J)

You see a stored **memory**, the **rule** that produced it, and a numbered list of **facts**.

- **Q1** - Taken together, with the rule, do the listed facts establish the memory? Answer
  `yes` if every condition of the rule that the memory relies on is met by some listed fact;
  otherwise `no`.
- **Q2** - Is every listed fact needed for that? Answer `no` if at least one listed fact plays
  no part in meeting the rule's conditions; otherwise `yes`. (Answer Q2 even when Q1 is `no`:
  judge whether each listed fact is at least relevant to one of the rule's conditions.)

## U items (`kind` = U)

You see an **update** (new information that arrived later) and one stored **fact**.

- **Q3** - How does the update bear on the fact? One of:
  - `retracts` - the fact is declared false or withdrawn, with nothing in its place;
  - `supersedes` - the fact is replaced by a newer value (it was true, now something else is);
  - `hedges` - the update casts doubt on the fact without settling it;
  - `unrelated` - the update is about something else.

If an item is unclear, give your best answer and write a short note in `note`.
"""


def gold_rules(ev: dict) -> dict[str, str]:
    if "memory_policy" in ev:
        return dict(ev["memory_policy"])
    return {m: p for p, m in ev.get("policy_of", {}).items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/annotation/v1")
    ap.add_argument("--j-per-dataset", type=int, default=30)
    ap.add_argument("--u-per-dataset", type=int, default=15)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    rows, key = [], {}
    for ds, runs in DATASETS.items():
        pool = [x for r in runs for x in load_rendered(Path("data/rendered") / r)]
        jcands, ucands = [], []
        for si, (sv, ev, seed) in enumerate(pool):
            j, _, rd = gold_inputs(sv, ev, seed)
            text = {x["id"]: x["text"] for sec in ("evidence", "memories", "policies", "updates") for x in sv[sec]}
            rules = gold_rules(ev)
            facts = [e["id"] for e in sv["evidence"]]
            for m, sets in j.items():
                if m in rules and rules[m] in text:
                    for s in sets:
                        if s and all(x in text for x in s):
                            jcands.append((si, m, sorted(s), rules[m], text, facts, sets))
            for u, r in rd.items():
                if r.target in text and u in text:
                    ucands.append((si, u, r, text, facts))
        rng.shuffle(jcands)
        rng.shuffle(ucands)
        seen = set()
        picked = []
        for c in jcands:  # at most one J item per memory
            if (c[0], c[1]) not in seen:
                seen.add((c[0], c[1]))
                picked.append(c)
            if len(picked) == args.j_per_dataset:
                break
        for n, (si, m, s, rule, text, facts, sets) in enumerate(picked):
            used = {x for st in sets for x in st}
            distract = [f for f in facts if f not in used]
            kind = "gold" if n % 2 == 0 else rng.choice(["drop", "add", "swap"])
            shown = list(s)
            if kind == "drop" and len(shown) < 2:
                kind = "add"  # dropping the only premise would leave an empty list
            if kind in ("add", "swap") and not distract:
                kind = "gold"
            if kind == "drop":
                shown.remove(rng.choice(shown))
            elif kind == "add":
                shown.append(rng.choice(distract))
            elif kind == "swap":
                shown[rng.randrange(len(shown))] = rng.choice(distract)
            rng.shuffle(shown)
            # Q1: the shown facts contain some gold set. Q2: every shown fact is a gold premise
            q1 = any(set(st) <= set(shown) for st in sets)
            q2 = set(shown) <= used
            iid = f"{ds}-J{n:02d}"
            rows.append({"item": iid, "kind": "J", "memory": text[m], "rule": text[rule],
                         "facts": "\n".join(f"{i + 1}. {text[f]}" for i, f in enumerate(shown)),
                         "update": "", "fact": "", "Q1": "", "Q2": "", "Q3": "", "note": ""})
            key[iid] = {"dataset": ds, "store": si, "memory": m, "shown": shown, "gold_sets": sets,
                        "corruption": kind, "Q1": "yes" if q1 else "no", "Q2": "yes" if q2 else "no"}
        for n, (si, u, r, text, facts) in enumerate(ucands[: args.u_per_dataset]):
            target = r.target
            if n % 3 == 2:  # a third of U items pair the update with another fact
                others = [f for f in facts if f != target]
                if others:
                    target = rng.choice(others)
            iid = f"{ds}-U{n:02d}"
            ans = r.relation if target == r.target else "unrelated"
            rows.append({"item": iid, "kind": "U", "memory": "", "rule": "", "facts": "",
                         "update": text[u], "fact": text[target], "Q1": "", "Q2": "", "Q3": "", "note": ""})
            key[iid] = {"dataset": ds, "store": si, "update": u, "fact": target, "gold_target": r.target,
                        "Q3": ans}
    rng.shuffle(rows)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "packet.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (out / "key.json").write_text(json.dumps(key, indent=1))
    (out / "INSTRUCTIONS.md").write_text(INSTRUCTIONS)
    from collections import Counter

    print(len(rows), "items;", Counter(k["dataset"] for k in key.values()))
    print("J corruptions:", Counter(k["corruption"] for k in key.values() if "corruption" in k))
    print("Q1:", Counter(k["Q1"] for k in key.values() if "Q1" in k), "Q2:", Counter(k["Q2"] for k in key.values() if "Q2" in k))
    print("Q3:", Counter(k["Q3"] for k in key.values() if "Q3" in k))


if __name__ == "__main__":
    main()
