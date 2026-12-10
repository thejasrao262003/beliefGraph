"""Stronger baselines for the NeurIPS comparison. Each uses the same model, store views and
action definitions as LLM-direct (beliefbench.llm_baselines), so differences come from what
the method lets the model see and how it decides.

- cascade_justifications: BeliefGraph's own induced graph with every justification collapsed to
  one AND set (all premises of all sets). Any changed premise revises the memory, which is how
  provenance-cascade systems (PACMI-style) behave. No model calls; it isolates the value of OR.
- llm_agentic_store: multi-hop retrieval. The model sees the items nearest the updates, answers,
  and may ask for up to 5 more look-ups per round (for example the text of a memory it changed,
  to find memories built on it), for up to 3 rounds.
- llm_rederive: every memory is re-checked on its own against its nearest facts, rules and the
  updates: an upper bound on per-memory LLM effort with no graph.
- StateGraphStyle: after StateGraph (Wang et al. 2026, arXiv 2611.02912). At write time, the model
  types each memory's candidate dependencies (its nearest items) as strict, weak or none by a
  counterfactual question. After an update, a memory whose strict dependency failed is re-checked
  by the model for an independent support path among its remaining dependencies; kept if one
  survives. A failed weak dependency alone makes the memory uncertain. Update readings are
  BeliefGraph's own, so only the dependency structure differs.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from beliefbench.llm_baselines import DIRECT_PROMPT, direct_message, llm_direct_store
from beliefbench.schema import Action
from beliefgraph.core import UpdateReading, _load_json, revise

AGENTIC_VERSION = "llm-agentic-v1"
REDERIVE_VERSION = "llm-rederive-v1"
STATEGRAPH_VERSION = "stategraph-style-v2"  # v2: the rules nearest the memory are shown as context


def cascade_justifications(justs: dict[str, list[list[str]]]) -> dict[str, list[list[str]]]:
    return {m: ([sorted({x for s in sets for x in s})] if sets else []) for m, sets in justs.items()}


# ---------------------------------------------------------------- agentic multi-hop retrieval

AGENTIC_NOTE = """\
You see only PART of the memory store: the items most similar to the updates. Memories you are \
not shown are kept. If a memory you would change might have other memories built on it, or you \
need a fact you were not shown, ask to see more: put up to 5 short search queries in "look_up" \
(for example the text of a memory you changed). When you have seen enough, return "look_up": [].

OUTPUT: a single JSON object, no prose, listing ONLY the memories whose action is not "keep":
{"changes": {"<memory id>": "withdraw" | "recompute" | "uncertain"}, "look_up": ["<query>", ...]}
"""
AGENTIC_PROMPT = DIRECT_PROMPT.split("OUTPUT:")[0] + AGENTIC_NOTE


def llm_agentic_store(llm, view: dict, note: str, k_items: int = 8, k_more: int = 4, k_policies: int = 4,
                      rounds: int = 3) -> tuple[dict[str, Action], list[str]]:
    from beliefgraph.retrieve import DenseIndex

    items = [(e["id"], e["text"]) for e in view["evidence"]] + [(m["id"], m["text"]) for m in view["memories"]]
    text = dict(items)
    idx = DenseIndex(items)
    pidx = DenseIndex([(str(i), p["text"]) for i, p in enumerate(view.get("policies", []))])
    seen, pols = set(), set()
    for u in view["updates"]:
        seen.update(idx.rank(u["text"])[:k_items])
        pols.update(pidx.rank(u["text"])[:k_policies])
    errors: list[str] = []
    changes: dict = {}
    for r in range(rounds):
        small = dict(view, evidence=[e for e in view["evidence"] if e["id"] in seen],
                     memories=[m for m in view["memories"] if m["id"] in seen],
                     policies=[p for i, p in enumerate(view.get("policies", [])) if str(i) in pols])
        raw = llm(AGENTIC_PROMPT, direct_message(small), f"{note}.h{r}")
        try:
            obj = _load_json(raw)
            changes, queries = obj.get("changes") or {}, [str(q) for q in (obj.get("look_up") or [])][:5]
        except (json.JSONDecodeError, ValueError) as e:
            errors.append(f"round {r}: invalid JSON: {e}")
            break
        before = set(seen)
        for q in queries:
            if q in text:  # the model asked by id: show that item and search with its text
                seen.add(q)
                q = text[q]
            seen.update(idx.rank(q)[:k_more])
            pols.update(pidx.rank(q)[:2])
        if not queries or seen == before:
            break
    out = {m["id"]: Action.KEEP for m in view["memories"]}
    for mid, v in changes.items():
        if mid not in out:
            errors.append(f"unknown memory {mid!r}")
            continue
        try:
            out[mid] = Action(v)
        except ValueError:
            errors.append(f"{mid}: action {v!r} -> keep")
    return out, errors


# ---------------------------------------------------------------- per-memory re-derivation

REDERIVE_PROMPT = DIRECT_PROMPT.split("Decide, for every memory")[0].replace(
    "the memories it stored earlier (conclusions or plans)", "ONE memory it stored earlier (a conclusion or plan)"
) + """\
Decide what should happen to this memory now that the updates have arrived:
- "keep": it still follows from credible facts under the policies. A memory that still has \
at least one complete line of support is kept, even if another of its supports was lost.
- "withdraw": a fact it needed was credibly shown to be false (retracted) and nothing else \
supports it.
- "recompute": a fact it needed was credibly replaced by a new value or state, and nothing \
else supports it, so it has to be worked out again.
- "uncertain": a fact it needed is now only in doubt (the update is hedged or comes from a \
source less reliable than the original fact) and nothing else supports it.
An update that is older than the fact it concerns has no effect. Other stored memories may be \
listed among the facts; if the memory rests on one of them, it is affected the way that one is.

