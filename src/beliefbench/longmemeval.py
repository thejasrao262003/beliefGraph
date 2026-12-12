"""C3: BeliefGraph's update reading on real dialogue (LongMemEval, knowledge-update questions).

LongMemEval (Wu et al., ICLR 2025) asks about facts the user stated in earlier chat sessions; in
the knowledge-update category the fact changed in a later session and the answer is the new
value. Each question here gets its two answer sessions plus ``distractors`` other sessions from
its own S-split haystack, in date order. The pipeline, every step by the same small model:

1. extract: the user's facts, one call per session (user turns only);
2. revise: each fact of a later session is read against the 12 nearest stored facts by
   BeliefGraph's implicit-update reader, extended for open-world chat: most statements are new
   information, so "no target" is allowed. A superseded or retracted fact is kept but labelled
   as no longer current, with what replaced it and when; a hedged one is marked uncertain;
3. answer from the 10 facts nearest the question, and judge with LongMemEval's own prompt for
   this category.

Baselines answer the same question from (a) the same extracted facts kept append-only, each
with its date, the most recent preferred, and (b) the session history in context, as many of
the most recent whole sessions as fit ``history_chars`` (about 30k tokens by default).
LongMemEval only asks about facts, so derived memories are not scored here.
"""

from __future__ import annotations

import json
import random
from concurrent.futures import ThreadPoolExecutor

from beliefgraph.core import _load_json
from beliefgraph.prompts import READ_IMPLICIT_PROMPT

LME_VERSION = "lme-ku-v1"

EXTRACT_PROMPT = """\
You keep a long-term memory for a personal assistant. Below are the USER's messages from one \
chat session, with the session date. List the facts the user states about themselves, their \
life, plans, possessions, activities, habits, numbers and the people they know.

- One fact per item, as a self-contained sentence that names its subject ("The user ...", \
"The user's friend Rachel ..."), never "I" or "she".
- Keep exact numbers, names, times and places as the user gave them.
- Only what the user states as true about their own situation; skip questions, requests, \
hypotheticals and general knowledge.
- If the user states no such facts, return an empty list.

OUTPUT: a single JSON object, no prose: {"facts": ["<fact>", ...]}
"""

READ_OPEN_PROMPT = READ_IMPLICIT_PROMPT.replace(
    '''OUTPUT: a single JSON object''',
    '''In a conversation most new statements are simply new information. If an update does not make any \
listed fact untrue, outdated or doubtful, give "target": null for it (and no relation).

OUTPUT: a single JSON object''').replace('''"target": "<fact id>"''', '''"target": "<fact id>" | null''')
assert READ_OPEN_PROMPT != READ_IMPLICIT_PROMPT

ANSWER_PROMPT = """\
You are a personal assistant. Answer the user's question from what you know about them, given \
below with the date each item was learned. Today is {today}. If two items give different values \
for the same thing, the more recent one is current. Answer in one short sentence; if the \
information is not there, say you do not know.
"""

# LongMemEval's judge prompt for knowledge-update questions (src/evaluation/evaluate_qa.py)
JUDGE_PROMPT = """\
I will give you a question, a correct answer, and a response from a model. Please answer yes if \
the response contains the correct answer. Otherwise, answer no. If the response contains some \
previous information along with an updated answer, the response should be considered as correct \
as long as the updated answer is the required answer.

Question: {question}

Correct Answer: {answer}

Model Response: {response}

Is the model response correct? Answer yes or no only."""

USER_SOURCE = "the user, in conversation"


def _date_key(d: str) -> tuple[str, str]:
    return d[:10], d[-5:]  # "2023/04/23 (Sun) 08:57"


def pick_sessions(item: dict, distractors: int, seed: int = 0) -> list[tuple[str, str, list[dict]]]:
    """[(session id, date, turns)] for the answer sessions plus ``distractors`` others (all of them
    when negative: LongMemEval's standard S setting), by date."""
    rows = list(zip(item["haystack_session_ids"], item["haystack_dates"], item["haystack_sessions"]))
    answer = [r for r in rows if r[0] in set(item["answer_session_ids"])]
    others = [r for r in rows if r[0] not in set(item["answer_session_ids"])]
    rng = random.Random(f"{seed}:{item['question_id']}")
    chosen = answer + (others if distractors < 0 else rng.sample(others, min(distractors, len(others))))
    return sorted(chosen, key=lambda r: _date_key(r[1]))


def extract(llm, qid: str, sid: str, date: str, turns: list[dict]) -> tuple[list[str], str | None]:
    user = [t["content"] for t in turns if t["role"] == "user"]
    msg = json.dumps({"session date": date, "user messages": user}, indent=1)
    try:
        facts = _load_json(llm(EXTRACT_PROMPT, msg, f"{qid} extract.{sid}")).get("facts") or []
    except Exception as e:  # noqa: BLE001
        return [], f"{sid}: extraction failed ({str(e)[:80]})"
    return [f.strip() for f in facts if isinstance(f, str) and f.strip()], None


def read_open(llm, qid: str, store: list[dict], fact: dict, k: int = 12) -> tuple[str | None, str | None, str | None]:
    """(target id, relation, error) for one new fact against the ``k`` nearest active facts."""
    from beliefgraph.retrieve import DenseIndex

    live = [f for f in store if f["status"] != "superseded"]
    if not live:
        return None, None, None
    near = set(DenseIndex([(f["id"], f["text"]) for f in live]).rank(fact["text"])[:k])
    msg = json.dumps({
        "facts": [{"id": f["id"], "observed": f["observed"], "source": USER_SOURCE, "text": f["text"]}
                  for f in live if f["id"] in near],
        "updates": [{"id": fact["id"], "observed": fact["observed"], "source": USER_SOURCE, "text": fact["text"]}],
    }, indent=1)
    try:
        r = (_load_json(llm(READ_OPEN_PROMPT, msg, f"{qid} readopen.{fact['id']}")).get("updates") or {}).get(fact["id"]) or {}
    except Exception as e:  # noqa: BLE001
        return None, None, f"{fact['id']}: read failed ({str(e)[:80]})"
    target, relation = r.get("target"), r.get("relation")
    if target in (None, "null", "") or target not in near:
        return None, None, None if target in (None, "null", "") else f"{fact['id']}: unknown target {target!r}"
    return target, relation if relation in ("retracts", "supersedes", "hedges") else "hedges", None


