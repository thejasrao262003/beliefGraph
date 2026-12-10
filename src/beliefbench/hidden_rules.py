"""Hidden rules (C1): the store's rules are withheld and the model writes them itself.

In the main experiments every store carries the rules its memories were derived by. A real
assistant rarely has them written down. Here the model sees each memory with its nearest stored
facts and other memories (conclusions can rest on other conclusions) and states, in general
terms, the rule by which the memory follows from items like those (alternatives joined by OR
when it sees more than one route). The induced rules, de-duplicated,
replace the store's rules for every method (BeliefGraph and the baselines alike); gold labels
are unchanged. One call per memory, cached like every other call.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from beliefgraph.core import _load_json

INDUCE_VERSION = "induce-rule-v2"  # v2: other memories shown too (conclusions build on conclusions)

INDUCE_PROMPT = """\
You maintain an assistant's long-term memory. Each stored MEMORY was derived earlier from stored \
facts and other memories by a general rule, but the rule was never written down. You see one \
memory and some stored facts and memories; only some of them are relevant.

Write the general rule the memory was derived by: the conditions that must hold and the \
conclusion they give. State it in general terms, so that it would also apply to other people, \
things or cases of the same kind; keep a specific name, date or number only when the rule is \
about that value. If the memory could follow from different sets of conditions, give each set \
and join them with OR. Do not mention the memory's own wording as a condition.

If none of the items shown supports the memory, still write the most plausible general rule for it.

OUTPUT: a single JSON object, no prose: {"rule": "<one or two sentences>"}
"""


NO_RULE = re.compile(r"\bno rule\b|cannot be derived|can't be derived|not (?:be )?derivable", re.I)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def induce_rules(llm, store: dict, k_facts: int = 8, workers: int = 8,
                 only: set[str] | None = None) -> tuple[list[dict], list[str]]:
    """Rules for ``store`` written by the model, one per memory (or per memory in ``only``),
    exact duplicates merged. Returns (policies, errors); a failed call contributes no rule."""
    from beliefgraph.retrieve import DenseIndex

    items = [(e["id"], e["text"]) for e in store["evidence"]] + [(m["id"], m["text"]) for m in store["memories"]]
    ftext = dict(items)
    fidx = DenseIndex(items)
    sid = store["scenario"]

    def one(m: dict) -> tuple[str, str | None, str | None]:
        shown = [i for i in fidx.rank(m["text"]) if i != m["id"]][:k_facts]
        msg = json.dumps({"memory": m["text"], "facts and memories": [ftext[f] for f in shown]}, indent=1)
        try:
            rule = _load_json(llm(INDUCE_PROMPT, msg, f"{sid} induce.{m['id']}")).get("rule")
        except Exception as e:  # noqa: BLE001
            return m["id"], None, f"{m['id']}: induction failed ({str(e)[:80]})"
        if not isinstance(rule, str) or not rule.strip() or NO_RULE.search(rule):
            return m["id"], None, f"{m['id']}: no rule returned"
        return m["id"], rule.strip(), None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        got = list(pool.map(one, [m for m in store["memories"] if only is None or m["id"] in only]))
    policies, seen, errors = [], set(), []
    for mid, rule, err in got:
        if err:
            errors.append(err)
            continue
        key = _norm(rule)
        if key in seen:
            continue
        seen.add(key)
        policies.append({"id": f"p_ind_{mid[2:]}", "text": rule})
    return policies, errors


STORE_INDUCE_VERSION = "induce-store-v2"  # v2: chains kept, one conclusion per rule, OR only when shown

STORE_INDUCE_PROMPT = """\
You maintain an assistant's long-term memory. Each MEMORY below was derived from the FACTS or \
from OTHER MEMORIES by a general rule, but the rules were never written down. Recover the rules.

1. Rules chain. Many memories rest on other memories, not directly on facts. When a condition of \
a memory is itself stated by another memory, use that statement as the condition; never skip \
past it to the facts underneath.
2. One conclusion per rule. Never put two conclusions in one rule; memories with different \
conclusions get different rules.
3. Only necessary conditions. Work by comparing cases: a condition belongs in a rule when the \
memories it produced all satisfy it and similar cases without such a memory do not. Keep \
thresholds and specific values when the rule depends on them (for example "at least \
$10,000,000" or "for more than five years").
4. Alternatives. Join sets of conditions with OR only when the store shows the same conclusion \
reached through different conditions.
5. Write each rule in general terms, so it applies to every case of the same kind; one rule may \
explain several memories. Every memory should be explained by a rule; list the ids of the \
memories each rule explains.

