"""R2: derived conclusions on real human dialogue with database gold (MultiWOZ 2.2).

MultiWOZ (Budzianowski et al., 2018; v2.2 by Zang et al., 2020; MIT licence) holds human-human
Wizard-of-Oz dialogues: a user states constraints for a restaurant, hotel or attraction and a
human "system" recommends venues from a database and makes bookings. Users sometimes change a
constraint after something was recommended or booked. Each real system recommendation or
booking is a conclusion derived from the user's earlier statements, and its gold label needs no
annotator:

- a recommendation must change if a constraint the user had stated when it was made (area,
  price, food, stars, type, parking, internet) later takes a different value that the
  recommended venue (looked up in the MultiWOZ database) does not satisfy;
- a booking must change if its day, party size, time or stay later changes;
- everything else is kept. Constraints come from MultiWOZ's human-annotated dialogue state.

Per dialogue, every step by the same small model:

1. extract the user's requirements from each user turn (the previous system turn as context);
2. read each new requirement against the 12 nearest earlier ones with BeliefGraph's
   implicit-update reader (``no target`` allowed);
3. at each recommendation or booking, record which known requirements it relied on (the
   write-time reason);
4. at the end, each method decides keep / revise / uncertain for every conclusion:
   BeliefGraph (propagation over the recorded uses), BeliefGraph + verify (one call per flagged
   conclusion), whole store (all extracted requirements in one call), RAG (12 nearest),
   whole dialogue (the raw transcript in one call: strong on short conversations) and
   append-only (keep all).
"""

from __future__ import annotations

import glob
import json
import random
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from beliefbench.lme_derived import RAG_PROMPT, VERIFY_PROMPT, WHOLE_PROMPT, _decision
from beliefbench.longmemeval import READ_OPEN_PROMPT, USER_SOURCE
from beliefgraph.core import _load_json

MWOZ_VERSION = "mwoz-derived-v1"

DOMAINS = ("restaurant", "hotel", "attraction")
INFORMABLE = {"restaurant": ("area", "food", "pricerange"),
              "hotel": ("area", "pricerange", "stars", "type", "parking", "internet"),
              "attraction": ("area", "type")}
BOOKING = {"restaurant": ("bookday", "bookpeople", "booktime"), "hotel": ("bookday", "bookpeople", "bookstay"),
           "train": ("bookpeople",)}
# MultiWOZ state values that differ in spelling from the database
_NORM = {"guesthouse": "guest house", "moderately": "moderate", "free": "yes", "0": "0"}

EXTRACT_PROMPT = """\
You keep the memory of a travel assistant in Cambridge. Below is one message from the USER, with \
the assistant's previous message for context. List what the user states about their own \
requirements, preferences and plans in this message (area, price range, type of food or place, \
stars, parking, internet, day, time, number of people, length of stay, places they chose).

- One item per requirement, as a self-contained sentence that names its subject ("The user wants \
a restaurant in the centre."), never "I".
- Resolve references from the assistant's message ("that one", "yes, book it" -> say what).
- Keep exact values. Skip questions the user asks and pleasantries.
- If the message states no requirement, return an empty list.

OUTPUT: a single JSON object, no prose: {"facts": ["<fact>", ...]}
"""

USES_PROMPT = """\
You are a travel assistant. Below is what you know about the user's requirements so far, each \
with an id, and the message you just sent the user, which recommends a place or confirms a \
booking. Which of the requirements did that message rely on? List the id of every requirement \
it depends on, so that it would need revising if that requirement changed.

OUTPUT: a single JSON object, no prose: {"uses": ["<id>", ...]}
"""

DIALOGUE_PROMPT = """\
You are a travel assistant. Below is a whole conversation with a user, turn by turn, and the \
recommendations and bookings you made in it, each with the turn it was made in. At the end of \
the conversation, does each one still fit what the user wants? "keep" if it does, "revise" if \
something the user said later makes it wrong or outdated, "uncertain" if something they said \
later casts doubt on it without settling it.

OUTPUT: a single JSON object, no prose: {"decisions": {"<id>": "keep" | "revise" | "uncertain"}}
"""


def _norm(v) -> str:
    v = str(v).strip().lower()
    if re.fullmatch(r"\d{1,2}:?\d{2}", v):  # times: 1400, 14:00, 9:15 and 09:15 are one value
        v = v.replace(":", "").zfill(4)
    return _NORM.get(v, v)


def _vals(v) -> set[str]:
    """The normalised alternatives MultiWOZ lists for one slot value."""
    return {_norm(x) for x in (v if isinstance(v, list) else [v])} if v else set()


