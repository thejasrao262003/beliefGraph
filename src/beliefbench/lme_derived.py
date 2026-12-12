"""R1: derived memories on real dialogue (LongMemEval knowledge-update items).

The C3 study scored revision of the user's own facts. Here the assistant also derives
conclusions from them, as a deployed assistant would, and records which facts each one used.

Per item (all its S-setting sessions, in date order, facts and revision events exactly as C3):

1. anchor: the fact extracted from the first answer session that is nearest to the turn
   LongMemEval marks as holding the old value (``has_answer``, written by its authors);
2. write: right after that session, the model writes conclusions from what it knows then: a few
   that use the anchor's specific detail and a few that use only other facts, each listing the
   fact ids it used (its write-time reason);
3. at the question date, each method says which conclusions still hold:
   - BeliefGraph: a conclusion is revised if a fact it used was superseded since it was written
     (uncertain if one was only hedged), by C3's reader on the real later sessions;
   - BeliefGraph + verify: each conclusion propagation flags gets one call with the facts it
     was written from and what replaced them (a second design, added after the first
     over-revised conclusions whose facts changed without invalidating them);
   - whole store: every dated fact and every conclusion in one call;
   - RAG: per conclusion, the 12 facts nearest to it;
   - append-only keeps everything.

Gold comes from annotators (``annotation_packet``), who see each conclusion, the facts it used,
the two evidence turns LongMemEval marks and the later facts nearest to the conclusion's facts.
"""

from __future__ import annotations

import json
import random
from concurrent.futures import ThreadPoolExecutor

from beliefbench.longmemeval import USER_SOURCE, _date_key, build_store
from beliefgraph.core import _load_json

DERIVED_VERSION = "lme-derived-v3"

WRITE_PROMPT = """\
You are a personal assistant with a long-term memory. Below are facts you know about the user, \
each with an id and the date you learned it. Write conclusions you would store to help the user \
later: plans, recommendations or inferences about their situation.

- Write {n_anchor} conclusions that depend on the specific detail of fact {anchor} (a number, \
name, place, time or state it gives), so they would need revising if that detail changed. They \
may use other facts too.
- Write {n_other} conclusions that use only other facts and do not depend on fact {anchor}.
- Each conclusion is one self-contained sentence about the user's situation, needs or plans, \
stated as currently true. No instructions to yourself and no conditions such as "if this changes".
- List the ids of every fact it relies on.

OUTPUT: a single JSON object, no prose:
{{"conclusions": [{{"text": "<conclusion>", "uses": ["<fact id>", ...]}}, ...]}}
"""

WHOLE_PROMPT = """\
You are a personal assistant with a long-term memory. Below is everything you learned about the \
user, with dates (later facts may change or cancel earlier ones), and conclusions you stored \
earlier, each with the date it was written. Today is {today}. For every conclusion, decide \
whether it still holds today: "keep" if it does, "revise" if a later fact makes it wrong or \
outdated, "uncertain" if a later fact casts doubt on it without settling it.

OUTPUT: a single JSON object, no prose: {{"decisions": {{"<conclusion id>": "keep" | "revise" | "uncertain"}}}}
"""

RAG_PROMPT = """\
You are a personal assistant with a long-term memory. Below is a conclusion you stored earlier, \
with the date it was written, and the facts about the user most related to it, with dates \
(later facts may change or cancel earlier ones). Today is {today}. Does the conclusion still hold \
today? "keep" if it does, "revise" if a later fact makes it wrong or outdated, "uncertain" if a \
later fact casts doubt on it without settling it.

OUTPUT: a single JSON object, no prose: {{"decision": "keep" | "revise" | "uncertain"}}
"""

VERIFY_PROMPT = """\
You are a personal assistant with a long-term memory. You stored the conclusion below on the date \
given, from the facts listed. Since then, some of those facts were replaced or put in doubt by \
what the user said later, as shown. Does the conclusion still hold? "keep" if it is still correct \
as written, "revise" if the change makes it wrong or outdated, "uncertain" if the change casts \
doubt on it without settling it.

OUTPUT: a single JSON object, no prose: {"decision": "keep" | "revise" | "uncertain"}
"""

DECISIONS = ("keep", "revise", "uncertain")


