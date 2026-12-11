"""D3 summary: per-update latency and tokens of each method, from an uncached sequential run.

Every call of a ``latency-*`` run was made fresh, one request at a time (``--workers 1``), and
its wall time, input and output tokens are in the raw records. The network round trip to the
server (median of ``--rtt`` samples, one per line) is subtracted from every call. Per update:
BeliefGraph's read of that update, the whole-store call and the RAG call. BeliefGraph's graph
build is a one-time cost per memory, reported separately (sum of call times: an upper bound on
its wall time, since a memory's samples run concurrently).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics as st
from collections import defaultdict
from pathlib import Path

PER_UPDATE = {"BeliefGraph read": re.compile(r"^read\w*\.u_"), "Whole store": re.compile(r"^direct\d+$"),
              "RAG": re.compile(r"^rag\d+$")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--rtt", required=True)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    rtt = st.median(float(x) for x in Path(args.rtt).read_text().split())
    print(f"network round trip (median of /models): {rtt:.3f}s, subtracted from every call")
    out = {"rtt_s": rtt, "runs": {}}
    for run in args.runs:
        raw = Path("data/beliefgraph") / run / "raw"
        calls = defaultdict(list)
        build = defaultdict(float)
        build_tok = defaultdict(lambda: [0, 0])
        n_mem = json.loads((raw.parent / "results.json").read_text())["sizes"]
        for f in raw.glob("*.json"):
            rec = json.loads(f.read_text())
            store, stage = rec["note"].split(" ", 1)
            u = rec.get("usage") or {}
            s = max(0.0, (u.get("seconds") or 0) - rtt)
            row = (s, u.get("input_tokens") or 0, u.get("output_tokens") or 0)
            kind = next((k for k, rx in PER_UPDATE.items() if rx.match(stage)), None)
            if kind:
                calls[kind].append(row)
            else:
                build[store] += s
                build_tok[store][0] += row[1]
                build_tok[store][1] += row[2]
        mems = sum(v["memories"] for v in n_mem.values())
        res = {k: {"calls": len(v), "median_s": st.median(x[0] for x in v), "mean_s": st.mean(x[0] for x in v),
                   "p90_s": sorted(x[0] for x in v)[int(0.9 * (len(v) - 1))],
                   "mean_in": st.mean(x[1] for x in v), "mean_out": st.mean(x[2] for x in v)} for k, v in calls.items() if v}
        res["Build (one-time)"] = {"stores": len(build), "memories": mems,
                                   "sum_s_per_memory": sum(build.values()) / mems,
                                   "in_tok_per_memory": sum(t[0] for t in build_tok.values()) / mems,
                                   "out_tok_per_memory": sum(t[1] for t in build_tok.values()) / mems}
        out["runs"][run] = res
        print(run)
        for k, v in res.items():
            print("   ", k, {a: (round(b, 2) if isinstance(b, float) else b) for a, b in v.items()})
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
