# AEP-089: Support General Edits Within Verified Scope

**Status:** Not Started

## Context

The current insert-oriented representation prevents ordinary replacements/removals. Simply permitting full-file replacement would reintroduce destructive synthesis.

### Dogfood #171 Production Follow-Up

Issue [#171](https://github.com/yijiazho/agent-engineering-platform/issues/171)
was the first controlled self-hosting issue to request a behavior change to a
single Python source file, `src/aep/github_app_provider.py`. It stated a source-bound
file restriction and seven acceptance criteria: five behavioral criteria for
`git_credential_helper_readiness()`, the file restriction, and "the existing test
suite still passes". Its WorkflowExecution
(`workflowexecution-4e272343-d41d-5cc1-9aa7-2183f9014edd`, revision `2ca74ab5`,
`issue-to-pr:1.45.0`) failed in `analyze-issue:1.19.0` before any plan, patch,
validation or publication. Analysis made two model invocations for about USD 0.03.
This is a concrete case of the production route not supporting source-file edits.
It is distinct from the README cases, which fit the document contract.

Both analysis proposals passed the JSON Schema Evaluation and were rejected for
`UNOWNED_CRITERION`. Attempt 1 was classified `RECOVERABLE` (`PROPOSAL_REPAIR`);
the one AEP-097 bounded child attempt repeated the omission and ended with
non-retryable `STAGE_REPAIRS_EXHAUSTED`. Two independent limits of the current
contract produced the failure:

1. **No owner for a criterion without a safe verifier.** Each proposal declared
   seven criteria and gave ownership to six: criteria 1-5 as document predicates
   and criterion 6 (the file restriction) as a `CHANGED_PATHS_WITHIN_SCOPE`
   evaluator requirement. Criterion 7 ("existing test suite still passes") had no
   owner. The supported evaluator requirements are the changed-path scope check and
   an explicitly requested `git diff --check`; a test-suite outcome has no typed
   verifier, so the documented disposition is an `unsupportedCriteria` entry, which
   both proposals left empty. `validate_ownership` requires the union of the
   document, evaluator and unsupported partitions to equal the declared criteria.
   Repair feedback gave only the generic `UNOWNED_CRITERION` explanation at
   location `/`, with no criterion identifier, so the child attempt could not
   identify the omission. AEP-097 and AEP-090 own the feedback and verifier
   questions; this task owns the edit representation below.
2. **No way to express an edit to a source file.** The model represented the
   behavioral criteria as insert-only document predicates whose region was
   `{"kind": "MARKDOWN_SECTION", "name": "Module Functions"}` in a `.py` file. The
   supported region kinds in `planning_evidence._region_span` are `WHOLE_FILE`,
   `MARKDOWN_SECTION` and `MARKDOWN_FENCE`, so a Python file has no heading the
   region could match. Its insertions also carried placeholder text (for example
   `# function logic here`) instead of a localized replacement of the existing
   function. A change to a signature and the body of an existing function is a
   replacement, which the insert-oriented representation cannot express. Passing
   criterion ownership alone would not have produced an applicable patch.

The incident evidence is the pair of retained `EVALUATION_REPORT` artifacts with
the raw proposals, which differ in wording but share both gaps. The rejected
planning and patch stages never ran, so this record makes no claim about how they
would have behaved.

## Deliverable

Sandbox candidate application for insert/replace/delete and independently validated canonical diffs within immutable grants.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)
* [AEP-088](AEP-088-implement-context-negotiation-and-scope-grants.md)
* [AEP-051](AEP-051-bind-patch-generation-to-editable-target-context.md)
* [AEP-066](AEP-066-generate-localized-evidence-bound-patches.md)
* [AEP-067](AEP-067-derive-trusted-region-authorization-server-side.md)
* [AEP-068](AEP-068-support-multi-scope-planning-evidence.md)

## Acceptance Criteria

* Require complete editable preimages/units and matching revision/digests. Allow equivalent one/many-operation implementations without model-label or partition equality.
* Derive actual changed paths/spans server-side, enforce operation classes and preserve bytes outside grants before mutation/publication.
* Handle scope boundary transformation so inserted Markdown/AST structure cannot enlarge authority. Reject stale, ambiguous, overlapping, unsafe and out-of-scope operations.
* Whole-file rewrite/delete requires explicit grant and any Policy-required artifact approval; size thresholds cannot create permission.
* Retain rejected candidates and preservation evidence without publishable artifacts or unguarded Tool writes. Context completeness alone does not prove safety.
* Support a canonical internal representation independent of Agent edit format; any unified-diff adapter must pass the same checks. Keep legacy operation contracts intact.
* A behavior change to an existing Python definition in an exactly named source file reaches planning with a localized, preimage-bound replacement. Document-only region kinds must not be fabricated for a non-Markdown file. A single-file source-edit request whose criteria include an outcome without a typed verifier (such as the existing test suite passing) must be representable without a hand-authored placeholder owner. The unverifiable outcome remains UNKNOWN/review and still blocks acceptance and publication as AEP-090 and AEP-096 define.

## Required Tests

Replay safe fixtures derived from missing-context destruction and complete-context 121-line deletion; test targeted replacements/removals, operation regrouping, CRLF, rename/whole-file restrictions, region movement, stale preimages and out-of-region edits. Verify isolated clean-checkout applicability.

Add a credential-free regression derived from issue #171's two retained proposals. Using the issue's seven-criterion text and its source-bound file restriction, show that the production route (a) no longer pairs a Python path with a Markdown region, (b) represents the function-signature and body change as a bounded replacement within the named definition, and (c) keeps the test-suite criterion UNKNOWN rather than dropping it. Include the negative case that omits an owner for that criterion and assert it is still rejected. Do not use a live provider call.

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