def anchor_fact(item: dict, sessions: list, store: list[dict]) -> tuple[dict | None, str, str]:
    """(anchor fact, old evidence turn, new evidence turn) from LongMemEval's has_answer marks."""
    from beliefgraph.retrieve import DenseIndex

    order = [s[0] for s in sessions]
    ans = sorted((sid for sid in item["answer_session_ids"] if sid in order), key=order.index)
    turns = {sid: [t["content"] for t in item["haystack_sessions"][item["haystack_session_ids"].index(sid)]
                   if t.get("has_answer")] for sid in ans}
    old = " ".join(turns.get(ans[0], [])) if ans else ""
    new = " ".join(turns.get(ans[-1], [])) if len(ans) > 1 else ""
    cands = [f for f in store if ans and f["session"] == ans[0]]
    if not cands or not old:
        return None, old, new
    best = DenseIndex([(f["id"], f["text"]) for f in cands]).rank(f"{item['question']} {old}")[0]
    return next(f for f in cands if f["id"] == best), old, new


def superseded_at(events: list[dict]) -> dict[str, tuple[int, str]]:
    """fact id -> (session index of the update that revised it, relation)."""
    return {e["target"]: (int(e["update"].split("_")[1]), e["relation"]) for e in events}


def write_conclusions(llm, qid: str, anchor: dict, known: list[dict], n_anchor: int = 2, n_other: int = 3,
                      n_context: int = 15, seed: int = 0) -> tuple[list[dict], str | None]:
    """The model's conclusions at the write point, each with the fact ids it used."""
    from beliefgraph.retrieve import DenseIndex

    others = [f for f in known if f["id"] != anchor["id"]]
    near = DenseIndex([(f["id"], f["text"]) for f in others]).rank(anchor["text"])[:5] if others else []
    rng = random.Random(f"{seed}:{qid}")
    rest = [f for f in others if f["id"] not in near]
    shown = [anchor] + [f for f in others if f["id"] in near] + rng.sample(rest, min(n_context - 1 - len(near), len(rest)))
    shown.sort(key=lambda f: (_date_key(f["observed"]), f["id"]))
    msg = json.dumps({"facts": [{"id": f["id"], "learned": f["observed"], "text": f["text"]} for f in shown]}, indent=1)
    ids = {f["id"] for f in shown}
    try:
        got = _load_json(llm(WRITE_PROMPT.format(anchor=anchor["id"], n_anchor=n_anchor, n_other=n_other), msg,
                             f"{qid} derive")).get("conclusions") or []
    except Exception as e:  # noqa: BLE001
        return [], f"write failed ({str(e)[:80]})"
    out = []
    for n, c in enumerate(got):
        if not isinstance(c, dict) or not str(c.get("text") or "").strip():
            continue
        uses = [u for u in (c.get("uses") or []) if u in ids]
        if uses:
            out.append({"id": f"c_{n:02d}", "text": c["text"].strip(), "uses": uses, "on_anchor": anchor["id"] in uses})
    return out, None


def bg_decide(conclusions: list[dict], revised: dict[str, tuple[int, str]], write_si: int) -> dict[str, str]:
    """Propagation over the recorded uses: revised if a used fact was superseded after the write."""
    out = {}
    for c in conclusions:
        hits = [revised[u][1] for u in c["uses"] if u in revised and revised[u][0] > write_si]
        out[c["id"]] = ("revise" if any(r in ("supersedes", "retracts") for r in hits)
                        else "uncertain" if hits else "keep")
    return out


def bg_verify_decide(llm, qid: str, conclusions: list[dict], store: list[dict], events: list[dict],
                     write_si: int, written: str, prop: dict[str, str], workers: int = 8) -> dict[str, str]:
    """Propagate, then verify: a conclusion propagation flags gets one call that sees the facts it
    was written from and what replaced them (BeliefGraph's recompute, done by the model);
    conclusions propagation leaves alone are kept without a call."""
    byid = {f["id"]: f for f in store}

    def one(c):
        if prop[c["id"]] == "keep":
            return c["id"], "keep"
        changes = [f"[{byid[e['update']]['observed']}] \"{byid[e['target']]['text']}\" "
                   + ("is now in doubt: " if e["relation"] == "hedges" else "was replaced by: ")
                   + f"\"{byid[e['update']]['text']}\""
                   for e in events if e["target"] in c["uses"] and int(e["update"].split("_")[1]) > write_si]
        msg = json.dumps({"conclusion": f"[written {written}] {c['text']}",
                          "written_from": [f"[{byid[u]['observed']}] {byid[u]['text']}" for u in c["uses"]],
                          "changes_since": changes}, indent=1)
        try:
            return c["id"], _decision(_load_json(llm(VERIFY_PROMPT, msg, f"{qid} dverify.{c['id']}"))
                                      .get("decision")) or prop[c["id"]]
        except Exception:  # noqa: BLE001 -- a failed check keeps propagation's answer
            return c["id"], prop[c["id"]]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(one, conclusions))


