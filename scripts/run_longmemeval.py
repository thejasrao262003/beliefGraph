"""C3: LongMemEval knowledge-update questions (beliefbench.longmemeval).

    uv run --all-extras python scripts/run_longmemeval.py --provider modal --model gemma-4-12b-it \\
        --base-url "$URL" --distractors 8 --run lme-ku-d8-gemma-4-12b-it

Data: data/external/longmemeval/longmemeval_s_cleaned.json (MIT, huggingface.co/datasets/
xiaowu0162/longmemeval-cleaned). Every call is cached under data/beliefgraph/<run>/raw.
"""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scipy.stats import binomtest

from beliefbench.longmemeval import LME_VERSION, run_item
from beliefgraph.cache import CachedLLM
from beliefgraph.llm import PROVIDERS, make_llm

METHODS = ("BeliefGraph", "BeliefGraph (current only)", "Append-only", "Full history")


def mcnemar(a: list[bool], b: list[bool]) -> dict:
    """Exact McNemar test on paired correctness (questions where exactly one method is right)."""
    w = sum(x and not y for x, y in zip(a, b))
    l = sum(y and not x for x, y in zip(a, b))
    p = binomtest(w, w + l, 0.5).pvalue if w + l else 1.0
    return {"wins": w, "losses": l, "p": p}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="modal", choices=PROVIDERS)
    ap.add_argument("--model", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--data", default="data/external/longmemeval/longmemeval_s_cleaned.json")
    ap.add_argument("--distractors", type=int, default=-1,
                    help="non-answer sessions added from each haystack; -1: all (standard S setting)")
    ap.add_argument("--history-chars", type=int, default=120_000, help="full-history baseline: most recent sessions within this")
    ap.add_argument("--only", nargs="*", default=[], help="question ids (smoke tests)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--item-workers", type=int, default=8)
    ap.add_argument("--workers", type=int, default=8, help="calls in flight per question")
    ap.add_argument("--max-output-tokens", type=int, default=2000)
    ap.add_argument("--run", required=True)
    args = ap.parse_args()
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    items = [x for x in json.loads(Path(args.data).read_text()) if x["question_type"] == "knowledge-update"]
    if args.only:
        items = [x for x in items if x["question_id"] in set(args.only)]
    if args.limit:
        items = items[: args.limit]
    out = Path("data/beliefgraph") / args.run
    llm = make_llm(args.provider, model=args.model, base_url=args.base_url, max_output_tokens=args.max_output_tokens,
                   max_calls=10**6)
    cached = CachedLLM(llm, out / "raw")

    def one(item):
        r = run_item(cached, item, args.distractors, workers=args.workers, history_chars=args.history_chars)
        print(f"{r['question_id']}: facts {r['facts']} superseded {r['superseded']} | "
              + " ".join(f"{m} {int(r['methods'][m]['correct'])}" for m in METHODS), flush=True)
        return r

    with ThreadPoolExecutor(max_workers=args.item_workers) as pool:
        rows = list(pool.map(one, items))
    acc = {m: sum(r["methods"][m]["correct"] for r in rows) / len(rows) for m in METHODS}
    corr = {m: [r["methods"][m]["correct"] for r in rows] for m in METHODS}
    summary = {"version": LME_VERSION, "model": llm.model, "distractors": args.distractors,
               "history_chars": args.history_chars, "questions": len(rows),
               "accuracy": acc,
               "vs": {m: mcnemar(corr["BeliefGraph"], corr[m]) for m in METHODS[1:]},
               "facts_mean": sum(r["facts"] for r in rows) / len(rows),
               "superseded_mean": sum(r["superseded"] for r in rows) / len(rows),
               "errors": sum(len(r["errors"]) for r in rows)}
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({"summary": summary, "items": rows}, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
