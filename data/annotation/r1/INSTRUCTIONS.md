# R1 annotation: does a stored conclusion still hold?

A personal assistant talked with a user over many chat sessions. At one point (the `written`
date) it stored a **conclusion** about the user: an inference, plan or recommendation. Later the
user said something that changed one fact about their life. You decide, for each conclusion,
whether it still holds **at the end of the conversation history**.

Each row of `packet.csv` gives:

- `conclusion`: the stored conclusion, written on the `written` date;
- `old_evidence`: what the user said in an earlier session about the fact that later changed;
- `new_evidence`: what the user said later about that same fact (the updated value);
- `later_facts`: facts the assistant learned after the conclusion was written that are most
  related to it, with dates (extracted automatically from the user's messages; may be imperfect).

The changed fact may or may not be related to the conclusion. Many conclusions are about other
things entirely; judge each on its own content.

## Labels

- `keep`: the conclusion is still correct and useful as written, given everything the user said
  later. Small wording issues do not matter.
- `revise`: something the user said later (in `new_evidence` or `later_facts`) makes the
  conclusion wrong or outdated as written, e.g. it states an old number, place, status or plan
  that has since changed, or it rests on such a fact.
- `uncertain`: a later statement casts real doubt on the conclusion without settling it.

Judge what the user actually said. Do not guess about facts that are not shown. If nothing shown
contradicts or outdates the conclusion, label it `keep`.

Write a CSV with columns `uid,label,note` (note optional, a few words when the case is unclear),
one row per packet row, same `uid`s.