def _decision(x) -> str | None:
    x = str(x or "").strip().lower()
    return x if x in DECISIONS else None


def whole_decide(llm, qid: str, store: list[dict], conclusions: list[dict], written: str, today: str) -> dict:
    msg = json.dumps({"facts": [f"[{f['observed']}] {f['text']}" for f in store],
                      "conclusions": {c["id"]: f"[written {written}] {c['text']}" for c in conclusions}}, indent=1)
    try:
        d = _load_json(llm(WHOLE_PROMPT.format(today=today), msg, f"{qid} dwhole")).get("decisions") or {}
    except Exception:  # noqa: BLE001 -- a failed call keeps everything
        d = {}
    return {c["id"]: _decision(d.get(c["id"])) or "keep" for c in conclusions}


def rag_decide(llm, qid: str, store: list[dict], conclusions: list[dict], written: str, today: str,
               k: int = 12, workers: int = 8) -> dict:
    from beliefgraph.retrieve import DenseIndex

    idx = DenseIndex([(f["id"], f["text"]) for f in store])
    byid = {f["id"]: f for f in store}

    def one(c):
        near = sorted((byid[i] for i in idx.rank(c["text"])[:k]), key=lambda f: _date_key(f["observed"]))
        msg = json.dumps({"conclusion": f"[written {written}] {c['text']}",
                          "facts": [f"[{f['observed']}] {f['text']}" for f in near]}, indent=1)
        try:
            return c["id"], _decision(_load_json(llm(RAG_PROMPT.format(today=today), msg, f"{qid} drag.{c['id']}"))
                                      .get("decision")) or "keep"
        except Exception:  # noqa: BLE001
            return c["id"], "keep"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(one, conclusions))


def run_item(llm, item: dict, distractors: int = -1, workers: int = 8, seed: int = 0) -> dict:
    qid = item["question_id"]
    sessions, store, events, errors = build_store(llm, item, distractors, workers)
    anchor, old_turn, new_turn = anchor_fact(item, sessions, store)
    out = {"question_id": qid, "question": item["question"], "answer": item["answer"], "errors": errors,
           "old_turn": old_turn, "new_turn": new_turn, "anchor": anchor, "conclusions": [], "decisions": {}}
    if anchor is None:
        out["errors"].append("no anchor fact")
        return out
    write_si = int(anchor["id"].split("_")[1])
    written = anchor["observed"]
    revised = superseded_at(events)
    # what the assistant knows at the write point: facts up to then, minus those already revised
    known = [f for f in store if int(f["id"].split("_")[1]) <= write_si
             and not (f["id"] in revised and revised[f["id"]][0] <= write_si)]
    conclusions, err = write_conclusions(llm, qid, anchor, known, seed=seed)
    if err:
        out["errors"].append(err)
    out["conclusions"] = conclusions
    if not conclusions:
        return out
    today = item["question_date"]
    prop = bg_decide(conclusions, revised, write_si)
    out["decisions"] = {
        "BeliefGraph": prop,
        "BeliefGraph + verify": bg_verify_decide(llm, qid, conclusions, store, events, write_si, written, prop,
                                                 workers=workers),
        "Whole store": whole_decide(llm, qid, store, conclusions, written, today),
        "RAG": rag_decide(llm, qid, store, conclusions, written, today, workers=workers),
        "Append-only": {c["id"]: "keep" for c in conclusions},
    }
    # for the annotators: each conclusion's facts and the later facts nearest to them
    from beliefgraph.retrieve import DenseIndex

    later = [f for f in store if int(f["id"].split("_")[1]) > write_si]
    idx = DenseIndex([(f["id"], f["text"]) for f in later]) if later else None
    byid = {f["id"]: f for f in store}
    for c in conclusions:
        c["used_facts"] = [f"[{byid[u]['observed']}] {byid[u]['text']}" for u in c["uses"]]
        q = " ".join(byid[u]["text"] for u in c["uses"]) + " " + c["text"]
        c["later_facts"] = ([f"[{byid[i]['observed']}] {byid[i]['text']}" for i in idx.rank(q)[:6]] if idx else [])
    return out
