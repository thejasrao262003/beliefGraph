"""C3 pipeline (beliefbench.longmemeval) with a fake LLM."""

import json

from beliefbench.longmemeval import EXTRACT_PROMPT, READ_OPEN_PROMPT, pick_sessions, run_item


def item():
    s = lambda text: [{"role": "user", "content": text}, {"role": "assistant", "content": "ok"}]
    return {"question_id": "q1", "question": "How often do I do yoga?", "answer": "three times a week",
            "question_date": "2023/12/25 (Mon) 05:30", "answer_session_ids": ["a1", "a2"],
            "haystack_session_ids": ["a2", "x1", "a1"],
            "haystack_dates": ["2023/11/30 (Thu) 01:57", "2023/09/01 (Fri) 10:00", "2023/08/11 (Fri) 00:31"],
            "haystack_sessions": [s("yoga three times a week now"), s("I like tea"), s("yoga twice a week")]}


def fake(system, message, note=""):
    if system == EXTRACT_PROMPT:
        text = " ".join(json.loads(message)["user messages"])
        return json.dumps({"facts": [{"yoga twice a week": "The user does yoga twice a week.",
                                      "I like tea": "The user likes tea.",
                                      "yoga three times a week now": "The user does yoga three times a week."}[text]]})
    if system == READ_OPEN_PROMPT:
        m = json.loads(message)
        u = m["updates"][0]
        yoga = [f["id"] for f in m["facts"] if "yoga" in f["text"]]
        target = yoga[0] if "yoga" in u["text"] and yoga else None
        return json.dumps({"updates": {u["id"]: {"target": target, "relation": "supersedes" if target else None}}})
    if "careful grader" in system:
        return "yes" if "three" in message.split("Model Response:")[1].lower() else "no"
    ctx = json.loads(message)["what you know"]
    joined = " ".join(ctx)
    return "Three times a week." if "twice" not in joined else "Twice a week."


def test_sessions_are_answer_plus_distractors_in_date_order():
    assert [s[0] for s in pick_sessions(item(), 1)] == ["a1", "x1", "a2"]
    assert [s[0] for s in pick_sessions(item(), 0)] == ["a1", "a2"]


def test_superseded_fact_leaves_memory_and_methods_are_judged():
    r = run_item(fake, item(), 1, workers=1)
    assert r["facts"] == 3 and r["superseded"] == 1 and r["errors"] == []
    assert r["events"] == [{"update": "e_02_00", "target": "e_00_00", "relation": "supersedes"}]
    assert r["methods"]["BeliefGraph (current only)"]["correct"] is True
    assert r["methods"]["Append-only"]["correct"] is False  # the fake answers with the old value when both are shown


def test_all_sessions_and_recent_history_budget():
    from beliefbench.longmemeval import recent_history

    ss = pick_sessions(item(), -1)
    assert [s[0] for s in ss] == ["a1", "x1", "a2"]
    h = recent_history(ss, 120)
    assert h and all("2023/11/30" in x for x in h)  # only the newest session fits


def test_revised_facts_stay_as_labelled_history():
    from beliefbench.longmemeval import memory_lines

    lines = memory_lines([{"observed": "d1", "text": "A.", "status": "superseded", "replaced_on": "d2",
                           "replaced_by": "B."}, {"observed": "d2", "text": "B.", "status": "active"}])
    assert lines == ['[d1] A. (no longer current: replaced on d2 by "B.")', "[d2] B."]

    assert memory_lines([{"observed": "d1", "text": "A.", "status": "superseded", "replaced_on": "d2",
                          "replaced_by": "B."}], labels=False) == ["[d1] A."]
