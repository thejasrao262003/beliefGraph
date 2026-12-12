"""R1: derived memories on real dialogue (beliefbench.lme_derived), LongMemEval knowledge-update items.

    uv run --all-extras python scripts/run_lme_derived.py --provider modal --model gemma-4-12b-it \\
        --base-url "$URL" --run lme-derived-gemma-4-12b-it

Copy C3's raw cache (lme-ku-s-<model>) into the run first: fact extraction and update reading
replay, so only the write, whole-store and RAG calls are new. Scoring needs the gold labels
(scripts/lme_derived_packet.py); this script stores every method's decisions.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from beliefbench.lme_derived import DERIVED_VERSION, run_item
from beliefgraph.cache import CachedLLM
from beliefgraph.llm import PROVIDERS, make_llm


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="modal", choices=PROVIDERS)
    ap.add_argument("--model", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--data", default="data/external/longmemeval/longmemeval_s_cleaned.json")
    ap.add_argument("--distractors", type=int, default=-1)
    ap.add_argument("--only", nargs="*", default=[])
    ap.add_argument("--limit", type=int, default=0)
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
        r = run_item(cached, item, args.distractors, workers=args.workers)
        n = len(r["conclusions"])
        rev = {m: sum(v != "keep" for v in d.values()) for m, d in r["decisions"].items()}
        print(f"{r['question_id']}: {n} conclusions ({sum(c['on_anchor'] for c in r['conclusions'])} on anchor) "
              f"revised {rev} errors {len(r['errors'])}", flush=True)
        return r

    with ThreadPoolExecutor(max_workers=args.item_workers) as pool:
        rows = list(pool.map(one, items))
    summary = {"version": DERIVED_VERSION, "model": llm.model, "items": len(rows),
               "conclusions": sum(len(r["conclusions"]) for r in rows),
               "on_anchor": sum(c["on_anchor"] for r in rows for c in r["conclusions"]),
               "no_anchor": sum(r["anchor"] is None for r in rows),
               "decisions": {m: dict(Counter(v for r in rows for v in r["decisions"].get(m, {}).values()))
                             for m in ("BeliefGraph", "BeliefGraph + verify", "Whole store", "RAG")},
               "errors": sum(len(r["errors"]) for r in rows)}
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({"summary": summary, "items": rows}, indent=1, default=str))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
