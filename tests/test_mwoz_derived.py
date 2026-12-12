from beliefbench.mwoz_derived import _vals, bg_decide, conclusions_of, score

DB = {"restaurant": [{"name": "golden wok", "area": "north", "food": "chinese", "pricerange": "moderate"},
                     {"name": "the nirala", "area": "north", "food": "indian", "pricerange": "moderate"}],
      "hotel": [], "attraction": []}


def _u(text, sv):
    return {"speaker": "USER", "utterance": text,
            "frames": [{"service": "restaurant", "state": {"slot_values": {f"restaurant-{k}": v for k, v in sv.items()}}}]}


def _s(text):
    return {"speaker": "SYSTEM", "utterance": text, "frames": []}


def test_gold_change_when_constraint_moves_off_the_venue():
    d = {"dialogue_id": "X", "turns": [
        _u("chinese in the north", {"food": ["chinese"], "area": ["north"]}),
        _s("Golden Wok is a nice chinese place in the north."),
        _u("actually make it indian", {"food": ["indian"], "area": ["north"]}),
        _s("The Nirala serves indian food."),
        _u("book for 2 at 1400", {"food": ["indian"], "area": ["north"], "bookpeople": ["2"], "booktime": ["1400"]}),
        _s("Booked at the nirala, reference number AB12."),
        _u("thanks", {"food": ["indian"], "area": ["north"], "bookpeople": ["2"], "booktime": ["14:00"]}),
    ]}
    cs = conclusions_of(d, DB)
    assert [(c["turn"], c["kind"], c["venue"], c["gold"]) for c in cs] == [
        (1, "recommendation", "golden wok", "change"),
        (3, "recommendation", "the nirala", "keep"),
        (5, "booking", "the nirala", "keep"),  # 1400 and 14:00 are the same time
    ]


def test_value_normalisation():
    assert _vals(["9:15", "09:15"]) == {"0915"}
    assert _vals(["guesthouse"]) == {"guest house"}


def test_propagation_and_score():
    cs = [{"id": "a", "turn": 1, "uses": ["e1"], "gold": "change"},
          {"id": "b", "turn": 3, "uses": ["e2"], "gold": "keep"}]
    ev = [{"target": "e1", "relation": "supersedes", "turn": 2}, {"target": "e2", "relation": "supersedes", "turn": 2}]
    d = bg_decide(cs, ev)
    assert d == {"a": "revise", "b": "keep"}  # e2 changed before b was written
    s = score([{"conclusions": cs, "decisions": {"BG": d}}], "BG")
    assert s["balanced"] == 1.0
