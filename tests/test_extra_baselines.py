"""Offline tests of the stronger baselines (fake LLMs, no model calls)."""

import json

from beliefbench.extra_baselines import (SG_EDGE_PROMPT, SG_VERIFY_PROMPT, StateGraphStyle, _drop_cycles,
                                         cascade_justifications, llm_agentic_store, llm_rederive)
from beliefbench.schema import Action
from beliefgraph.core import UpdateReading, revise


def _view():
    ev = [{"id": f"e_{i}", "observed": "2026-01-0%d" % (i + 1), "source": "user", "text": t}
          for i, t in enumerate(["Priya lives in Seattle.", "Priya runs three times a week.",
                                 "Priya's employer reimburses gym memberships."])]
    mems = [{"id": "m_0", "text": "Recommend a Seattle gym membership to Priya."},
            {"id": "m_1", "text": "Weekend plan with a Saturday gym session."}]
    ups = [{"id": "u_0", "observed": "2026-03-01", "source": "anonymous forum", "text": "The gym reimbursement ended."}]
    return {"scenario": "s0", "evidence": ev, "memories": mems, "updates": ups,
            "policies": [{"id": "p_0", "text": "Recommend a local gym if the user exercises or the employer pays."}]}


def test_cascade_collapses_alternatives_into_one_and_set():
    j = {"m_0": [["e_0", "e_1"], ["e_0", "e_2"]], "m_1": [["m_0"]], "m_2": []}
    assert cascade_justifications(j) == {"m_0": [["e_0", "e_1", "e_2"]], "m_1": [["m_0"]], "m_2": []}
    view = _view()
    readings = {"u_0": UpdateReading("e_2", "retracts", "high")}
    # with OR structure m_0 survives through {e_0, e_1}; the cascade withdraws it and its dependent
    assert revise(view, j, {}, readings)["m_0"] is Action.KEEP
    casc = revise(view, cascade_justifications(j), {}, readings)
    assert casc["m_0"] is not Action.KEEP and casc["m_1"] is not Action.KEEP


def test_agentic_follows_look_ups_then_stops():
    calls = []

    def llm(system, message, note):
        calls.append(note)
        shown = {m["id"] for m in json.loads(message)["memories"]}
        if note.endswith(".h0"):
            return json.dumps({"changes": {"m_0": "recompute"}, "look_up": ["weekend plan gym"]})
        return json.dumps({"changes": {m: "recompute" for m in shown & {"m_0", "m_1"}}, "look_up": []})

    out, errors = llm_agentic_store(llm, _view(), "s0 agentic1", k_items=1)
    assert calls == ["s0 agentic1.h0", "s0 agentic1.h1"] and not errors
    assert out["m_0"] is Action.RECOMPUTE and out["m_1"] is Action.RECOMPUTE


def test_rederive_asks_once_per_memory():
    notes = []

    def llm(system, message, note):
        notes.append(note)
        return json.dumps({"action": "uncertain" if json.loads(message)["memory"]["id"] == "m_0" else "keep"})

    out, errors = llm_rederive(llm, _view(), "s0 rederive1", workers=1)
    assert sorted(notes) == ["s0 rederive1.m_0", "s0 rederive1.m_1"] and not errors
    assert out == {"m_0": Action.UNCERTAIN, "m_1": Action.KEEP}


def test_stategraph_style_strict_failure_is_verified_and_weak_failure_downweights():
    def llm(system, message, note):
        msg = json.loads(message)
        if system == SG_EDGE_PROMPT:
            ids = [c["id"] for c in msg["candidates"]]
            if msg["memory"]["id"] == "m_0":  # strict on reimbursement, weak on running
                return json.dumps({"edges": {i: {"e_2": "strict", "e_1": "weak"}.get(i, "none") for i in ids}})
            return json.dumps({"edges": {i: "strict" if i == "m_0" else "none" for i in ids}})
        assert system == SG_VERIFY_PROMPT
        return json.dumps({"supported": any("runs" in t for t in msg["remaining"])})

    sg = StateGraphStyle(llm, workers=1)
    view = _view()
    deps = sg.build(view)
    assert deps["m_0"] == {"e_2": "strict", "e_1": "weak"} and deps["m_1"] == {"m_0": "strict"}
    # reimbursement retracted: m_0 fails strictly, but the verifier finds support through running
    acts, _ = sg.revise(view, deps, {}, {"u_0": UpdateReading("e_2", "retracts", "high")}, "s0 sgverify1")
    assert acts["m_0"] is Action.KEEP
    # running retracted: only a weak dependency failed -> uncertain
    acts, _ = sg.revise(view, deps, {}, {"u_0": UpdateReading("e_1", "retracts", "high")}, "s0 sgverify1")
    assert acts["m_0"] is Action.UNCERTAIN and acts["m_1"] is Action.KEEP


def test_drop_cycles_breaks_memory_loops():
    deps = {"m_0": {"m_1": "strict", "e_0": "strict"}, "m_1": {"m_0": "strict"}}
    _drop_cycles(deps)
    assert not ("m_1" in deps["m_0"] and "m_0" in deps["m_1"]) and deps["m_0"]["e_0"] == "strict"
