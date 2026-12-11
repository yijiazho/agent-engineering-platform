# AEP-090: Verify Candidate Outcomes And Uncertainty

**Status:** Not Started

## Context

Schema validation and passing builds do not prove intent satisfaction; literal insertion accounting rejects legitimate absence/removal conditions.

## Deliverable

Per-requirement outcome evaluation against actual candidate postimages/diffs with explicit PASS, FAIL and UNKNOWN.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)
* [AEP-089](AEP-089-support-general-edits-within-verified-scope.md)
* [AEP-025](AEP-025-implement-schema-evaluation.md)
* [AEP-026](AEP-026-implement-patch-evaluation.md)
* [AEP-027](AEP-027-implement-build-and-test-evaluation.md)
* [AEP-033](AEP-033-implement-evaluateacceptance-task-handler.md)
* [AEP-072](AEP-072-bind-documentation-scope-constraints.md)

## Acceptance Criteria

* Implement typed supported text presence/absence, grounded structural conditions, preservation and configured build/test evidence; bindings include candidate tree/patch and environment.
* Allow one replacement to satisfy several criteria and different edit partitions to satisfy the same outcomes. Do not require insertion evidence for absence.
  For AEP-086 v2 inputs, preserve the assessment's outcome/target associations;
  independent target/outcome unions are insufficient. Suggested checks remain
  advisory and optional-requirement aggregation needs explicit policy.
* Distinguish source/issue quotation formatting from required content, and exact literals from semantic objectives; ambiguous interpretation stays UNKNOWN.
* Missing verifier, incomplete context or ambiguous evidence yields UNKNOWN with reason, never fabricated PASS. Mandatory requirements cannot disappear from aggregation.
* Keep format/schema, semantic acceptance and policy decisions distinct and explainable. Semantic reviewer opinions remain cited assessments, not deterministic authority.
* Changing a candidate invalidates its earlier verification unless content/environment identity establishes equivalence; legacy results keep their original semantics.

## Required Tests

Test alternate valid implementations, absence with no insertions, quoted markers, unsupported behavioral criteria, partial scans, false-positive passing builds, stale candidate test results and unrelated deletion. Assert correct requirement aggregation and no automatic publication on mandatory UNKNOWN.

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
