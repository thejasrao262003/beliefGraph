"""C2: does revision help an end task? Probe questions answered from each method's memory.

After the last update of a store, every memory of an updated scenario becomes one yes/no
question a user might ask (written once by the model, shared by every method). The question is
answered from the ``k`` items nearest to it: memories and facts, updates included, each fact with
the date it was learned. Methods differ only in how their memories are labelled:

- a memory the method revised away (withdraw, recompute, supersede) is kept but marked as no
  longer supported, as in the LongMemEval study, where labelled history beat deletion;
- a memory the method marked uncertain is marked uncertain;
- append-only memory carries no labels: the answering model must notice the updates itself.

Gold answers follow the gold action: keep -> "yes"; withdraw, recompute, supersede -> "no"
(the stated conclusion can no longer be relied on); uncertain -> "unsure". Retrieval ranks the
unlabelled texts, so every method sees the same items for a question.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from beliefbench.schema import Action
from beliefgraph.core import _load_json

PROBE_VERSION = "probe-qa-v1"

QUESTION_PROMPT = """\
You help test a personal assistant's memory. Below is one conclusion the assistant drew earlier. \
Write one yes/no question a user could ask the assistant whose answer is "yes" exactly when this \
conclusion still holds. Ask about the conclusion itself in plain words; do not mention the \
assistant's reasons, sources or the word "memory".

OUTPUT: a single JSON object, no prose: {"question": "<question>"}
"""

ANSWER_PROMPT = """\
You are a personal assistant. Answer the user's yes/no question about the current situation \
from what you know, listed below: facts with the date each was learned and the source it came \
from, and conclusions you drew earlier (some carry a note added when they were revised). Later \
facts may change or cancel earlier ones.

Answer "yes" if it is currently true and supported, "no" if it is no longer true or no longer \
supported by what you know, "unsure" if it now depends on information that is doubtful or \
unverified.

OUTPUT: a single JSON object, no prose: {"answer": "yes" | "no" | "unsure"}
"""

GOLD_ANSWER = {Action.KEEP: "yes", Action.WITHDRAW: "no", Action.RECOMPUTE: "no", Action.SUPERSEDE: "no",
               Action.UNCERTAIN: "unsure"}
LABEL = {"no": " (Revised: no longer supported by later information.)",
         "unsure": " (Revised: uncertain, now rests on doubtful information.)"}
ANSWERS = ("yes", "no", "unsure")


def question_for(llm, sid: str, memory: dict) -> str | None:
    try:
        q = _load_json(llm(QUESTION_PROMPT, json.dumps({"conclusion": memory["text"]}), f"{sid} probeq.{memory['id']}"))
        q = (q.get("question") or "").strip()
        return q or None
    except Exception:  # noqa: BLE001 -- a memory without a question is skipped and counted
        return None


def context_lines(view: dict, ids: list[str], actions: dict | None) -> list[str]:
    """The retrieved items, facts by date first, then memories with the method's labels."""
    facts = {x["id"]: x for x in view["evidence"] + view["updates"]}
    mems = {m["id"]: m for m in view["memories"]}
    out = [f"[{facts[i].get('observed', '')}, {facts[i].get('source', '')}] {facts[i]['text']}"
           for i in sorted((i for i in ids if i in facts), key=lambda i: facts[i].get("observed", ""))]
    for i in ids:
        if i in mems:
            a = GOLD_ANSWER.get((actions or {}).get(i, Action.KEEP), "yes")
            out.append(f"[earlier conclusion] {mems[i]['text']}{LABEL.get(a, '')}")
    return out


def answer(llm, note: str, question: str, lines: list[str]) -> str | None:
    msg = json.dumps({"what_you_know": lines, "question": question}, indent=1)
    try:
        a = str(_load_json(llm(ANSWER_PROMPT, msg, note)).get("answer") or "").strip().lower()
    except Exception:  # noqa: BLE001
        return None
    return a if a in ANSWERS else None


def probe_store(llm, view: dict, focus: list[str], gold: dict, versions: dict[str, dict | None], sid: str,
                k: int = 12, workers: int = 8) -> dict:
    """Ask every focus memory's question under each version of the memory; per-question results."""
    from beliefgraph.retrieve import DenseIndex

    mems = {m["id"]: m for m in view["memories"]}
    focus = [m for m in focus if m in mems and m in gold]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        qs = dict(zip(focus, pool.map(lambda m: question_for(llm, sid, mems[m]), focus)))
    items = [(x["id"], x["text"]) for x in view["evidence"] + view["updates"] + view["memories"]]
    idx = DenseIndex(items)
    asked = [m for m in focus if qs[m]]
    near = {m: idx.rank(qs[m])[:k] for m in asked}
    jobs = [(name, m) for name, acts in versions.items() if acts is not None for m in asked]

    def run(job):
        name, m = job
        lines = context_lines(view, near[m], versions[name])
        return job, answer(llm, f"{sid} probea.{m}", qs[m], lines)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        got = dict(pool.map(run, jobs))
    rows = [{"memory": m, "question": qs[m], "gold": GOLD_ANSWER[gold[m]],
             "answers": {name: got[(name, m)] for name in versions if versions[name] is not None}} for m in asked]
    return {"version": PROBE_VERSION, "unasked": [m for m in focus if not qs[m]], "rows": rows}


def balanced(rows: list[dict], name: str) -> float | None:
    """Mean per-gold-class accuracy of one method over the rows (unanswered counts as wrong)."""
    per = {}
    for r in rows:
        per.setdefault(r["gold"], []).append(r["answers"].get(name) == r["gold"])
    return sum(sum(v) / len(v) for v in per.values()) / len(per) if per else None
