# Issue Analysis Criterion Ownership

A successful provider response can still fail AEP semantic validation. JSON Schema
checks structure; AnalyzeIssue also checks how every acceptance criterion is
owned and verified before publishing an ISSUE_ANALYSIS artifact.

This guide describes the current production route. AEP-085 adds separate
[intent-grounded payload contracts](../architecture/intent-grounded-contracts.md)
that can express absence and many-to-many outcome coverage. AEP-086 implements
these in an [explicit opt-in planning route](intent-grounded-planning.md). The
production Resources still select the legacy route and its insertion checks below.

## Content And Evaluator Criteria

A document criterion such as "README reports 68 of the 84 tasks complete" belongs
to `planningPredicates`. Its `acceptanceCriterionInsertions` entry lists the
required text. It must not also appear in `evaluatorRequirements`.

Only a criterion explicitly requiring `git diff --check` may use the typed pair
`PATCH_EVALUATION` / `DIFF_CHECK_PASSES`. That criterion has an empty
`requiredInsertions` array and no document predicate. A content-only issue must
have `evaluatorRequirements: []`; the field is required, but need not contain an
entry. Diff correctness, one-line scope, syntax, build/test results, and absence
of dependencies are not synonyms for that whitespace check.

Every criterion ID needs exactly one insertion-map entry and explicit ownership.
An empty insertion array does not establish ownership. Requirements that lack a
typed verifier remain explicit `UNSUPPORTED_SEMANTIC` declarations with a bounded
requested path and region, and an explanatory risk. These declarations do not
prove acceptance or grant mutation authority; later evidence and publication
checks remain fail-closed. Do not drop those criteria to make analysis pass.

## Observed Failure And Correction

The failed analysis for WorkflowExecution
`workflowexecution-7e3be6e5-6ec4-5926-b8e6-070c6b6411f4` assigned the README count
criterion both a required insertion and a DIFF_CHECK_PASSES evaluator, although
its criterion text did not request `git diff --check`. It also omitted ownership
for other criteria. Rejecting that output is correct; deleting the validator or
silently removing the insertion would hide the inconsistency.

`issue-analysis:1.10.0` adds document-only, explicit diff-check, and unsupported
outcome examples plus a per-criterion ownership audit. It is pinned through
`issue-analyzer:1.13.0`. The current `analyze-issue:1.17.0` and
`issue-to-pr:1.43.0` retain that interpretation contract while opting candidate
retrieval into hybrid context.
Runtime semantics are unchanged. Regression tests validate the worked examples
against the production schema and semantic validators and preserve rejection of
the observed mixed-ownership output before artifact publication.

The initial live synthetic probe still omitted unsupported ownership. After
adding the explicit unsupported-outcome example, a second bounded synthetic
probe returned four criteria, four document/unsupported declarations, no invented
evaluator requirements, and no schema or ownership errors. This verifies the
observed generation case, not an end-to-end workflow or a guarantee that every
future model response will conform. Invalid output remains non-retryable and
must not be normalized into successful evidence.

Existing failed executions remain immutable. Use a new execution with the updated
pinned Resource revision after deployment; restarting an old execution does not
change its historical Prompt or acceptance evidence.
