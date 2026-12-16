# AEP-088: Implement Context Negotiation And Scope Grants

**Status:** Not Started

## Context

Implementation Agents need more context than one static plan can anticipate, but context discovery must not become uncontrolled repository access or implicit write permission.

## Deliverable

Controller validation/materialization of typed context/scope requests and immutable scope grants using Resource-declared limits.

## Dependencies

* [AEP-095](AEP-095-separate-intent-constraints-and-supplementary-checks.md)

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)
* [AEP-087](AEP-087-add-bounded-repository-relationship-context.md)
* [AEP-017](AEP-017-implement-context-builder.md)
* [AEP-020](AEP-020-implement-pre-execution-capability-policy.md)
* [AEP-039](AEP-039-provision-revision-bound-execution-checkouts.md)
* [AEP-062](AEP-062-add-first-class-execution-budgets.md)

## Acceptance Criteria

* Resolve source-backed path/operation restrictions separately from semantic
  outcomes. "Only README.md may change" constrains a grant and the eventual
  changed-path set; it is not a required text insertion. Ambiguous extraction
  cannot silently widen scope and routes to clarification/review.

* Separate relevant read-only context, editable targets and requirement verification; newly retrieved neighbors never become writable by default.
* Resolve requested file/definition/document units under trusted revision/preimage checks and Policy. Preserve complete editable units, read-only dependencies and explicit omissions.
* Validate grants against user restrictions and resolved Policy; bind plan/intent digests, paths/spans/absence, operation classes and required approval.
* Return structured approved/denied/incomplete/review decisions; resolve ambiguity explicitly and route missing required edit context without guessed grants.
* Expose deterministic request/materialization interfaces for AEP-091; do not let an Agent create Tasks, query providers directly or widen its own grant.
* Scope expansions create immutable superseding grants and preserve lineage; invalidated approvals cannot be reused.

## Required Tests

Test exact/graph-derived context, insufficient budgets, forbidden paths, self-approved grants, mixed snapshots, absent files, ambiguous selectors and dependency files remaining read-only. Verify no source/provider access bypasses Context Builder.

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
