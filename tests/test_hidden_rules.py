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
