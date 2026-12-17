# Source-Bound Documentation Scope

AEP-072 adds `ownershipVersion: documentation-scope/v1` to the versioned legacy
issue-analysis route. It does not promote the isolated intent-grounded route or
connect its artifacts to legacy consumers. AEP-095 still owns general separation
of intent, constraints and supplementary checks; AEP-096/AEP-097 own capability
routing and proposal repair.

## Supported Restrictions

An explicit source line such as `Only modify README.md.` or
`Only README.md may change.` can bind a criterion to
`PATCH_EVALUATION/CHANGED_PATHS_WITHIN_SCOPE`. Backtick-delimited paths and finite
lists separated by commas or `and` are supported, up to 16 exact paths. The
requirement's `path` may identify any member; the controller chooses the lexically
first member as the deterministic evidence anchor. Paths are portable,
case-sensitive repository identifiers; traversal, absolute/drive paths, globs,
control characters, spaces and trailing directory separators are rejected.

The requirement cites `source.field` (`title` or `body`), one-based `source.line`,
and the complete unchanged `source.quote`. The controller checks this line
against the immutable Event and binds the resolved set to the request digest,
Event ID and repository revision. Quoted, indented, fenced or otherwise ambiguous
instructions cannot establish scope. This initial bounded recognizer is not a
general natural-language interpreter; requests outside its supported forms
remain unsupported. Source attribution does not prove general semantic fidelity.

`Documentation only` does not resolve to every Markdown file. `No runtime behavior
changes` cannot be established by a changed-path check. Preserve such criteria in
`unsupportedCriteria` with an explicit reason instead of fabricating a path,
region or verifier. The accepted analysis freezes criterion identities for
downstream references; general controller-assigned extraction identities remain
part of AEP-095.

## Ownership And Evidence

Every criterion has one insertion-map entry and belongs to exactly one of:

* Document predicates, with explicit bounded regions and existing trusted edit
  evidence. Several predicates may express one document criterion.
* One typed evaluator requirement, without document predicates or insertions.
* One `unsupportedCriteria` entry, without fake document scope or insertions.

Missing, duplicate, unknown and conflicting bindings reject the proposal.
`DIFF_CHECK_PASSES` additionally requires a source line explicitly requesting
`git diff --check`; a model's own criterion text is insufficient. Routine platform
checks do not become new user acceptance criteria.

Context Builder repeats source validation and materializes the resolved
restriction as `EVALUATOR_ONLY` planning evidence. The immutable selection ID
includes its source binding. Planner retains this evidence separately from
`authorizedPaths`; the restriction does not grant a whole-file edit or select a
region. Existing preimages, localized spans and capability/Policy checks remain
authoritative for mutations.

An unsupported criterion must survive planning as `UNSUPPORTED` and appear in
`unsupportedAcceptanceCriteria`. An entirely unsupported request can produce a
plan with no intended or authorized files; it does not acquire a guessed target.
GeneratePatch cannot dispatch edits for that empty authorization set. For mixed
plans, unsupported criteria remain Patch Evaluation acceptance failures, so
ordinary validation/publication gates cannot publish an accepted result.

## Actual-Diff Verification

Patch Evaluation checks `actual changed paths` as a subset of the source-bound
exact set, independently of the plan's intended/authorized paths. It uses the
Git Tool's actual changed-file evidence, including both sides of renames.
Normal patch parsing, applicability, preservation, deletion and revision checks
still apply. The patch artifact digest and expected base revision bind the
evaluation; the existing publication handler verifies the accepted patch/commit.

A path restriction alone does not require that a file change. Content outcomes
and grounded no-change decisions remain separate obligations. A path-compliant
patch can still fail content, validation or publication checks.

Evaluation evidence retains the selection ID, criterion, request binding,
resolved allowed paths, actual changed paths, violations and result. Inspect it
with `aep evaluations show <id> --json`; default inspection redacts the source
quote while preserving path membership and outcome. Raw proposal semantic
failures remain AgentInvocation evidence, distinct from the later declared JSON
Schema Evaluation.

## Compatibility And Validation

Historical outputs without the ownership discriminator retain their existing
validators. No historical WorkflowExecution, replay, ContextPackage or artifact
is rewritten. New versions of the Task, Agent, Prompt and Evaluation Resources
select the new contract, and the Workflow pins those versions. The standalone
[analysis schema](../../schemas/runtime/documentation-scope/v1/issue-analysis.schema.json)
matches the provider-facing schemas.

[Synthetic fixtures](../../fixtures/documentation-scope/supported-analysis.json)
and [regressions](../../tests/test_documentation_scope.py) cover the issue #120
failure shapes, valid/unsupported ownership, source variation, planning,
actual-diff verification, inspection and immutable input preservation.
The full six-Task live publication gate remains AEP-043. AEP-072's controlled
live follow-up remains pending until a deployment selects these new Resources;
local tests do not substitute for that evidence.
