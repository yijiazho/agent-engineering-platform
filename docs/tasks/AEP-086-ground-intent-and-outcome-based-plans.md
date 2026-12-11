# AEP-086: Ground Intent And Outcome-Based Plans

**Status:** Completed

## Context

The live Planner classified a text-absence criterion as REQUIRED_INSERTION with an empty list. Analysis also confused quoted issue syntax and explicit content requirements.

## Deliverable

AnalyzeIssue and BuildImplementationPlan support for the new intent and outcome contracts using existing exact file/region/definition evidence.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-029](AEP-029-implement-analyzeissue-task-handler.md)
* [AEP-030](AEP-030-implement-buildimplementationplan-task-handler.md)
* [AEP-053](AEP-053-bind-planning-decisions-to-exact-repository-evidence.md)
* [AEP-068](AEP-068-support-multi-scope-planning-evidence.md)

## Acceptance Criteria

* Preserve original requirement identity/source and explicit restrictions; reject invented obligations and route unresolved interpretation to review rather than silently changing intent.
* Represent supported presence, absence, replacement and structural conditions independently of operation types/counts. Exact insertions remain assertions only where explicitly requested.
* Plans propose strategy, grounded targets, context needs and verification obligations. They cannot grant edit permission or fabricate evaluator success.
* Retain unsupported verification as UNKNOWN with reasons; permit safe planning to continue without claiming acceptance. DIFF_CHECK_PASSES is not a substitute for functional or content verification.
* Reject stale/cross-execution grounding and dropped criteria; allow paraphrases and equivalent decompositions. Expose context/scope requests using AEP-085 contracts.
* Keep legacy schemas/validation version-specific. Publish new artifacts only after structural and supported semantic checks; no global removal of insertion guards.

## Required Tests

Regress the observed absence/empty-insertion failure, misleading blockquote, invented diff-check criterion, criterion omission, shared outcomes, ambiguity and unsupported tests. Show new-mode acceptance of safe non-insertion plans and continued legacy fail-closed behavior.

## Scope And Compatibility

Implement only this boundary of ADR-009. Keep current production behavior until
an explicitly versioned route enables the new contracts. Preserve historical
runtime objects and legacy schema interpretation. No Artifact becomes a
Resource; Agents do not retrieve knowledge or control scheduling. Update affected
schemas, fixtures, curated sources, architecture, runbooks and task status with
implementation. Do not claim an unimplemented graph, verifier or live pilot.

## Design References

* [Intent-grounded execution](../architecture/intent-grounded-execution.md)
* [ADR-009](../adr/ADR-009-intent-grounded-execution.md)
* [Execution plan](../execution-plan.md)

## Implementation

### Clarified Acceptance Boundary

| Acceptance criterion | Deterministic checks and evidence | Residual boundary |
| --- | --- | --- |
| Preserve source identity/restrictions | request_sources anchors/digest; _prepare_analysis source coverage, bounded literal/polarity checks and restriction intersections | Source roles and arbitrary natural-language interpretation remain cognitive; multiline source identity is line-based |
| Outcome conditions independent of edits | Typed outcomes and OUTCOME_PLAN assertions; absence-only and structural regressions | No candidate verifier is enabled |
| Strategy, targets and verification | Revision-bound Context Builder grounding; no grant or candidate-result issuance | Proposed strategy is not permission or correctness proof |
| UNKNOWN and safe planning | _assessment capability/routing and UNKNOWN satisfaction; unsupported/ambiguous plan tests | Optional criteria conservatively affect readiness; advisory checks do not become acceptance |
| Stale evidence and complete coverage | _read_assessment ownership/evaluation checks; _prepare_plan criterion/outcome/target coverage; v2 pair coverage; replay tests | V1 retains independent coverage; paraphrases do not establish arbitrary predicate equivalence |
| Version-specific compatibility | Separate v1/v2 proposal schemas, strict Task route selection, staged output validation and legacy full-suite regressions | Production Resources and historical objects retain their original interpretation |

The opt-in `intent-grounded/v2` route resolves outcome/target ambiguity through
per-outcome `targetIndexes` (nonempty when targets are known). Every outcome target is associated and
every pair must survive planning, including combined/split assertions. Swapped,
overbroad or missing pairs fail EVALUATION before authoritative plan publication.
`readOnlyTargets` materialize advisory context without outcome coverage or scope
promotion. Planner `suggestedChecks` remain bounded assessment evidence rather
than invented user acceptance obligations. Conflicting restrictions/targets retain
review routing. Both routes retain line-based identities and conservative optional
criterion completeness. General semantic equivalence and acceptance policy remain
explicit limitations.

V2 proposals/assessments use separate schemas under
`schemas/runtime/intent-planning/v2/`; assessment schemaVersion is `2.0.0`.
AEP-085 payloads stay `1.0.0`. The separately pinned v2 fixture increments changed
cognitive Resources to `3.0.0` and the Workflow to `2.0.0`; v1 fixtures and
production Resources are unchanged.
See the operations guide for complete configuration and examples. AEP-088 and
AEP-090 must preserve the assessment associations when adding downstream consumers.

