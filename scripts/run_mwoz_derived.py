"""R2: derived conclusions on real MultiWOZ 2.2 dialogues with database gold (beliefbench.mwoz_derived).

    uv run --all-extras python scripts/run_mwoz_derived.py --provider modal --model gemma-4-12b-it \\
        --base-url "$URL" --run mwoz-derived-gemma-4-12b-it [--smoke 20]

Data: data/external/multiwoz/{test,dev}/dialogues_*.json and db/*_db.json from the MultiWOZ
repository (MIT). ``--smoke N`` runs the first N/2 dialogues with a change and N/2 without.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from beliefbench.mwoz_derived import MWOZ_VERSION, load_db, load_dialogues, run_dialogue, score, select
from beliefgraph.cache import CachedLLM
from beliefgraph.llm import PROVIDERS, make_llm

METHODS = ("BeliefGraph", "BeliefGraph + verify", "Whole store", "RAG", "Whole dialogue", "Append-only")


def bootstrap(rows, method, n=2000, seed=0):
    rng = random.Random(seed)
    vals = sorted(score([rng.choice(rows) for _ in rows], method)["balanced"] for _ in range(n))
    return vals[int(0.025 * n)], vals[int(0.975 * n)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="modal", choices=PROVIDERS)
    ap.add_argument("--model", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--data", default="data/external/multiwoz")
    ap.add_argument("--splits", nargs="*", default=["test", "dev"])
    ap.add_argument("--smoke", type=int, default=0)
    ap.add_argument("--item-workers", type=int, default=8)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-output-tokens", type=int, default=2000)
    ap.add_argument("--run", required=True)
    args = ap.parse_args()
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    db = load_db(args.data)
    dialogues = {d["dialogue_id"]: d for d in load_dialogues(args.data, tuple(args.splits))}
    sel = select(list(dialogues.values()), db)
    if args.smoke:
        pos = [r for r in sel if any(c["gold"] == "change" for c in r["conclusions"])]
        neg = [r for r in sel if not any(c["gold"] == "change" for c in r["conclusions"])]
        sel = pos[: args.smoke // 2] + neg[: args.smoke - args.smoke // 2]
    out = Path("data/beliefgraph") / args.run
    llm = make_llm(args.provider, model=args.model, base_url=args.base_url, max_output_tokens=args.max_output_tokens,
                   max_calls=10**6)
    cached = CachedLLM(llm, out / "raw")

    def one(r):
        res = run_dialogue(cached, dialogues[r["dialogue_id"]], r["conclusions"], workers=args.workers)
        gold = Counter(c["gold"] for c in res["conclusions"])
        rev = {m: sum(v != "keep" for v in d.values()) for m, d in res["decisions"].items() if m != "Append-only"}
        print(f"{res['dialogue_id']}: {res['facts']} facts {len(res['events'])} events gold {dict(gold)} "
              f"revised {rev} errors {len(res['errors'])}", flush=True)
        return res

    with ThreadPoolExecutor(max_workers=args.item_workers) as pool:
        rows = list(pool.map(one, sel))
    summary = {"version": MWOZ_VERSION, "model": llm.model, "dialogues": len(rows),
               "conclusions": dict(Counter(c["gold"] for r in rows for c in r["conclusions"])),
               "facts": sum(r["facts"] for r in rows), "events": sum(len(r["events"]) for r in rows),
               "errors": sum(len(r["errors"]) for r in rows),
               "uses_empty": sum(not c["uses"] for r in rows for c in r["conclusions"]),
               "scores": {m: {**score(rows, m), "ci95": bootstrap(rows, m)} for m in METHODS}}
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({"summary": summary, "items": rows}, indent=1, default=str))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