def load_db(root: str | Path) -> dict[str, list[dict]]:
    return {d: json.loads((Path(root) / "db" / f"{d}_db.json").read_text()) for d in DOMAINS}


def load_dialogues(root: str | Path, splits: tuple[str, ...] = ("test", "dev")) -> list[dict]:
    out = []
    for s in splits:
        for fn in sorted(glob.glob(str(Path(root) / s / "dialogues_*.json"))):
            out += json.loads(Path(fn).read_text())
    return out


def _venue_patterns(db: dict[str, list[dict]]) -> list[tuple[re.Pattern, str, dict]]:
    pats = []
    for dom, rows in db.items():
        for e in rows:
            name = e["name"].strip().lower()
            if len(name) > 4:
                pats.append((re.compile(r"\b" + re.escape(name) + r"\b"), dom, e))
    return sorted(pats, key=lambda p: -len(p[2]["name"]))  # longest names first


def conclusions_of(dialogue: dict, db: dict[str, list[dict]], pats=None) -> list[dict]:
    """Every system recommendation of a database venue and every confirmed booking, with the
    user's (annotated) constraints at that turn, the final constraints and the gold label."""
    pats = pats or _venue_patterns(db)
    state: dict[str, dict[str, list]] = {}
    last_book = None  # the domain whose booking slots the user changed most recently
    found = []
    for i, t in enumerate(dialogue["turns"]):
        if t["speaker"] == "USER":
            for f in t["frames"]:
                sv = (f.get("state") or {}).get("slot_values") or {}
                if sv:
                    new = {k.split("-", 1)[1]: v for k, v in sv.items()}
                    old = state.get(f["service"], {})
                    if any(new.get(k) != old.get(k) for k in BOOKING.get(f["service"], ())):
                        last_book = f["service"]
                    state[f["service"]] = new
            continue
        u = t["utterance"].lower()
        seen, hits = set(), []
        for pat, dom, e in pats:  # longest names first, so "x hotel" wins over "x"
            m = pat.search(u)
            if m and e["name"] not in seen and not any(e["name"].lower() in s.lower() for s in seen):
                seen.add(e["name"])
                hits.append((m.start(), dom, e))
        venues = [(dom, e) for _, dom, e in sorted(hits, key=lambda h: h[0])]
        booked = "reference" in u and ("book" in u or "reserv" in u)
        if booked:
            doms = [d for d in BOOKING if d in state and any(k in state[d] for k in BOOKING[d])]
            # the domain whose venue is named, else the one whose booking slots are filled
            named = [d for d, _ in venues if d in doms]
            for d in (named[:1] or ([last_book] if last_book in doms else doms[-1:])):
                found.append({"turn": i, "kind": "booking", "domain": d,
                              "venue": next((e for dd, e in venues if dd == d), None),
                              "text": t["utterance"], "state": dict(state.get(d, {}))})
        else:
            for d, e in venues[:2]:
                found.append({"turn": i, "kind": "recommendation", "domain": d, "venue": e,
                              "text": t["utterance"], "state": dict(state.get(d, {}))})
    out = []
    for n, c in enumerate(found):
        fin = state.get(c["domain"], {})
        changed = []
        if c["kind"] == "recommendation" or c["venue"] is not None:
            for k in INFORMABLE.get(c["domain"], ()):
                a, b = _vals(c["state"].get(k)), _vals(fin.get(k))
                if a and b and not a & b and "dontcare" not in b:
                    vv = c["venue"].get(k) if c["venue"] else None
                    if vv is not None and _norm(vv) not in b:
                        changed.append(k)
        if c["kind"] == "booking":
            for k in BOOKING[c["domain"]]:
                a, b = _vals(c["state"].get(k)), _vals(fin.get(k))
                if a and b and not a & b:
                    changed.append(k)
        out.append({"id": f"c_{n:02d}", "turn": c["turn"], "kind": c["kind"], "domain": c["domain"],
                    "venue": c["venue"]["name"] if c["venue"] else None, "text": c["text"],
                    "gold": "change" if changed else "keep", "changed": changed})
    return out


def select(dialogues: list[dict], db, n_plain: int | None = None, seed: int = 0) -> list[dict]:
    """Every dialogue with a conclusion that must change, plus as many (or ``n_plain``) dialogues
    without one, drawn at random; each with its conclusions."""
    pats = _venue_patterns(db)
    rows = []
    for d in dialogues:
        cs = conclusions_of(d, db, pats)
        if cs:
            rows.append({"dialogue_id": d["dialogue_id"], "conclusions": cs})
    pos = [r for r in rows if any(c["gold"] == "change" for c in r["conclusions"])]
    neg = [r for r in rows if not any(c["gold"] == "change" for c in r["conclusions"])]
    rng = random.Random(seed)
    neg = rng.sample(neg, min(len(neg), len(pos) if n_plain is None else n_plain))
    return sorted(pos + neg, key=lambda r: r["dialogue_id"])


