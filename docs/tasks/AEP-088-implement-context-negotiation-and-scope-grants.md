# AEP-088: Implement Context Negotiation And Scope Grants

**Status:** Completed

## Context

Implementation Agents need more context than one static plan can anticipate, but context discovery must not become uncontrolled repository access or implicit write permission.

## Deliverable

Controller validation/materialization of typed context/scope requests and immutable scope grants using Resource-declared limits.

## Resolved Design Decisions

The existing `intent-grounded/v1` `SCOPE_GRANT` and `FOLLOWUP_PROPOSAL` schemas
and the `intent-planning/v2` `PATH_SET` / `OPERATIONS` / `SEMANTIC` constraints
are the contract foundation. This task adds the trusted controller services that
resolve them; it does not reinterpret historical artifacts.

### Authority And Decision Model

* Only the controller resolves `INTENT_CONTRACT` constraints into authority.
  `PATH_SET` and `OPERATIONS` become deterministic grant ceilings; `SEMANTIC`
  constraints and any recorded `ambiguities` route to `REVIEW` and never widen a
  grant. User restrictions are hard ceilings: resolved Policy may narrow them but
  cannot widen them. With no explicit path restriction the allowed set is the
  plan's grounded targets intersected with resolved Policy; there is no implicit
  whole-repository write grant.
* A **grant unit** is one grounded target at one repository revision with its
  complete preimage digest, optional span, and permitted operation classes. A
  `FILE`, `DEFINITION` or `DOCUMENT_SECTION` unit permits only in-unit
  `INSERT`/`REPLACE`/`DELETE`; `ABSENT_FILE` permits `CREATE` only; whole-file
  `REWRITE_FILE`/`DELETE_FILE` require an explicit `FILE` unit. Operations outside
  the requested target set are never added from context.
* Context elements are read-only evidence. Only explicit plan targets (v1
  assertion `targetIds` excluding `readOnlyTargetIds`; v2 grounded context
  targets referenced by the plan or an explicit scope request) become grant
  units. Newly retrieved neighbors and dependency files stay read-only.
* Four structured decisions are returned: `APPROVED` (immutable grant issued),
  `DENIED` (hard user restriction or Policy denial; no retry), `INCOMPLETE`
  (missing/unresolved edit unit, stale preimage or exhausted budget; context
  follow-up or stop) and `REVIEW` (ambiguity, semantic constraint, or required
  approval not yet satisfied). `DENIED` never downgrades to retry.

### Services And Persistence

* `aep.scope_grants.ContextNegotiationService` validates a published `CONTEXT`
  follow-up (`FOLLOWUP_PROPOSAL`), applies resolved user restrictions and Policy
  and the shared limits/budget, then materializes complete read-only context
  through the trusted Context Builder/grounding boundary at one revision and
  snapshot. Omissions produce `INCOMPLETE`/`REVIEW`; it never returns writable
  targets and never lets an Agent query a provider directly.
* `aep.scope_grants.ScopeGrantService` validates intent/plan/context references
  and limits, derives units from the grounded targets, intersects them with user
  restrictions and resolved Policy, resolves required approvals, and publishes
  an immutable `SCOPE_GRANT` GeneratedArtifact (`v1.0.0` for v1 evidence,
  `v2.0.0` for v2 evidence). It also exposes a deterministic
  `authorize_operation` check used by the Tool/edit boundary. AEP-090/AEP-072
  still verify the actual changed paths/spans independently.
* Scope expansion or any change to intent, plan, context, revision, preimages,
  units or Policy creates a new immutable grant whose `supersedes` references
  the previous grant; lineage is preserved and old grants remain readable.
  Approval digests bind the grant action and these bindings, so an approval for
  a superseded grant or changed inputs is never reused.
* Resource-declared limits (`limits` / Workflow/Task pinned configuration and the
  shared AEP-062 budget ledger) bound request attempts, context paths/bytes and
  grant units. Exhaustion is reported as `INCOMPLETE` or the existing
  `ATTEMPTS_EXHAUSTED` contract finding; no retry loop is created here.
* The services expose deterministic request/decision mappings for AEP-091. They
  do not schedule Tasks, call models, mutate the repository or approve
  themselves. All decisions and grants are derived from persisted evidence and
  the trusted checkout reader.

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

## Implementation

`aep.scope_grants` implements the controller boundary. `resolve_constraint_bounds`
resolves `intent-grounded/v1` constraints and `intent-planning/v2` `PATH_SET` /
`OPERATIONS` constraints into a hard ceiling; `SEMANTIC` constraints and recorded
ambiguities return review reasons and never widen a grant.
`ContextNegotiationService` validates a published `CONTEXT` follow-up, applies
user restrictions, `ScopePolicy` and the optional shared budget check, and
materializes complete read-only context through the injected grounding boundary.
`ScopeGrantService` validates intent/plan/context bindings, derives units from
explicit requests or the plan's grounded targets, enforces operation classes,
preimages, spans, read-only targets, Policy and required approvals, and publishes
an immutable `SCOPE_GRANT` (`1.0.0` for v1 evidence, `2.0.0` for v2 evidence).
`authorize_operation` is the deterministic Tool/edit-boundary check. Superseding
grants keep `supersedes` lineage and change the approval action digest.

Schema additions are limited to the v2 `SCOPE_GRANT`, `FOLLOWUP_PROPOSAL` and
supporting `grantUnit`/`limits`/`policyRef` definitions plus the expanded v2
`artifactRef` contract-type enum. `intent_interpretation` validates v2 grants and
follow-ups against the same restricted-policy/restriction rules; v1 payload
interpretation is unchanged. See [intent-grounded contracts](../architecture/intent-grounded-contracts.md).

Credential-free tests in `tests/test_scope_grants.py` cover v1 and v2 grants,
path/operation restrictions, ambiguous and semantic constraints, denied paths and
operations, Policy denial, required approvals and superseding grant invalidation,
missing edit context, absent-file `CREATE`, read-only dependency targets,
context materialization/omissions/budget/Policy, ambiguous selectors, mixed
preimages, and Agent attempts to widen scope or self-approve.