OUTPUT: a single JSON object, no prose: {"action": "keep" | "withdraw" | "recompute" | "uncertain"}
"""


def llm_rederive(llm, view: dict, note: str, k_items: int = 8, k_policies: int = 4, k_updates: int = 4,
                 workers: int = 8) -> tuple[dict[str, Action], list[str]]:
    from beliefgraph.retrieve import DenseIndex

    items = [(e["id"], e["text"]) for e in view["evidence"]] + [(m["id"], m["text"]) for m in view["memories"]]
    idx = DenseIndex(items)
    pidx = DenseIndex([(str(i), p["text"]) for i, p in enumerate(view.get("policies", []))])
    uidx = DenseIndex([(u["id"], u["text"]) for u in view["updates"]]) if view["updates"] else None
    ev = {e["id"]: e for e in view["evidence"]}
    mem = {m["id"]: m for m in view["memories"]}

    def one(m: dict) -> tuple[str, Action, list[str]]:
        near = [i for i in idx.rank(m["text"]) if i != m["id"]][:k_items]
        ups = set(uidx.rank(m["text"])[:k_updates]) if uidx else set()
        msg = json.dumps({
            "facts": [{"id": i, "observed": ev[i]["observed"], "source": ev[i]["source"], "text": ev[i]["text"]}
                      if i in ev else {"id": i, "text": mem[i]["text"], "kind": "stored memory"} for i in near],
            "memory": {"id": m["id"], "text": m["text"]},
            "policies": [view["policies"][int(i)]["text"] for i in pidx.rank(m["text"])[:k_policies]],
            "updates": [{"id": u["id"], "observed": u["observed"], "source": u["source"], "text": u["text"]}
                        for u in view["updates"] if u["id"] in ups],
        }, indent=1)
        raw = llm(REDERIVE_PROMPT, msg, f"{note}.{m['id']}")
        try:
            return m["id"], Action(_load_json(raw).get("action")), []
        except (json.JSONDecodeError, ValueError) as e:
            return m["id"], Action.KEEP, [f"{m['id']}: {str(e)[:80]} -> keep"]

    out, errors = {}, []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for mid, a, err in pool.map(one, view["memories"]):
            out[mid] = a
            errors += err
    return out, errors


# ---------------------------------------------------------------- StateGraph-style

SG_EDGE_PROMPT = """\
You maintain the dependency graph of an AI assistant's memory. You receive one stored MEMORY \
(a conclusion or plan), CANDIDATE items it might depend on (facts it observed, or other \
memories), and the RULES the assistant applies, for context. For each candidate, ask: if this candidate were no longer true, would the memory \
have to change?
- "strict": yes - the memory would no longer hold (or would have to be redone);
- "weak": partly - the memory would be less certain but could still stand;
- "none": no - the memory does not depend on it.

OUTPUT: a single JSON object, no prose: {"edges": {"<candidate id>": "strict" | "weak" | "none"}}
Every candidate id must appear exactly once.
"""

SG_VERIFY_PROMPT = """\
You maintain an AI assistant's memory. A stored MEMORY depended on some items that are no \
longer valid (FAILED). Decide whether the memory is still fully supported by its REMAINING \
dependencies alone, through an independent line of support that does not use any failed item. \
The RULES the assistant applies are given for context.