def _tag(i: int) -> str:
    return f"turn {i:02d}"


def extract(llm, did: str, i: int, user: str, prev: str) -> tuple[list[str], str | None]:
    msg = json.dumps({"assistant's previous message": prev, "user message": user}, indent=1)
    try:
        facts = _load_json(llm(EXTRACT_PROMPT, msg, f"{did} extract.{i:02d}")).get("facts") or []
    except Exception as e:  # noqa: BLE001
        return [], f"turn {i}: extraction failed ({str(e)[:80]})"
    return [f.strip() for f in facts if isinstance(f, str) and f.strip()], None


def read_new(llm, did: str, store: list[dict], fact: dict, k: int = 12):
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
        r = (_load_json(llm(READ_OPEN_PROMPT, msg, f"{did} readopen.{fact['id']}")).get("updates") or {}).get(fact["id"]) or {}
    except Exception as e:  # noqa: BLE001
        return None, None, f"{fact['id']}: read failed ({str(e)[:80]})"
    target, relation = r.get("target"), r.get("relation")
    if target in (None, "null", "") or target not in near:
        return None, None, None if target in (None, "null", "") else f"{fact['id']}: unknown target {target!r}"
    return target, relation if relation in ("retracts", "supersedes", "hedges") else "hedges", None


def build_store(llm, dialogue: dict, workers: int = 8):
    """(facts, revision events, errors) for one dialogue, in turn order."""
    did = dialogue["dialogue_id"]
    turns = dialogue["turns"]
    users = [(i, t["utterance"], turns[i - 1]["utterance"] if i else "") for i, t in enumerate(turns)
             if t["speaker"] == "USER"]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        got = list(pool.map(lambda u: extract(llm, did, *u), users))
    errors = [e for _, e in got if e]
    store, events = [], []
    for (i, _, _), (facts, _) in zip(users, got):
        new = [{"id": f"e_{i:02d}_{j:02d}", "turn": i, "text": t, "observed": _tag(i), "status": "active"}
               for j, t in enumerate(facts)]
        before = list(store)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            reads = list(pool.map(lambda f: read_new(llm, did, before, f), new))
        byid = {f["id"]: f for f in store}
        for f, (target, relation, err) in zip(new, reads):
            if err:
                errors.append(err)
            if target:
                events.append({"update": f["id"], "target": target, "relation": relation, "turn": f["turn"]})
                byid[target]["status"] = "uncertain" if relation == "hedges" else "superseded"
                byid[target]["replaced_on"], byid[target]["replaced_by"] = f["observed"], f["text"]
        store += new
    return store, events, errors


def record_uses(llm, did: str, c: dict, store: list[dict], events: list[dict]) -> list[str]:
    """The requirements known at the conclusion's turn (minus those already revised) that it used."""
    revised_by = {e["target"]: e["turn"] for e in events}
    known = [f for f in store if f["turn"] < c["turn"] and not revised_by.get(f["id"], 10**6) < c["turn"]]
    if not known:
        return []
    msg = json.dumps({"requirements": [{"id": f["id"], "said": f["observed"], "text": f["text"]} for f in known],
                      "your message": f"[{_tag(c['turn'])}] {c['text']}"}, indent=1)
    ids = {f["id"] for f in known}
    try:
        uses = _load_json(llm(USES_PROMPT, msg, f"{did} uses.{c['id']}")).get("uses") or []
    except Exception:  # noqa: BLE001
        return []
    return [u for u in uses if u in ids]


def bg_decide(conclusions: list[dict], events: list[dict]) -> dict[str, str]:
    out = {}
    for c in conclusions:
        hits = [e["relation"] for e in events if e["target"] in c["uses"] and e["turn"] > c["turn"]]
        out[c["id"]] = ("revise" if any(r in ("supersedes", "retracts") for r in hits)
                        else "uncertain" if hits else "keep")
    return out


def bg_verify(llm, did: str, conclusions, store, events, prop, workers: int = 8) -> dict[str, str]:
    byid = {f["id"]: f for f in store}

    def one(c):
        if prop[c["id"]] == "keep":
            return c["id"], "keep"
        changes = [f"[{byid[e['update']]['observed']}] \"{byid[e['target']]['text']}\" "
                   + ("is now in doubt: " if e["relation"] == "hedges" else "was replaced by: ")
                   + f"\"{byid[e['update']]['text']}\""
                   for e in events if e["target"] in c["uses"] and e["turn"] > c["turn"]]
        msg = json.dumps({"conclusion": f"[{_tag(c['turn'])}] {c['text']}",
                          "written_from": [f"[{byid[u]['observed']}] {byid[u]['text']}" for u in c["uses"]],
                          "changes_since": changes}, indent=1)
        try:
            return c["id"], _decision(_load_json(llm(VERIFY_PROMPT, msg, f"{did} dverify.{c['id']}"))
                                      .get("decision")) or prop[c["id"]]
        except Exception:  # noqa: BLE001
            return c["id"], prop[c["id"]]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(one, conclusions))


