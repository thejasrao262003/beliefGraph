import json

import pytest

from beliefbench.lme_derived import WRITE_PROMPT, bg_decide, superseded_at, write_conclusions


@pytest.fixture(autouse=True)
def tfidf(monkeypatch):
    monkeypatch.setenv("BELIEFGRAPH_RETRIEVAL", "tfidf")


def test_bg_revises_only_conclusions_whose_used_fact_changed_after_writing():
    events = [{"update": "e_05_00", "target": "e_01_00", "relation": "supersedes"},
              {"update": "e_06_00", "target": "e_01_01", "relation": "hedges"},
              {"update": "e_01_02", "target": "e_00_00", "relation": "supersedes"}]  # before the write
    revised = superseded_at(events)
    cs = [{"id": "c_00", "uses": ["e_01_00"]}, {"id": "c_01", "uses": ["e_01_01"]},
          {"id": "c_02", "uses": ["e_00_00"]}, {"id": "c_03", "uses": ["e_02_00"]}]
    assert bg_decide(cs, revised, write_si=1) == {"c_00": "revise", "c_01": "uncertain", "c_02": "keep", "c_03": "keep"}


def test_write_keeps_only_known_fact_ids_and_flags_anchor_use():
    known = [{"id": f"e_00_0{i}", "text": t, "observed": "2023/05/01 (Mon) 10:00"} for i, t in
             enumerate(["The user ran a 5K in 27:12.", "The user has a dog.", "The user lives in Leeds."])]

    def llm(system, message, note=""):
        assert system.startswith(WRITE_PROMPT[:40]) and "e_00_00" in system
        return json.dumps({"conclusions": [{"text": "Aim for under 27:12.", "uses": ["e_00_00"]},
                                           {"text": "Suggest dog parks in Leeds.", "uses": ["e_00_01", "e_00_02", "x"]},
                                           {"text": "Bad.", "uses": ["nope"]}]})

    out, err = write_conclusions(llm, "q", known[0], known)
    assert err is None and [c["on_anchor"] for c in out] == [True, False]
    assert out[1]["uses"] == ["e_00_01", "e_00_02"]


def test_verify_checks_only_flagged_conclusions_and_sees_the_replacement():
    from beliefbench.lme_derived import VERIFY_PROMPT, bg_verify_decide

    store = [{"id": "e_01_00", "text": "PB is 27:12.", "observed": "d1"}, {"id": "e_01_01", "text": "Has a dog.", "observed": "d1"},
             {"id": "e_05_00", "text": "PB is 25:50.", "observed": "d5"}]
    events = [{"update": "e_05_00", "target": "e_01_00", "relation": "supersedes"}]
    cs = [{"id": "c_00", "text": "Aim under 27:12.", "uses": ["e_01_00"]},
          {"id": "c_01", "text": "User is a runner.", "uses": ["e_01_00"]},
          {"id": "c_02", "text": "Walk the dog.", "uses": ["e_01_01"]}]
    seen = []

    def llm(system, message, note=""):
        assert system == VERIFY_PROMPT
        body = json.loads(message)
        seen.append(note)
        assert "25:50" in body["changes_since"][0]
        return json.dumps({"decision": "revise" if "27:12" in body["conclusion"] else "keep"})

    prop = {"c_00": "revise", "c_01": "revise", "c_02": "keep"}
    out = bg_verify_decide(llm, "q", cs, store, events, 1, "d1", prop, workers=1)
    assert out == {"c_00": "revise", "c_01": "keep", "c_02": "keep"} and len(seen) == 2
