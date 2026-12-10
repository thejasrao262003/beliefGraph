# Datasheet: BeliefGraph revision benchmark

Follows the questions of *Datasheets for Datasets* (Gebru et al., 2021). It covers the stores in
`data/rendered/` that the paper evaluates on.

## Motivation

**Purpose.** The benchmark tests selective belief revision in agent memory. A store holds
facts, rules and derived memories, all as text, and receives a stream of updates. After every
update each memory has a gold action: keep, withdraw, recompute or mark uncertain. The
benchmark scores both failure directions: stale memories (should have been revised, were kept)
and over-invalidation (should have been kept, were revised). Gold justification structure
(OR-of-AND sets of premises) is given, so errors can be traced to the graph or to the reading
of an update.

**Creators and funding.** One independent author; no external funding.

## Composition

| Dataset | Directory | Source | Stores | Memories | Updates |
|---|---|---|---|---|---|
| Small scenarios | accepted items of `pilot40-render-v10`, `validate-v11`, `validate-v11-f3-retry`, `validate-v12` | ours | 63 | 301 | 1-4 each |
| Long dossiers | `long-s300-p0` ... `long-s300-p4` | ours | 36 | 579 | 209 |
| ProofWriter | `proofwriter-v1` | Tafjord et al. 2021 | 36 | 266 | 159 |
| STALE v2 | `stale-v2` | STALE (2026) | 37 | 296 | 185 |
| MQuAKE-T | `mquake-t-v1`, `mquake-t-big120`, `mquake-t-big360` | Zhong et al. 2023 | 36 / 1 / 1 | 423 / 140 / 443 | 70 / 96 / 96 |

Each store directory has:
- `system/`: what a system sees (facts with source and date, rules, memories, updates);
- `eval/`: gold (justifications, rule of each memory, update readings, actions after every update);
- for our rendered sets, `raw/` (renderer calls), `review.*` and `leak-report.json`.

**Instances.** One instance is a store with its update stream. Every item is a short English
sentence. Facts carry an observation date and a source, for example a user statement, an audit
portal or an anonymous forum.

**Labels.** Gold actions are not annotated by hand. They are computed by a deterministic
labeller (`src/beliefbench/labeler.py`), a JTMS-style propagation over the gold justifications
and gold update readings. Our own data starts from a sampled graph and is then rendered to text,
so the structure is exact by construction. Text can still fail to express that structure, and
the rendering checks below look for that.

**Sensitive content.** Long dossiers describe fictional people and organisations. STALE texts
are LLM-generated personas from the STALE release. MQuAKE-T uses public Wikidata facts about
real public figures and entities (for example heads of government). There are no personal data
about private individuals.

**Known noise.**
- STALE: an LLM review of 40 converted items judged gold clearly correct for 37.
- Long dossiers: before the stream-date fix (`beliefbench.stream.merge`, 2026-12-10), four
  dossiers (d008, d015, d021, d034) had updates dated before the fact they change. Results
  from that date on use the fixed stream.

## Collection and generation

- **Ours (small scenarios, long dossiers).** A generator (`src/beliefbench/generate.py`)
  samples a justification structure: chains, multiple OR supports, AND premises with an
  alternative, weak or hedged updates. Long dossiers compose 4-7 such motifs around one entity,
  with shared facts and 4-8 updates. Each node is then rendered to text by Gemini 3.5 Flash
  (`src/beliefbench/render/`). Rendered stores must pass automatic leak checks (no memory may
  state its own justification) and consistency checks, plus a review. Acceptance review used an
  LLM (Claude); human reviewers checked the early pilots. The labeller was differentially tested
  against Veritas-TMS.
- **ProofWriter.** Depth-5 theories with natural-language rules, open world, no negation.
  Facts are base facts, memories are derived conclusions, and justifications come from
  `allProofs`. We add 3-6 typed updates per theory. Script: `scripts/convert_proofwriter.py`.
- **STALE.** An earlier user statement is the fact, the plan that presupposes it is the memory,
  and the later statement that implicitly changes it is the update. Stores are packed so that no
  update has two plausible targets. Script: `scripts/convert_stale.py`.
- **MQuAKE-T.** Single-hop Wikidata facts, multi-hop conclusions as memories, the real temporal
  edit as the update. 20% of edits are attributed to an unverified source (gold: uncertain).
  Script: `scripts/convert_mquake.py`.

All conversions are seeded and deterministic given the upstream file.

## Preprocessing

For the conversions: deduplication of identical facts within a store (MQuAKE), and diverse
packing (STALE v2). Each converter's docstring lists the exact rules.

## Uses

**Intended.** Evaluating memory-revision methods for LLM agents, and diagnosing whether errors
come from dependency structure or from reading updates.

**Not intended.** Training data for deployed systems. Claims about real people: MQuAKE-T facts
were true at their Wikidata snapshot and may be out of date.

**Limits.** Rules are stated as text in every store; real assistants often apply unwritten
rules. Our own sets are synthetic and rendered by one model family.

## Distribution

- Released in this repository; code under the MIT license.
- Upstream terms apply to converted data:
  - MQuAKE: MIT (princeton-nlp/MQuAKE LICENSE).
  - STALE: CC-BY-4.0 (Hugging Face STALEproj/STALE).
  - ProofWriter: downloaded from the Hugging Face mirror `tasksource/proofwriter`, whose card
    states no license. **Open item:** confirm AllenAI's ProofWriter terms before redistributing
    the converted ProofWriter stores.
- Every model call made in the experiments is cached under `data/beliefgraph/*/raw/`, so all
  results can be replayed without model access.

## Maintenance

Maintained by the author through the GitHub repository. Report issues there. Fixes are
recorded in git history and in this datasheet's known-noise list.

## Human validation

`scripts/make_annotation_packet.py` builds a 180-item packet (`data/annotation/v1/`) with 45
items per dataset:
- J items: does a justification set establish a memory, and is every listed fact needed? Half
  of them are corrupted on purpose.
- U items: how does an update bear on a fact?

`scripts/score_annotation.py` reports Cohen's kappa between two annotators, agreement with the
key, and how often both accept the uncorrupted gold. The packet has not been annotated yet.