def whole_decide(llm, did, store, conclusions, end: str) -> dict:
    msg = json.dumps({"facts": [f"[{f['observed']}] {f['text']}" for f in store],
                      "conclusions": {c["id"]: f"[written {_tag(c['turn'])}] {c['text']}" for c in conclusions}},
                     indent=1)
    try:
        d = _load_json(llm(WHOLE_PROMPT.format(today=end), msg, f"{did} dwhole")).get("decisions") or {}
    except Exception:  # noqa: BLE001
        d = {}
    return {c["id"]: _decision(d.get(c["id"])) or "keep" for c in conclusions}


def rag_decide(llm, did, store, conclusions, end: str, k: int = 12, workers: int = 8) -> dict:
    from beliefgraph.retrieve import DenseIndex

    if not store:
        return {c["id"]: "keep" for c in conclusions}
    idx = DenseIndex([(f["id"], f["text"]) for f in store])
    byid = {f["id"]: f for f in store}

    def one(c):
        near = sorted((byid[i] for i in idx.rank(c["text"])[:k]), key=lambda f: f["id"])
        msg = json.dumps({"conclusion": f"[written {_tag(c['turn'])}] {c['text']}",
                          "facts": [f"[{f['observed']}] {f['text']}" for f in near]}, indent=1)
        try:
            return c["id"], _decision(_load_json(llm(RAG_PROMPT.format(today=end), msg, f"{did} drag.{c['id']}"))
                                      .get("decision")) or "keep"
        except Exception:  # noqa: BLE001
            return c["id"], "keep"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(one, conclusions))


def dialogue_decide(llm, dialogue: dict, conclusions) -> dict:
    lines = [f"[{_tag(i)}] {t['speaker'].lower()}: {t['utterance']}" for i, t in enumerate(dialogue["turns"])]
    msg = json.dumps({"conversation": lines,
                      "recommendations and bookings": {c["id"]: f"[{_tag(c['turn'])}] {c['text']}" for c in conclusions}},
                     indent=1)
    try:
        d = _load_json(llm(DIALOGUE_PROMPT, msg, f"{dialogue['dialogue_id']} ddialogue")).get("decisions") or {}
    except Exception:  # noqa: BLE001
        d = {}
    return {c["id"]: _decision(d.get(c["id"])) or "keep" for c in conclusions}


def run_dialogue(llm, dialogue: dict, conclusions: list[dict], workers: int = 8) -> dict:
    did = dialogue["dialogue_id"]
    store, events, errors = build_store(llm, dialogue, workers)
    cs = [dict(c) for c in conclusions]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        uses = list(pool.map(lambda c: record_uses(llm, did, c, store, events), cs))
    for c, u in zip(cs, uses):
        c["uses"] = u
    end = f"the end of the conversation ({_tag(len(dialogue['turns']) - 1)})"
    prop = bg_decide(cs, events)
    decisions = {
        "BeliefGraph": prop,
        "BeliefGraph + verify": bg_verify(llm, did, cs, store, events, prop, workers),
        "Whole store": whole_decide(llm, did, store, cs, end),
        "RAG": rag_decide(llm, did, store, cs, end, workers=workers),
        "Whole dialogue": dialogue_decide(llm, dialogue, cs),
        "Append-only": {c["id"]: "keep" for c in cs},
    }
    return {"dialogue_id": did, "facts": len(store), "events": events, "errors": errors,
            "conclusions": cs, "decisions": decisions}


def score(rows: list[dict], method: str) -> dict:
    """Binary keep vs change over all conclusions: recall of each class and balanced accuracy."""
    tp = fn = tn = fp = 0
    for r in rows:
        for c in r["conclusions"]:
            pred = r["decisions"][method][c["id"]] != "keep"
            if c["gold"] == "change":
                tp += pred
                fn += not pred
            else:
                fp += pred
                tn += not pred
    rc = tp / (tp + fn) if tp + fn else float("nan")
    rk = tn / (tn + fp) if tn + fp else float("nan")
    return {"change_recall": rc, "keep_recall": rk, "balanced": (rc + rk) / 2, "n_change": tp + fn, "n_keep": tn + fp}
