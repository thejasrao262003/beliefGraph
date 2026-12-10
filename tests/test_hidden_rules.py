"""Hidden rules (beliefbench.hidden_rules) with a fake LLM."""

import json

from beliefbench.hidden_rules import INDUCE_PROMPT, hide_rules


def store():
    return {"scenario": "s0",
            "evidence": [{"id": "e_1", "text": "Anne is young."}, {"id": "e_2", "text": "Bob is big."}],
            "memories": [{"id": "m_a", "text": "Anne is rough."}, {"id": "m_b", "text": "Bob is rough."},
                         {"id": "m_c", "text": "Bob is kind."}],
            "policies": [{"id": "p_1", "text": "All young people are rough."}], "updates": []}


def test_rules_replace_given_ones_and_duplicates_merge():
    calls = []

    def llm(system, message, note=""):
        calls.append((system, json.loads(message), note))
        mem = json.loads(message)["memory"]
        if mem == "Bob is kind.":
            return "not json"
        if mem == "Anne is rough." and note.endswith("x"):
            return json.dumps({"rule": "No rule can be derived from the facts."})
        return json.dumps({"rule": "Young people are rough." if mem != "Bob is rough." else "young people are ROUGH"})

    new, errors = hide_rules(llm, store(), workers=1)
    assert [p["text"] for p in new["policies"]] == ["Young people are rough."]  # case/punctuation duplicates merged
    assert new["policies"][0]["id"] == "p_ind_a"
    assert len(errors) == 1 and errors[0].startswith("m_c")
    assert all(c[0] == INDUCE_PROMPT for c in calls) and calls[0][2] == "s0 induce.m_a"
    shown = calls[0][1]["facts and memories"]
    assert "Anne is young." in shown and "Bob is rough." in shown and "Anne is rough." not in shown
    assert new["memories"] == store()["memories"] and new["evidence"] == store()["evidence"]


def test_no_rule_answers_are_failures():
    def llm(system, message, note=""):
        return json.dumps({"rule": "No rule can be derived from the given facts."})

    new, errors = hide_rules(llm, store(), workers=1)
    assert new["policies"] == [] and len(errors) == 3


def test_store_mode_merges_samples_and_falls_back_per_memory():
    notes = []

    def llm(system, message, note=""):
        notes.append(note)
        if "induce-store" in note:
            return json.dumps({"rules": [{"rule": "Young people are rough.", "explains": ["m_a", "m_zz"]},
                                         {"rule": "Big people are rough.", "explains": ["m_b"]}]})
        return json.dumps({"rule": "Big people are kind."})

    new, errors = hide_rules(llm, store(), mode="store", samples=2, workers=1)
    assert errors == []
    assert [p["text"] for p in new["policies"]] == ["Young people are rough.", "Big people are rough.",
                                                   "Big people are kind."]
    assert sorted(notes) == ["s0 induce-store", "s0 induce-store~s1", "s0 induce.m_c"]  # only m_c uncovered


def test_write_reasons_append_one_route_and_skip_unsupported():
    from beliefbench.hidden_rules import add_reasons

    seen = {}

    def llm(system, message, note=""):
        seen[note] = json.loads(message)
        return json.dumps({"reason": "Because Anne is young."})

    new, errors = add_reasons(llm, store(), {"m_a": ["e_1"], "m_b": []}, workers=1)
    texts = {m["id"]: m["text"] for m in new["memories"]}
    assert texts["m_a"] == "Anne is rough. (Noted when written: Because Anne is young.)"
    assert texts["m_b"] == "Bob is rough." and texts["m_c"] == "Bob is kind."
    assert list(seen) == ["s0 reason.m_a"] and seen["s0 reason.m_a"]["items"] == ["Anne is young."]
    assert errors == [] and new["evidence"] == store()["evidence"]


def test_both_mode_adds_every_memorys_own_rule():
    def llm(system, message, note=""):
        if "induce-store" in note:
            return json.dumps({"rules": [{"rule": "Young people are rough.", "explains": ["m_a", "m_b", "m_c"]}]})
        return json.dumps({"rule": f"Own rule for {json.loads(message)['memory']}"})

    new, _ = hide_rules(llm, store(), mode="both", samples=1, workers=1)
    assert [p["text"] for p in new["policies"]] == ["Young people are rough.", "Own rule for Anne is rough.",
                                                   "Own rule for Bob is rough.", "Own rule for Bob is kind."]


def test_corrupt_routes_rate_and_kinds():
    from collections import Counter

    from beliefbench.hidden_rules import corrupt_routes

    st = store()
    st["memories"] = [{"id": f"m_{i}", "text": f"Person {i} is rough."} for i in range(200)]
    st["evidence"] = [{"id": f"e_{i}", "text": f"Person {i} is young."} for i in range(200)]
    used = {f"m_{i}": [f"e_{i}", f"e_{(i + 1) % 200}"] for i in range(200)}
    new, log = corrupt_routes(st, used, 0.3, seed=0)
    assert 40 <= len(log) <= 80 and set(Counter(log.values())) == {"add", "drop", "swap"}
    for m, kind in log.items():
        a, b = set(used[m]), set(new[m])
        assert {"drop": len(b) == 1 and b < a, "add": len(b) == 3 and a < b,
                "swap": len(b) == 2 and len(a & b) == 1}[kind]
    assert all(new[m] == used[m] for m in used if m not in log)
    assert corrupt_routes(st, used, 0.3, seed=0) == (new, log)  # reproducible