Clarification validation on CPython 3.12.1:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_intent_planning_v2.py -q
.\.venv\Scripts\python.exe -m pytest -q
git diff --check
```

The v2 focused run passed 25 tests. The final full suite passed 1,892 tests with
4 skipped, including v1/legacy contracts, replay and the final separately
versioned v2 Workflow fixture. Both proposal fixtures and all new schemas
validate; 191 changed-document local links resolve and all 94 task statuses
match the execution plan. Existing curated KnowledgeBase source paths cover
the updated maintained facts; no derived snapshot or production Resource changes
are needed. Validation-image inputs are unchanged, so no Docker image gate is
required for this clarification.

### Original V1 Implementation

`Task.spec.executionContract: intent-grounded/v1` selects separate analysis and
planning hooks while reusing existing model admission, invocation, budgets,
Evaluation and persistence. DAG resolution confines the route to AnalyzeIssue
followed by BuildImplementationPlan and rejects mixed/downstream legacy consumers.
Production `.ai/` Resources and legacy insertion validation remain unchanged.

Version `1.0.0` schemas under `schemas/runtime/intent-planning/v1/` define strict
analysis/planning proposals and pre-candidate PLANNING_ASSESSMENT payloads, stored
as EVALUATION_REPORT artifacts. The AEP-085 contracts and historical readers are
unchanged. Controller-owned source anchors, IDs, request digest and restrictions
separate trusted identity from cognitive interpretation; unsupported general
natural-language semantics remain explicit uncertainty, not deterministic proof.

Context Builder's `intent-request` and `intent-grounding` categories materialize
bounded, revision/snapshot/digest-bound file, region, absent-file and definition
evidence. Missing/ambiguous/oversized units carry omissions. Complete plans preserve
criterion/outcome coverage without insertion maps, operation counts or prose
equality. Unsupported verification and ambiguity can retain a grounded plan with
review routing; missing grounding prevents a partial authoritative plan.

PR #148 review regressions enforce every declared target as well as every outcome
per criterion, while allowing combined/split assertions and distributed outcomes.
Python definition source digests use the indexer's BOM-aware decoding convention;
preimage digests and byte spans remain bound to the original blob. Ambiguity reasons
are deduplicated after all outcome processing so example-derived replacements
retain explicit UNKNOWN/review evidence. No schema or production Resource changes
are needed for these corrections.

Further PR #148 regressions assess each outcome before aggregating capability,
so supported mixed text/structure criteria retain readiness while unsupported,
ambiguous and ungrounded criteria retain blocking dispositions. Immutable request
bound violations fail preflight as nonretryable CONFIGURATION errors with their
actual reason and safe diagnostic metadata, without context or model dispatch.
Boundary-sized source lines and source-unit sets remain accepted.

Additional PR #148 review regressions retain explicit text-polarity conflicts as
ambiguities requiring review, accept indented restrictions containing imperative
path names, and rebuild intent-route replay context with stable semantic identity.
Replay normalization preserves payloads and reference relationships while excluding
execution ownership and derived token counts; persisted evidence remains intact,
and changed analysis is rejected before Planner dispatch.

Controller-added ambiguity reasons are deduplicated and consolidated within the
v1 criterion's 16-item bound. Overflow retains 15 reasons plus a review summary;
the assessment preserves all original restriction source lines and model
interpretations/ambiguities. Large restriction sets and full model lists retain
UNKNOWN/review evidence instead of failing schema validation.

All pre-candidate satisfaction results remain UNKNOWN. Planning readiness is
separate from acceptance and Task lifecycle status. Context/scope/clarification
requests become bounded AEP-085 proposals without issuing grants, scheduling work
or resetting the existing execution budget. Entire output bundles are validated
through a staging overlay before durable publication begins; completed duplicate
calls reuse immutable evidence without provider redispatch.

The [operations guide](../operations/intent-grounded-planning.md) documents exact
configuration, supported source/restriction syntax, structural/text capability
boundaries, review routing and deferred orchestration. The separate fixture graph
under `fixtures/intent-planning/` pins all changed cognitive Resources explicitly;
no production Resource promotion or derived snapshot edit is performed. Existing
curated KnowledgeBase source paths already cover the changed maintained files.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_intent_planning.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_intent_planning.py tests/test_context_builder.py tests/test_execution_replay.py tests/test_inspection_cli.py -q
.\.venv\Scripts\python.exe -m pytest
git diff --check
```

CPython 3.12.1 validation after PR review fixes passed: 186 focused
intent/context/replay/inspection tests, including 94 intent integration/boundary
cases; full suite 1,867 passed and 4 skipped. Legacy handler, contract, schema, context and
self-hosting regressions are included in the full suite. Changed-document links,
all 94 task statuses/counts and whitespace checks pass. No validation-image,
wheelhouse or production validation inputs changed, so the Docker image gate is
not required.
