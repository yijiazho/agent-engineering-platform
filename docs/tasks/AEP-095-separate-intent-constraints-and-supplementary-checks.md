# AEP-095: Separate Intent, Constraints And Supplementary Checks

**Status:** Completed

## Context

Issue #153 failed when AnalyzeIssue invented a `diffcheck` reference and left
`onlyreadmechanged` without ownership. The existing JSON shape was valid, but
the proposal conflated requested outcomes, file restrictions and routine checks.
Prompt examples alone cannot guarantee consistent interpretation.

Issue [#164](https://github.com/yijiazho/agent-engineering-platform/issues/164)
provides a second failure shape: the legacy analyzer represented the README-only
restriction both as a changed-path evaluator requirement and as a document
predicate. Its structurally valid output failed `CONFLICTING_OWNERSHIP` before
planning. The scope restriction describes which files may change, not text
that README must contain. See the [production follow-up](AEP-094-integrate-intent-grounded-workflow-and-dogfood-gates.md#dogfood-164-production-follow-up)
for immutable execution references and the regression requirements.

This reinforces the existing separation of source-backed intent from proposed
verification. Preserve flexible paraphrases and decompositions; do not address
ownership bookkeeping errors with a whitelist of task wording or forced
document insertions. This task's Completed status covers the opt-in v2 boundary,
not activation of those contracts in the production six-Task route.

## Deliverable

A versioned opt-in analysis boundary that separates source-backed requirements,
interpretations, hard constraints and supplementary checks before planning.
Extend AEP-085/AEP-086 through explicit new contract versions where necessary;
do not reinterpret their existing payloads or production Resources.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)

## Acceptance Criteria

* Preserve the original request digest, source spans/quotes, interpretations and
  ambiguity. The controller assigns stable requirement identities after a
  structurally valid extraction; later proposals reference those identities.
  Source attribution is inspectable evidence, not proof of semantic fidelity.
* Separate required outcomes from explicit path/operation restrictions and
  optional agent-proposed checks. A supplementary `git diff --check` may supply
  useful evidence without inventing a user criterion or becoming mandatory.
* Represent an explicit restriction such as "only README.md may change" as a
  proposed constraint for trusted resolution by AEP-088 and verification by
  AEP-072/AEP-090. An Agent label never grants or broadens write authority.
* Resolve ambiguity explicitly. Do not silently narrow the user's intent,
  discard obligations, promote examples into exact literals, or transform an
  ambiguous scope into a whole-file permission. Clarification/amendments retain
  source provenance and immutable lineage.
* Plans may group several requirements into one change or use several changes
  for one requirement. Natural-language summaries, decomposition and operation
  counts are not byte-equality contracts; exact requested literals remain exact.
* Publish machine-readable findings with code, payload location, reference,
  explanation and correction disposition. Distinguish UNKNOWN_CRITERION_ID,
  UNOWNED_CRITERION, UNSUPPORTED_VERIFICATION and AMBIGUOUS_INTENT from scope,
  provenance and Policy denials. A missing capability is uncertainty, not an
  assertion that the requested outcome failed.
* Derive later reference choices from the frozen identity set where supported
  by provider schema projection, while retaining server-side reference checks.
  Schema validity never claims that natural-language intent was understood.
* Preserve malformed proposals and findings as non-authorizing attempt evidence
  for AEP-097. No proposal can certify its own interpretation, evidence or grant.

## Required Tests

Use deterministic public/synthetic equivalents of issue #153, including the
unknown `diffcheck` reference and unowned scope restriction. Cover equivalent
paraphrases and decompositions, exact sentences, examples, supplementary checks,
ambiguous paths, omitted requirements and fabricated source references. Assert
precise findings, stable identities and unchanged hard authorization boundaries.

## Scope And Compatibility

This task owns interpretation/proposal contracts and diagnostics, not a verifier
registry (AEP-096), attempt scheduling (AEP-097/AEP-091), scope grants (AEP-088),
or production promotion (AEP-094). Preserve historical failed executions and
legacy validators. Update schemas, fixtures, architecture and inspection docs.

## Design References

* [ADR-009](../adr/ADR-009-intent-grounded-execution.md)
* [Intent-grounded execution](../architecture/intent-grounded-execution.md)
* [Execution plan](../execution-plan.md)

## Implementation

`Task.spec.executionContract: intent-grounded/v2` selects a separate isolated
two-Task analysis/planning route. The production `.ai/` bundle and v1 payloads
retain their original interpretation. New `2.0.0` intent/grounding/plan contracts
and proposal/assessment schemas live under `schemas/runtime/intent-planning/v2/`.
The fixture uses new immutable Workflow/Task/Agent/Prompt/Evaluation versions.

The controller supplies exact title/body source units with digest and character
spans. It validates structural/source/coverage integrity, then freezes separate
requirement, proposed-constraint and optional-check identities. Descriptive prose
and proposed implementation targets do not determine identity. Interpretation
is not certified by source attribution, and all satisfaction remains UNKNOWN.
The complete source manifest, model interpretations and ambiguity remain evidence.

Planning receives the frozen manifest and controller-projected reference choices.
Server-side checks enforce complete requirement/constraint coverage, many-to-many
step bindings and exact literal preservation. Optional checks cannot become user
obligations or grant authority. Unknown verification and ambiguity retain review
routing; malformed proposals retain bounded findings and their original JSON as
non-authorizing EVALUATION_REPORT attempt evidence. Existing preflight/Policy
failures keep their classification. There is no new retry loop.

Typed artifact summaries expose findings/routing through safe inspection without
source or raw-proposal bodies. Amendments require an exact parent and a reason;
parent sources remain immutable. Rebuilt replay retains frozen IDs while normalizing
known v2 runtime ownership. AEP-088/096/097 and later tasks still own grants,
capability resolution, repair orchestration, verifiers and production promotion.

See [architecture and operating rules](../architecture/intent-interpretation-v2.md),
[fixtures](../../fixtures/intent-interpretation/README.md), and
[regressions](../../tests/test_intent_interpretation.py).

Existing curated KnowledgeBase sources already cover the updated README,
architecture/task material, schemas, source and tests. No production Resource or
KnowledgeBase configuration changes or derived snapshot edits are needed.

## Validation

Validation used the repository CPython 3.12 environment on Windows:

```powershell
.\.venv\Scripts\python.exe -m pytest -q --tb=short
.\.venv\Scripts\python.exe -m pytest tests/test_intent_interpretation.py -q --tb=short
git diff --check
```

* Full local suite: 2,229 passed, 4 skipped.
* Latest v2 regression run after final integrity refinements: 40 passed.
* Supporting v1/v2 contract, handler, context, inspection, Resource loader,
  provider-schema and self-hosting bundle run: 329 passed.
* Regressions cover the synthetic issue #153 unknown `diffcheck` reference,
  unowned constraint, optional checks, equivalent plans/decompositions, exact
  literals/examples, fabricated origins, request amendments, frozen identities,
  bounded proposals, persisted failure evidence and exact replay. Real scheduled
  analysis/planning uses no live provider or Tool side effects and issues no grant.
* Failed analysis invocation evidence cannot become authoritative merely because
  its declared JSON Schema Evaluation passed. Reader checks bind accepted raw
  proposals, invocation status, frozen manifests and producer evidence.
* Changed-document links, schema/fixture JSON, unchanged production Resources,
  task status totals and `git diff --check` are verified with this change.

Interpretation fidelity remains unproven by schema/source checks. Capability
resolution, scope grants, repair scheduling, candidate verification and production
promotion remain assigned to AEP-096, AEP-088, AEP-097 and later tasks.

## PR Review Follow-Up

* Recompute frozen analysis assessments after source sorting and identity
  assignment. Finding locations, ordering and bounded selection now round-trip
  through contract publication, including uncertain interpretations.
* Require a source-linked owner of each declared REQUIREMENT and CONSTRAINT
  role. Mixed-role coverage cannot hide a missing obligation of either role.
* Require at least one step for a requirement marked PLANNED. UNKNOWN requirements
  can remain step-less with review routing; global constraints need no step.
  Steps may inspect an already-satisfied outcome without requiring a mutation.

Review regressions cover reordered requirements/constraints, both missing-owner
directions, publication/read round-trips and real analysis/planning handler
evidence. On CPython 3.12, that review's v2 run passed all 51 cases; the compatibility
run below passed 225 cases. Changed-document links and `git diff --check` also passed.

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_intent_contracts.py tests/test_intent_planning.py tests/test_planning_evidence_inspection.py tests/test_inspection_cli.py -q --tb=short
```

Architecture guidance is synchronized; existing curated knowledge source paths already cover these
files. No Resource configuration or derived knowledge snapshot changes are needed.

### Model-Selection Admission Follow-Up

The planner's frozen-reference schema is now supplied to admission before its
ResolvedAgent is persisted, avoiding a conflict when `modelSelectionRef` is
configured. Declared Agent/Task schema compatibility is checked before binding
the invocation schema. Recovery checks the same projection and reuses the
existing reservation without replacing immutable admission evidence.

Regressions inspect the persisted schema before a real v2 planner dispatch,
exercise duplicate handler execution, and verify in-memory/durable admission
recovery and rejection of a changed projection. Architecture and budget admission
guidance are synchronized; curated source paths already cover these changes.

Validation on CPython 3.12:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_intent_interpretation.py tests/test_model_admission.py tests/test_analyze_issue.py -q --tb=short
.\.venv\Scripts\python.exe -m pytest tests/test_intent_planning.py tests/test_generate_patch.py -q --tb=short
```

Results: 240 passed in the intent/admission/AnalyzeIssue run; 132 passed and
1 skipped in legacy planning/patch compatibility. Changed-document links and
`git diff --check` pass. No production Resource or derived snapshot edits are needed.
