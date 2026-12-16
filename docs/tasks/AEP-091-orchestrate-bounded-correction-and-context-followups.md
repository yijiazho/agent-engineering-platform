# AEP-091: Orchestrate Bounded Correction And Context Follow-Ups

**Status:** Not Started

## Context

One malformed proposal currently becomes terminal, while unrestricted Agent retry/retrieval loops would break budgets, reproducibility and orchestration.

## Deliverable

Resource-declared controller-owned follow-up Task templates for candidate correction, context expansion, scope requests and clarification routing.

## Dependencies

* [AEP-097](AEP-097-add-bounded-analysis-and-planning-proposal-repair.md)

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-088](AEP-088-implement-context-negotiation-and-scope-grants.md)
* [AEP-089](AEP-089-support-general-edits-within-verified-scope.md)
* [AEP-090](AEP-090-verify-candidate-outcomes-and-uncertainty.md)
* [AEP-010](AEP-010-implement-workflow-scheduler.md)
* [AEP-011](AEP-011-implement-taskexecution-lifecycle.md)
* [AEP-057](AEP-057-implement-deterministic-execution-replay.md)
* [AEP-058](AEP-058-implement-workflow-execution-resume.md)
* [AEP-062](AEP-062-add-first-class-execution-budgets.md)
* [AEP-083](AEP-083-wire-model-selection-into-execution-budgets.md)
* [AEP-071](AEP-071-harden-durable-runtime-checkpoint-and-audit-events.md)

## Acceptance Criteria

* Compose AEP-097's analysis/planning repair controller with candidate, context,
  scope and clarification follow-ups. Use one persisted attempt lineage and
  aggregate ledger; nested correction stages cannot reset limits or create
  independent uncontrolled retry loops. A valid assessment with UNKNOWN routing
  is distinct from malformed output or a failed candidate.

* Validate typed proposals and structured feedback; instantiate finite acyclic attempts with deterministic identities and explicit dependency lineage. Reject arbitrary Agent-supplied DAGs.
* Configure per-kind/aggregate attempt, time, token, cost and invocation limits. All attempts use existing selection/admission and the execution ledger, without budget resets.
* Separate correctable candidate mismatch, incomplete context, provider failure, Policy denial and immutable configuration error; no indiscriminate retry or hidden cross-model fallback.
* Persist candidate/frontier/feedback/grant identities and atomic claims. Resume/restart/concurrent reconciliation cannot redispatch a completed provider call or repeat publication.
* Replay uses explicit lineage and its separate ledger; it cannot mutate original attempts or reinterpret legacy schemas.
* Exhaustion and unresolved intent produce explicit terminal/review dispositions retaining evidence; Agents remain stateless and cannot retrieve knowledge directly.

## Required Tests

Test invalid output then correction, context expansion, denied scope expansion, each budget ceiling, exhaustion, crash windows, concurrent claims, resume/replay and approval invalidation. Prove finite DAGs and exact accounting for every external attempt.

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
