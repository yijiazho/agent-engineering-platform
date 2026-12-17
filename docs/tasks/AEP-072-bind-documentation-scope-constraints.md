# AEP-072: Bind Documentation Scope Constraints to Patch Evidence

**Status:** In Progress

## Context

The live test for [GitHub issue #120](https://github.com/yijiazho/agent-engineering-platform/issues/120)
requested a README example and explicitly required a documentation-only change
with no runtime modifications. At repository revision
`294b3e8ebf98a791c8d2569dae9ae0b12d37d1a4`, WorkflowExecution
`workflowexecution-97e02476-453a-59d6-a8f7-34e3226c3e8e` failed its first
AnalyzeIssue Task. Its AgentInvocation recorded:

```text
EVALUATION: structured output does not match outputSchema:
every acceptance criterion requires document or evaluator ownership
```

The model gave the issue's `AC-DOCS-ONLY-NO-RUNTIME` criterion no planning
predicate or evaluator requirement. It also invented a separate
`git diff --check` criterion that the issue did not request. Exact replay
`workflowexecution-replay-379a07e2-c3e1-4bc7-8af7-629b3d792e65` reused
the historical ContextPackage and dispatched a new AnalyzeIssue attempt, but
its model output instead attached `PATCH_EVALUATION/DIFF_CHECK_PASSES` to
`ER-DIFF-CHECK-README`, which was not an acceptance criterion. That invocation
failed with:

```text
EVALUATION: structured output does not match outputSchema:
unsupported evaluator-owned requirement; expected PATCH_EVALUATION/DIFF_CHECK_PASSES
```

Both outputs passed the declared JSON Schema Evaluation. The later deterministic
AnalyzeIssue callback rejected their criterion ownership, so both
AgentInvocations recorded `outputSchemaValidation: FAILED` and no
`ISSUE_ANALYSIS` artifact was published. The source and replay records are
immutable diagnostic evidence; do not rewrite, reclassify, or replay them to
make this task appear complete.

The current contract supports document predicates and only one typed evaluator
requirement: an explicitly requested `git diff --check`. A constraint on the
*set of changed files* is neither a document predicate nor that diff check.
The Issue Analyzer prompt says to leave unsupported outcomes explicit, but its
output schema has no explicit unsupported criterion disposition, while
`_validate_evaluator_owned_requirements` requires every criterion to have one
of the two existing owners. The model therefore cannot produce an accepted,
truthful analysis for this issue. The invalid replay requirement is a second
model response to the same contract gap, not evidence that the issue requested
a diff check.

## Deliverable

Add a typed, deterministic ownership path for acceptance criteria that restrict
which files a patch may change. Bind an exact documentation target such as
`README.md` to a Patch Evaluation requirement that checks the final diff's
changed paths. If an issue's scope cannot be established from its immutable
input and trusted repository evidence, represent the criterion explicitly as
unsupported and keep publication closed. Align the Issue Analyzer, Planner,
Patch Evaluation, Resources, and inspection evidence with that contract.

## Dependencies

* AEP-025
* AEP-027
* AEP-029
* AEP-030
* AEP-040
* AEP-052
* AEP-055
* AEP-056
* AEP-066
* AEP-068
* AEP-057
* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)

## Acceptance Criteria

* A credential-free regression derived from issue #120 reproduces both stored
  semantic failures while showing that the declared JSON Schema Evaluations
  pass. It distinguishes model output validation from later schema evaluation.
* AnalyzeIssue can bind the explicit `README.md`-only criterion to a versioned,
  typed changed-path requirement. The requirement cites the issue's stable
  criterion ID and does not authorize a mutation, select an editable region,
  or turn a model-proposed path into trusted authority.
* Patch Evaluation checks actual changed paths against the trusted scope at the
  pinned revision. A patch that changes runtime code or another undeclared
  path fails even if a model plan lists that path; a README-only patch can pass.
* A criterion with no safe document or evaluator owner has an explicit
  unsupported disposition that survives planning and prevents publication.
  Missing, duplicate, unknown, or conflicting criterion references still fail
  closed during AnalyzeIssue validation.
