# Dynamic planning pilot — development cases (dynamic-v1)

Status: **agent-drafted development material, human review pending.** This is
a diagnostic pilot package for the first dynamic-planning tranche
(task `20260909-dynamic-planning-pilot`). It is not a frozen benchmark, not
formal accuracy evidence, and not real model output.

## Layout

- `generation-inputs.json` — four development generation inputs
  (`dyn-f1-stored-news-summary`, `dyn-f2-march-market-comparison`,
  `dyn-f3-async-historical-snapshot`, `dyn-i1-insurance-payments`), drafted
  from the protocol case drafts F1/F2/F3/I1. Generation inputs contain only
  request, context reference, allowed input bindings, output needs and
  policy — no requirement labels, capability tags or equivalence examples.
- `evaluation-gold.json` — the separated evaluator packets with mandatory
  requirements and counterexamples. The generation code path has no
  parameter that can read this file; a sentinel test proves prompt bytes are
  unchanged when evaluator content changes.
- `contexts/finance.json` — one shared neutral four-table package, the exact
  sanitized projection of the public demo DDL transferred as
  `SCHEMA-REFERENCE.md` (source SHA-256
  `0b44329949a1c392f28f62153dbd85bbdb4247e289806350fc7c9fda2cc9c7a9`).
  Every finance case sees this same package; it is never gold-selected per
  case. `publishedDate` and statement `date` are TEXT; uniqueness of
  statement/news fields is not established; quarter vocabulary is unverified.
- `contexts/insurance.json` — explicitly synthetic schema/data for case I1.

## Honest coverage state

Cases F1/F2/F3 are **partial drafts**: some requirements are expected to stay
`unresolved` or `unsupported` against the `dynamic-operators/v1` vocabulary
(F1 first-nonblank text fallback; F2 absent-entity null+flag while the
aggregate emits only present groups and the constant-key inner join drops a
missing ticker; F3 TEXT-date latest-selection and quarter semantics). These
gaps are recorded explicitly in the packets and stay visible in every
assessment summary; nothing is silently simplified. Case I1 is fully
representable.

## Constraints and limitations

- All cases: `split=dev`, `retrieval_eligible=false`,
  `annotation_status=draft_by_agent`, human review pending; no invented
  human names or decisions.
- `complete_pass` is unavailable in this tranche; `provisional_agent_pass`
  is the maximum attainable outcome, and only from agent-kind grounded
  records.
- No held-out quotas, no gold memory, no formal accuracy data.
- No code in this tranche accesses archives, databases, S3 or raw private
  rows; the finance package is a public-DDL projection, insurance is
  synthetic.
- Business execution, Lumilake admission and output quality are not
  evaluated here (`business_execution=not_run`, `lumilake_admission=not_run`,
  `output_quality=not_evaluated`).