OUTPUT: a single JSON object, no prose: {"supported": true | false}
"""


class StateGraphStyle:
    def __init__(self, llm, k_candidates: int = 8, k_rules: int = 4, workers: int = 8):
        self.llm, self.k, self.k_rules, self.workers = llm, k_candidates, k_rules, workers

    def _rules(self, view: dict, text: str) -> list[str]:
        from beliefgraph.retrieve import DenseIndex

        pols = view.get("policies", [])
        if not pols:
            return []
        key = id(view.get("policies"))
        if getattr(self, "_pkey", None) != key:
            self._pidx = DenseIndex([(str(i), p["text"]) for i, p in enumerate(pols)])
            self._pkey = key  # set after the index, so a concurrent reader never sees a stale one
        return [pols[int(i)]["text"] for i in self._pidx.rank(text)[: self.k_rules]]

    def build(self, view: dict) -> dict[str, dict[str, str]]:
        """Memory id -> {dependency id: "strict" | "weak"} (write time)."""
        from beliefgraph.retrieve import DenseIndex

        items = [(e["id"], e["text"]) for e in view["evidence"]] + [(m["id"], m["text"]) for m in view["memories"]]
        text = dict(items)
        idx = DenseIndex(items)
        sid = view["scenario"]

        def one(m: dict) -> tuple[str, dict[str, str]]:
            cands = [i for i in idx.rank(m["text"]) if i != m["id"]][: self.k]
            msg = json.dumps({"memory": {"id": m["id"], "text": m["text"]},
                              "candidates": [{"id": i, "text": text[i]} for i in cands],
                              "rules": self._rules(view, m["text"])}, indent=1)
            try:
                edges = _load_json(self.llm(SG_EDGE_PROMPT, msg, f"{sid} sgedge.{m['id']}")).get("edges") or {}
            except (json.JSONDecodeError, ValueError):
                edges = {}
            return m["id"], {i: t for i, t in edges.items() if i in cands and t in ("strict", "weak")}

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            deps = dict(pool.map(one, view["memories"]))
        _drop_cycles(deps)
        return deps

    def revise(self, view: dict, deps: dict[str, dict[str, str]], reliability: dict,
               readings: dict[str, UpdateReading], note: str) -> tuple[dict[str, Action], list[str]]:
        # 1. strict dependencies form one AND set; propagate the readings over them
        strict = {m: ([sorted(i for i, t in d.items() if t == "strict")] if any(t == "strict" for t in d.values())
                      else []) for m, d in deps.items()}
        acts = revise(view, strict, reliability, readings)
        changed = {r.target for r in readings.values()}
        failed = changed | {m for m, a in acts.items() if a is not Action.KEEP}
        text = {x["id"]: x["text"] for sec in ("evidence", "memories") for x in view[sec]}
        # 2. a memory whose strict dependency failed is kept if an independent line of support survives
        flagged = [m for m, a in acts.items() if a is not Action.KEEP]

        def verify(m: str) -> tuple[str, bool]:
            gone = [i for i in deps.get(m, {}) if i in failed]
            rest = [i for i in deps.get(m, {}) if i not in failed]
            if not rest:
                return m, False
            msg = json.dumps({"memory": text[m], "failed": [text[i] for i in gone if i in text],
                              "remaining": [text[i] for i in rest if i in text],
                              "rules": self._rules(view, text[m])}, indent=1)
            try:
                return m, bool(_load_json(self.llm(SG_VERIFY_PROMPT, msg, f"{note}.{m}")).get("supported"))
            except (json.JSONDecodeError, ValueError):
                return m, False

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for m, ok in pool.map(verify, flagged):
                if ok:
                    acts[m] = Action.KEEP
        # 3. a failed weak dependency alone: uncertain (StateGraph's downweight outcome)
        for m, d in deps.items():
            if acts.get(m) is Action.KEEP and m not in flagged and any(
                    t == "weak" and i in failed for i, t in d.items()):
                acts[m] = Action.UNCERTAIN
        return acts, []


def _drop_cycles(deps: dict[str, dict[str, str]]) -> None:
    """Remove memory-to-memory edges that close a cycle (propagation needs a DAG)."""
    state: dict[str, int] = {}

    def visit(m: str) -> None:
        state[m] = 1
        for i in list(deps.get(m, {})):
            if i not in deps:
                continue
            if state.get(i) == 1:
                del deps[m][i]
            elif not state.get(i):
                visit(i)
        state[m] = 2

    for m in list(deps):
        if not state.get(m):
            visit(m)
