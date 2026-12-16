# AEP-094: Integrate Intent-Grounded Workflow And Dogfood Gates

**Status:** Not Started

## Context

Individually passing contracts do not prove the entire issue-to-PR flow preserves intent or safe edits. Prior failures crossed multiple apparently passing gates.

## Deliverable

A new pinned production Resource generation, deterministic end-to-end harness cases, migration/runbooks and controlled live promotion evidence.

## Dependencies

* [AEP-095](AEP-095-separate-intent-constraints-and-supplementary-checks.md)
* [AEP-096](AEP-096-resolve-versioned-verification-capabilities.md)
* [AEP-097](AEP-097-add-bounded-analysis-and-planning-proposal-repair.md)

* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)
* [AEP-087](AEP-087-add-bounded-repository-relationship-context.md)
* [AEP-088](AEP-088-implement-context-negotiation-and-scope-grants.md)
* [AEP-089](AEP-089-support-general-edits-within-verified-scope.md)
* [AEP-090](AEP-090-verify-candidate-outcomes-and-uncertainty.md)
* [AEP-091](AEP-091-orchestrate-bounded-correction-and-context-followups.md)
* [AEP-092](AEP-092-audit-intent-and-context-drift-across-agents.md)
* [AEP-093](AEP-093-expose-outcome-evidence-and-govern-review-publication.md)
* [AEP-037](AEP-037-build-end-to-end-mvp-harness.md)
* [AEP-047](AEP-047-build-hermetic-validation-image.md)

## Acceptance Criteria

* Reproduce issue #153's unknown `diffcheck` and unowned file-scope condition in
  offline fixtures, then prove bounded repair, actual changed-path enforcement,
  and continuation through the new pipeline. Keep the original failed execution
  immutable; a new controlled live issue requires operator authorization.
* Include exact content, equivalent semantic interpretations, alternate edit
  strategies, unsupported intentions, ambiguity, fabricated criteria, repair
  exhaustion and hard-denial controls. Report false rejection and missed-violation
  rates separately with explicit denominators, outcome labels, review frequency,
  per-kind repair counts and total cost. Do not label unresolved cases successes.
  Pin a labeled fixture baseline and operator-approved promotion thresholds before
  comparing the new route; schema conformance alone cannot pass the promotion gate.

* Wire new contracts and bounded follow-up templates through analysis, planning, context, implementation, validation, acceptance and publication. Keep legacy execution readers/replay explicit.
* Cover the README replacement/removal case without artificial insertions or blockquote contamination and compare multiple valid implementations.
* Exercise missing edit context, complete-context unrelated deletion, bounded expansion/correction, drift, unsupported verification, hard safety denial and review-only policy routing end-to-end.
* Verify all evidence binds the actual final candidate and current ledger. Every accepted publication requires mandatory proof; UNKNOWN remains blocked unless a separately governed review-only action is authorized.
* Measure outcome success, false rejection, preservation, relevant-context recall/omissions, retry counts and cost independently. Exact/lexical mode must work without AEP-069/AEP-070.
* Promote code/image/Resource/schema identities together through existing deployment gates; document restart/resume/rollback compatibility. Preserve all historical failed executions.

## Required Tests

Run the full CPython 3.12 suite and required Docker-capable source/published-image gates. Document one explicitly operator-authorized narrow live issue and at most one open unmerged PR; do not fabricate live completion or create extra issues when a delivery stalls.

## Scope And Compatibility

Implement only this boundary of ADR-009. Keep current production behavior until
an explicitly versioned route enables the new contracts. Preserve historical
runtime objects and legacy schema interpretation. No Artifact becomes a
Resource; Agents do not retrieve knowledge or control scheduling. Update affected
schemas, fixtures, curated sources, architecture, runbooks and task status with
implementation. Do not claim an unimplemented graph, verifier or live pilot.

This integration contributes evidence to the ongoing AEP-043 pilot; completion
of that earlier live pilot is not a prerequisite for implementing its remediation.

## Design References

* [Intent-grounded execution](../architecture/intent-grounded-execution.md)
* [ADR-009](../adr/ADR-009-intent-grounded-execution.md)
* [Execution plan](../execution-plan.md)
