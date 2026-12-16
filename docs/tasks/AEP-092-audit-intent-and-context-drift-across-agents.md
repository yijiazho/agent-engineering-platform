# AEP-092: Audit Intent And Context Drift Across Agents

**Status:** Not Started

## Context

Stable artifact provenance catches mixed revisions but cannot alone detect an invented criterion, omitted obligation or unexplained in-scope deletion.

## Deliverable

An immutable requirement-to-evidence coverage audit across interpretation, plan, grants, candidate changes and verifications.

## Dependencies

* [AEP-095](AEP-095-separate-intent-constraints-and-supplementary-checks.md)
* [AEP-096](AEP-096-resolve-versioned-verification-capabilities.md)

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)
* [AEP-087](AEP-087-add-bounded-repository-relationship-context.md)
* [AEP-089](AEP-089-support-general-edits-within-verified-scope.md)
* [AEP-090](AEP-090-verify-candidate-outcomes-and-uncertainty.md)
* [AEP-091](AEP-091-orchestrate-bounded-correction-and-context-followups.md)

## Acceptance Criteria

* Audit source-backed obligations, hard constraints and supplementary checks as
  distinct categories. Equivalent paraphrases or regrouped implementation steps
  are not drift by themselves. A suspected semantic mismatch is an evidence-backed
  assessment with uncertainty, not proof derived from label inequality. Corrections
  cannot omit a requirement or promote a supplementary check into user intent.

* Bind original criterion IDs through all stages and report omissions, invented obligations, unauthorized scope changes, unsupported success claims and unexplained changes.
* Enforce exact identity/digest/ownership checks while accepting paraphrases, reordered reasoning and equivalent implementation decompositions.
* Audit actual diffs for unexpected loss of functions, interfaces, documentation and behavior within granted units; scope permission is not correctness proof.
* Optional model-assisted review receives only ContextPackages and cites evidence; assessments cannot grant writes or independently upgrade UNKNOWN to verified PASS.
* Preserve disagreement and uncertainty with stable reason codes and candidate-bound references; do not silently rewrite intent or invalidate historical evidence.
* Keep expensive review bounded and account for provider invocations/cost using existing Model resources and admission.

## Required Tests

Test paraphrases and harmless operation regrouping, invented diff-check requirements, omitted criteria, misleading evidence, in-scope destructive changes, missing context and mixed revisions. Demonstrate no blanket natural-language equality and no reviewer bypass of hard checks.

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
