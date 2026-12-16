# AEP-093: Expose Outcome Evidence And Govern Review Publication

**Status:** Not Started

## Context

Operators need to distinguish unsafe edits, incorrect outcomes and unverifiable requirements without disguising uncertainty as accepted implementation.

## Deliverable

Inspection/explanation, aggregate acceptance and publication policy for the new outcome and correction contracts.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-090](AEP-090-verify-candidate-outcomes-and-uncertainty.md)
* [AEP-091](AEP-091-orchestrate-bounded-correction-and-context-followups.md)
* [AEP-092](AEP-092-audit-intent-and-context-drift-across-agents.md)
* [AEP-028](AEP-028-implement-publication-policy.md)
* [AEP-056](AEP-056-build-execution-inspection-and-explaination-cli.md)
* [AEP-059](AEP-059-implement-artifact-bound-human-approval-gates.md)
* [AEP-084](AEP-084-expose-model-selection-decisions-in-inspection.md)

## Acceptance Criteria

* Explain whether an execution stopped for malformed proposals, contradicted
  requirements, unavailable verification, ambiguity, exhausted repair or hard
  authorization denial. Show AEP-095 diagnostic codes and AEP-097 attempts without
  conflating a completed analysis/review disposition with accepted implementation.
  An optional review-only PR retains unresolved outcomes and scope restrictions.

* Render requirement coverage, grants, context omissions, attempts, feedback, PASS/FAIL/UNKNOWN and REVIEW_REQUIRED with current model/budget evidence.
* Hard safety violations, mandatory FAIL/UNKNOWN, unresolved drift and required pending review block automatic accepted publication.
* Define review-only publication as a distinct opt-in action with explicit artifact-bound approval where required; unresolved results remain visible and never become PASS.
* Approvals bind exact intent, grant/candidate/action digests and reviewer authority; candidate or intent changes invalidate them. Hard denials are not implicitly overrideable.
* Preserve deterministic redacted human/JSON output and historical inspection compatibility. Do not expose source bodies, prompts, credentials or raw provider payloads by default.
* Review-only output cannot imply merge/deployment permission; default behavior remains fail-closed and uses existing capability/publication boundaries.

## Required Tests

Test uncertainty aggregation, accepted/review-only action separation, stale approvals, unauthorized reviewers, candidate swaps, duplicate publication, hard-denial precedence, deterministic inspection and redaction.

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
