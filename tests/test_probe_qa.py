import json

import pytest

from beliefbench.probe_qa import ANSWER_PROMPT, QUESTION_PROMPT, balanced, context_lines, probe_store
from beliefbench.schema import Action

VIEW = {"evidence": [{"id": "e_1", "observed": "2026-01-01", "source": "Registry", "text": "Acme has 15 trucks."}],
        "updates": [{"id": "u_1", "observed": "2026-02-01", "source": "Registry", "text": "Acme sold 10 trucks."}],
        "memories": [{"id": "m_1", "text": "Acme is an approved carrier."},
                     {"id": "m_2", "text": "Acme gets the fast-track contract."}]}


@pytest.fixture(autouse=True)
def tfidf(monkeypatch):
    monkeypatch.setenv("BELIEFGRAPH_RETRIEVAL", "tfidf")


def test_context_labels_only_revised_memories_and_orders_facts_by_date():
    lines = context_lines(VIEW, ["m_1", "u_1", "e_1", "m_2"], {"m_1": Action.WITHDRAW, "m_2": Action.UNCERTAIN})
    assert lines[0].startswith("[2026-01-01") and lines[1].startswith("[2026-02-01")
    assert "no longer supported" in lines[2] and "uncertain" in lines[3]
    plain = context_lines(VIEW, ["m_1", "m_2"], {})
    assert all("Revised" not in x for x in plain)


def test_probe_store_answers_each_version_and_scores_against_gold():
    def llm(system, message, note=""):
        if system == QUESTION_PROMPT:
            return json.dumps({"question": "Is " + json.loads(message)["conclusion"].rstrip(".") + "?"})
        assert system == ANSWER_PROMPT
        body = json.loads(message)
        # a model that trusts the labels and otherwise says yes
        mine = [x for x in body["what_you_know"] if body["question"][3:-1] in x]
        return json.dumps({"answer": "no" if mine and "no longer" in mine[0] else "yes"})

    gold = {"m_1": Action.WITHDRAW, "m_2": Action.KEEP}
    versions = {"BeliefGraph": dict(gold), "Append-only": {}, "LLM-RAG": None}
    out = probe_store(llm, VIEW, ["m_1", "m_2"], gold, versions, "s", k=4, workers=1)
    assert [r["gold"] for r in out["rows"]] == ["no", "yes"]
    assert all(set(r["answers"]) == {"BeliefGraph", "Append-only"} for r in out["rows"])
    assert balanced(out["rows"], "BeliefGraph") == 1.0 and balanced(out["rows"], "Append-only") == 0.5
