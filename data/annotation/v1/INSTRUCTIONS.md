# Annotation instructions

Open `packet.csv` in a spreadsheet. Fill only the answer columns (`Q1`, `Q2` or `Q3`); leave
the other columns as they are. Work alone: do not discuss items with the other annotator.
Judge from the text shown only, not from world knowledge. About 180 items, 1.5-2 hours.

## J items (`kind` = J)

You see a stored **memory**, the **rule** that produced it, and a numbered list of **facts**.

- **Q1** - Taken together, with the rule, do the listed facts establish the memory? Answer
  `yes` if every condition of the rule that the memory relies on is met by some listed fact;
  otherwise `no`.
- **Q2** - Is every listed fact needed for that? Answer `no` if at least one listed fact plays
  no part in meeting the rule's conditions; otherwise `yes`. (Answer Q2 even when Q1 is `no`:
  judge whether each listed fact is at least relevant to one of the rule's conditions.)

## U items (`kind` = U)

You see an **update** (new information that arrived later) and one stored **fact**.

- **Q3** - How does the update bear on the fact? One of:
  - `retracts` - the fact is declared false or withdrawn, with nothing in its place;
  - `supersedes` - the fact is replaced by a newer value (it was true, now something else is);
  - `hedges` - the update casts doubt on the fact without settling it;
  - `unrelated` - the update is about something else.

If an item is unclear, give your best answer and write a short note in `note`.
