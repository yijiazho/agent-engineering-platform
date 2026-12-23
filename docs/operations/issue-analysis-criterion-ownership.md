# Issue Analysis Criterion Ownership

A successful provider response can still fail AEP semantic validation. JSON Schema
checks structure; AnalyzeIssue also checks how every acceptance criterion is
owned and verified before publishing an ISSUE_ANALYSIS artifact.

This guide describes the repository's versioned legacy route. AEP-085 adds separate
[intent-grounded payload contracts](../architecture/intent-grounded-contracts.md)
that can express absence and many-to-many outcome coverage. AEP-086 implements
these in an [explicit opt-in planning route](intent-grounded-planning.md). The
repository Resources still select the legacy route and its insertion checks below.
AEP-072 extends that route with `documentation-scope/v1`; selecting these new
Resources in a live deployment and recording its controlled follow-up remain
pending. See [documentation scope](documentation-scope.md).

## Content And Evaluator Criteria

A document criterion such as "README reports 68 of the 84 tasks complete" belongs
to `planningPredicates`. Its `acceptanceCriterionInsertions` entry lists the
required text. It must not also appear in `evaluatorRequirements`.

Only a criterion explicitly requiring `git diff --check` may use the typed pair
`PATCH_EVALUATION` / `DIFF_CHECK_PASSES`. In the new ownership version, the
original Event source line must explicitly request that check; model-authored
criterion text alone is insufficient. That criterion has an empty
`requiredInsertions` array and no document predicate. A content-only issue must
have `evaluatorRequirements: []`; the field is required, but need not contain an
entry. Diff correctness, one-line scope, syntax, build/test results, and absence
of dependencies are not synonyms for that whitespace check.

Every criterion ID needs exactly one insertion-map entry and explicit ownership.
An empty insertion array does not establish ownership. The new ownership version
also supports `CHANGED_PATHS_WITHIN_SCOPE` for source-bound exact-file restrictions,
and `unsupportedCriteria` entries for outcomes without a safe verifier. Unsupported
entries require a criterion ID and reason, without a fabricated path or region,
and survive planning while blocking acceptance/publication. Historical contracts
retain their original `UNSUPPORTED_SEMANTIC` document declarations and validation.
Neither representation proves acceptance or grants mutation authority. Do not
drop criteria to make analysis pass.

## Observed Failure And Correction

The failed analysis for WorkflowExecution
`workflowexecution-7e3be6e5-6ec4-5926-b8e6-070c6b6411f4` assigned the README count
criterion both a required insertion and a DIFF_CHECK_PASSES evaluator, although
its criterion text did not request `git diff --check`. It also omitted ownership
for other criteria. Rejecting that output is correct; deleting the validator or
silently removing the insertion would hide the inconsistency.

The previous generation, `issue-analysis:1.10.0`, added document-only, explicit diff-check, and unsupported
outcome examples plus a per-criterion ownership audit. It is pinned through
`issue-analyzer:1.13.0`, `analyze-issue:1.15.0`, and `issue-to-pr:1.41.0`.
The current `analyze-issue:1.19.0` and `issue-to-pr:1.45.0` combine
the new documentation-scope ownership contract with hybrid candidate retrieval.
They also opt into one bounded ownership-proposal correction. A conflicting
proposal remains failed immutable evidence; the scheduler creates a new child
attempt with structured feedback and the original request. The correction must
retain criterion IDs, literal obligations and source-bound file restrictions.
See [proposal repair operations](proposal-repair.md#legacy-ownership-recovery).
Regression tests validate the worked examples and preserve rejection of
the observed mixed-ownership output before artifact publication.

The initial live synthetic probe still omitted unsupported ownership. After
adding the explicit unsupported-outcome example, a second bounded synthetic
probe returned four criteria, four document/unsupported declarations, no invented
evaluator requirements, and no schema or ownership errors. This verifies the
observed generation case, not an end-to-end workflow or a guarantee that every
future model response will conform. Historical non-opted-in failures remain
non-retryable. The new explicit repair opt-in creates a fully revalidated child
attempt; it never normalizes the failed response into successful evidence.

Existing failed executions remain immutable. Use a new execution with the updated
pinned Resource revision after deployment; restarting an old execution does not
change its historical Prompt or acceptance evidence.