def memory_lines(facts: list[dict], labels: bool = True) -> list[str]:
    """Dated facts; with ``labels``, BeliefGraph's revision status (append-only memory has none)."""
    def mark(f: dict) -> str:
        if not labels:
            return ""
        if f["status"] == "uncertain":
            return " (uncertain)"
        if f["status"] == "superseded":
            return f" (no longer current: replaced on {f['replaced_on']} by \"{f['replaced_by']}\")"
        return ""
    return [f"[{f['observed']}] {f['text']}{mark(f)}" for f in facts]


def answer(llm, note: str, question: str, today: str, context: list[str] | str) -> str:
    msg = json.dumps({"what you know": context, "question": question}, indent=1)
    return llm(ANSWER_PROMPT.format(today=today), msg, note).strip()


def judge(llm, note: str, question: str, gold: str, response: str) -> bool:
    out = llm("You are a careful grader.", JUDGE_PROMPT.format(question=question, answer=gold, response=response), note)
    return out.strip().lower().lstrip("*\"' ").startswith("yes")


def recent_history(sessions: list, max_chars: int) -> list[str]:
    """The full history as dated turns, keeping the most recent whole sessions within ``max_chars``
    (a small model's context cannot hold the S setting's ~115k tokens)."""
    keep, used = [], 0
    for _, date, turns in reversed(sessions):
        lines = [f"[{date}] {t['role']}: {t['content']}" for t in turns]
        size = sum(len(x) for x in lines)
        if used + size > max_chars:
            break
        keep.insert(0, lines)
        used += size
    return [x for lines in keep for x in lines]


def build_store(llm, item: dict, distractors: int, workers: int = 8) -> tuple[list, list[dict], list[dict], list[str]]:
    """(sessions, facts, revision events, errors): every session's facts in date order, each new
    fact read against the facts stored before it (superseded / uncertain status set in place)."""
    qid = item["question_id"]
    sessions = pick_sessions(item, distractors)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        got = list(pool.map(lambda s: extract(llm, qid, s[0], s[1], s[2]), sessions))
    errors = [e for _, e in got if e]
    store: list[dict] = []
    events = []
    for si, ((sid, date, _), (facts, _)) in enumerate(zip(sessions, got)):
        new = [{"id": f"e_{si:02d}_{j:02d}", "text": t, "observed": date, "status": "active", "session": sid}
               for j, t in enumerate(facts)]
        before = list(store)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            reads = list(pool.map(lambda f: read_open(llm, qid, before, f), new))
        byid = {f["id"]: f for f in store}
        for f, (target, relation, err) in zip(new, reads):
            if err:
                errors.append(err)
            if target:
                events.append({"update": f["id"], "target": target, "relation": relation})
                byid[target]["status"] = "uncertain" if relation == "hedges" else "superseded"
                byid[target]["replaced_on"], byid[target]["replaced_by"] = f["observed"], f["text"]
        store += new
    return sessions, store, events, errors


def run_item(llm, item: dict, distractors: int, k_answer: int = 10, workers: int = 8,
             history_chars: int = 120_000) -> dict:
    from beliefgraph.retrieve import DenseIndex

    qid = item["question_id"]
    sessions, store, events, errors = build_store(llm, item, distractors, workers)
    today = item["question_date"]
    q = item["question"]

    def top(facts: list[dict]) -> list[dict]:
        if not facts:
            return []
        ids = DenseIndex([(f["id"], f["text"]) for f in facts]).rank(q)[:k_answer]
        rank = {i: n for n, i in enumerate(ids)}
        return sorted([f for f in facts if f["id"] in rank], key=lambda f: _date_key(f["observed"]))

    live = [f for f in store if f["status"] != "superseded"]
    full = recent_history(sessions, history_chars)
    # BeliefGraph keeps revised facts as labelled history (a TMS keeps OUT beliefs): questions
    # about the previous value need them. "current only" drops them (the first design).
    contexts = {"BeliefGraph": memory_lines(top(store)), "BeliefGraph (current only)": memory_lines(top(live)),
                "Append-only": memory_lines(top(store), labels=False), "Full history": full}
    out = {"question_id": qid, "question": q, "answer": item["answer"], "sessions": [s[0] for s in sessions],
           "facts": len(store), "superseded": sum(f["status"] == "superseded" for f in store),
           "uncertain": sum(f["status"] == "uncertain" for f in store), "events": events, "errors": errors,
           "methods": {}}
    for m, ctx in contexts.items():
        tag = {"BeliefGraph": "bghist", "BeliefGraph (current only)": "bg", "Append-only": "append",
               "Full history": "full"}[m]
        try:
            resp = answer(llm, f"{qid} qa-{tag}", q, today, ctx)
            ok = judge(llm, f"{qid} judge-{tag}", q, item["answer"], resp)
        except Exception as e:  # noqa: BLE001  (e.g. the full history exceeds the context)
            resp, ok = f"ERROR: {str(e)[:120]}", False
        out["methods"][m] = {"response": resp, "correct": ok}
    return out