* The Issue Analyzer Prompt does not encourage filler evaluator requirements.
  Deterministic validation rejects an invented `git diff --check` criterion or
  requirement like the replay's `ER-DIFF-CHECK-README`; a model-authored
  criterion is not proof that the source issue requested that check. Invalid
  bindings retain decisive semantic failure evidence.
* Strict provider schemas, AnalyzeIssue Task and Agent output contracts,
  versioned Prompt and Evaluation Resources, Planner classifications, Patch
  Evaluation, deterministic fixtures, and documentation agree on the new
  requirement and unsupported disposition.
* Tests cover a supported documentation scope, an out-of-scope changed file,
  an unrepresentable constraint, an invented evaluator criterion, source/replay
  output variation, and source execution immutability. A controlled follow-up
  issue reaches at least BuildImplementationPlan without this ownership failure;
  AEP-043 retains the separate six-Task live publication gate.

## Implementation Notes

Preserve AEP-068's fail-closed rule for unknown evaluator pairs and AEP-067's
server-derived edit spans. A changed-path requirement is an evaluation of the
final patch, not permission to edit every file in its allowed set. Use the
existing path normalization and immutable issue, plan, and diff evidence where
possible. Do not treat a model's invented `git diff --check` criterion as proof
that the user requested one.

## Implementation Decisions And Status

The implementation uses a versioned extension of the legacy documentation
workflow (`ownershipVersion: documentation-scope/v1`), with source-bound,
non-authorizing evaluator evidence. It reuses AEP-085/AEP-086's immutable
source/evidence principles without connecting their isolated artifact route to
legacy downstream consumers or promoting AEP-094 prematurely.

Explicit exact-file restriction forms resolve to a bounded finite path set.
Model-proposed paths and summaries are not authority: original Event source
lines are checked during analysis and again during Context Builder materialization,
then bound to request digest, revision and immutable selection identity. General
documentation taxonomies and behavior restrictions remain unsupported.
The scope verifier checks actual Git paths (both rename endpoints) as a subset
of the restriction; content requirements separately establish required changes.
Existing server-derived edit spans, capability and publication gates remain.

Unsupported criteria have their own disposition without invented paths/regions,
survive planning, and block acceptance/publication. An entirely unsupported plan
has no authorized files. New provider/Task/Agent/Evaluation schemas and Prompt
versions agree; historical contracts remain version-specific.

See [operations and compatibility](../operations/documentation-scope.md), the
[schema](../../schemas/runtime/documentation-scope/v1/issue-analysis.schema.json),
[fixture](../../fixtures/documentation-scope/supported-analysis.json), and
[regressions](../../tests/test_documentation_scope.py).

The controlled live follow-up reaching BuildImplementationPlan remains open.
No live deployment, new GitHub issue, historical replay or evidence rewrite is
performed by this local implementation. AEP-072 remains In Progress until that
acceptance evidence is recorded; AEP-043 retains its separate live publication
gate. Existing curated KnowledgeBase source paths cover README, architecture,
task documents, schemas, source and tests; these maintained sources describe the
new contract and link its fixtures/runbook. No KnowledgeBase configuration
change or hand-edited derived snapshot is needed.

## Local Validation

Validation used the repository CPython 3.12 environment on Windows:

```powershell
.\.venv\Scripts\python.exe -m pytest -q --tb=short
.\.venv\Scripts\python.exe -m pytest tests/test_documentation_scope.py -q --tb=short
git diff --check
```

* Full local run: 2,229 passed, 4 skipped.
* Latest scope regression run after the final integration refinements: 43 passed.
  These cover schema-valid semantic failures, source binding, equivalent valid
  path-member choices, unsupported criteria, real scheduled analysis/planning,
  persisted scope consumption by GeneratePatch, actual-diff rejection and rollback.
* Supporting analysis/planning/context/patch/generation/inspection/provider/bundle
  run: 287 passed, 1 skipped. That skip is the existing POSIX executable-mode
  test on Windows; no AEP-072 regression is skipped.
* Changed-document relative links, JSON/UTF-8 consistency, matching provider/
  Task/Evaluation schemas, 97-task status totals and `git diff --check` pass.

These local results do not close the controlled live follow-up criterion.