OUTPUT: a single JSON object, no prose:
{"rules": [{"rule": "<one sentence>", "explains": ["<memory id>", ...]}, ...]}
"""


def induce_store_rules(llm, store: dict, samples: int = 3) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """[(rule, memory ids it explains)] from ``samples`` whole-store calls."""
    sid = store["scenario"]
    msg = json.dumps({"facts": [{"id": e["id"], "text": e["text"]} for e in store["evidence"]],
                      "memories": [{"id": m["id"], "text": m["text"]} for m in store["memories"]]}, indent=1)
    mids = {m["id"] for m in store["memories"]}

    def one(k: int):
        note = f"{sid} induce-store" + (f"~s{k}" if k else "")
        try:
            got = _load_json(llm(STORE_INDUCE_PROMPT, msg, note)).get("rules") or []
        except Exception as e:  # noqa: BLE001
            return [], [f"store sample {k}: induction failed ({str(e)[:80]})"]
        out = []
        for r in got:
            rule = r.get("rule") if isinstance(r, dict) else r
            if isinstance(rule, str) and rule.strip() and not NO_RULE.search(rule):
                ex = r.get("explains") if isinstance(r, dict) else []
                out.append((rule.strip(), [x for x in (ex or []) if x in mids]))
        return out, []

    with ThreadPoolExecutor(max_workers=max(1, samples)) as pool:
        res = list(pool.map(one, range(samples)))
    return [r for got, _ in res for r in got], [e for _, errs in res for e in errs]


def hide_rules(llm, store: dict, mode: str = "memory", samples: int = 3, **kw) -> tuple[dict, list[str]]:
    """``store`` with its rules replaced by induced ones.

    mode "memory": one rule per memory from its nearest items (induce_rules).
    mode "store": rules from whole-store calls (``samples`` of them, merged); a memory that no
    store rule claims to explain also gets its per-memory rule.
    mode "both": the store rules plus every memory's own rule, so each memory has a candidate."""
    if mode == "memory":
        policies, errors = induce_rules(llm, store, **kw)
        return dict(store, policies=policies), errors
    rules, errors = induce_store_rules(llm, store, samples=samples)
    covered = {m for _, ex in rules for m in ex} if mode == "store" else set()
    rest = [m for m in store["memories"] if m["id"] not in covered]
    policies, seen = [], set()
    for i, (rule, _) in enumerate(rules):
        if _norm(rule) not in seen:
            seen.add(_norm(rule))
            policies.append({"id": f"p_st_{i:03d}", "text": rule})
    if rest:
        own, errs = induce_rules(llm, store, only={m["id"] for m in rest}, **kw)
        errors += errs
        for p in own:
            if _norm(p["text"]) not in seen:
                seen.add(_norm(p["text"]))
                policies.append(p)
    return dict(store, policies=policies), errors


# ------------------------------------------------- write-time reasons (rules still hidden)

REASON_VERSION = "write-reason-v1"

REASON_PROMPT = """\
You are an assistant with a long-term memory. You have just written the MEMORY below, having \
concluded it from the ITEMS listed (facts you were told or earlier memories). Write the short \
note you would store with the memory to record why you concluded it: one sentence starting with \
"Because" that says what each item states, in your own words.

OUTPUT: a single JSON object, no prose: {"reason": "<one sentence>"}
"""


def add_reasons(llm, store: dict, used: dict[str, list[str]], workers: int = 8) -> tuple[dict, list[str]]:
    """``store`` with a write-time reason appended to each memory's text. ``used`` maps a memory
    to the items it was concluded from: one route only, as the agent that wrote it would know it
    (other routes to the same memory are not noted). Memories without one are left as they are."""
    text = {x["id"]: x["text"] for x in store["evidence"] + store["memories"]}
    sid = store["scenario"]

    def one(m: dict) -> tuple[dict, str | None]:
        items = used.get(m["id"])
        if not items:
            return m, None
        msg = json.dumps({"memory": m["text"], "items": [text[i] for i in items if i in text]}, indent=1)
        try:
            reason = _load_json(llm(REASON_PROMPT, msg, f"{sid} reason.{m['id']}")).get("reason")
        except Exception as e:  # noqa: BLE001
            return m, f"{m['id']}: reason failed ({str(e)[:80]})"
        if not isinstance(reason, str) or not reason.strip():
            return m, f"{m['id']}: no reason returned"
        return dict(m, text=f"{m['text']} (Noted when written: {reason.strip()})"), None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        got = list(pool.map(one, store["memories"]))
    return dict(store, memories=[m for m, _ in got]), [e for _, e in got if e]


def corrupt_routes(store: dict, used: dict[str, list[str]], rate: float, seed: int = 0) -> tuple[dict, dict]:
    """Noisy write-time notes: for a ``rate`` share of memories (seeded per memory), the items a
    note is written from are corrupted in one of three ways: a needed item dropped (only when
    more than one), an unrelated nearby item added, or a needed item swapped for an unrelated
    nearby one. Returns (new ``used``, {memory id: corruption})."""
    import random

    from beliefgraph.retrieve import DenseIndex

    if rate <= 0:
        return dict(used), {}
    items = [(e["id"], e["text"]) for e in store["evidence"]] + [(m["id"], m["text"]) for m in store["memories"]]
    idx = DenseIndex(items)
    text = dict(items)
    out, log = dict(used), {}
    for mid, prem in used.items():
        rng = random.Random(f"{seed}:{mid}")
        if not prem or rng.random() >= rate:
            continue
        kinds = ["add", "swap"] + (["drop"] if len(prem) > 1 else [])
        kind = rng.choice(kinds)
        near = [i for i in idx.rank(text.get(mid, "")) if i != mid and i not in prem]
        victim = rng.choice(prem)
        if kind == "drop":
            out[mid] = [p for p in prem if p != victim]
        elif near:
            out[mid] = prem + [near[0]] if kind == "add" else [near[0] if p == victim else p for p in prem]
        else:
            continue
        log[mid] = kind
    return out, log
