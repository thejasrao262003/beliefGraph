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


def induce_rules(llm, store: dict, k_facts: int = 8, workers: int = 8) -> tuple[list[dict], list[str]]:
    """Rules for ``store`` written by the model, one per memory, exact duplicates merged.
    Returns (policies, errors); a memory whose call fails contributes no rule."""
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
        got = list(pool.map(one, store["memories"]))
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


def hide_rules(llm, store: dict, **kw) -> tuple[dict, list[str]]:
    """``store`` with its rules replaced by induced ones."""
    policies, errors = induce_rules(llm, store, **kw)
    return dict(store, policies=policies), errors
