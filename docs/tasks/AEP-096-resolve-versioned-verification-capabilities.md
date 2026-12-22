# AEP-096: Resolve Versioned Verification Capabilities

**Status:** Completed

## Context

A fixed evaluator-name pair is not an adequate interface for arbitrary user
intent. Supported verification should limit what AEP can prove, while allowing
an Agent to express objectives for which proof is unavailable or ambiguous.

The [issue #164 follow-up](AEP-094-integrate-intent-grounded-workflow-and-dogfood-gates.md#dogfood-164-production-follow-up)
also distinguishes an obligation's identity from its evidence strategies. The
model duplicated a file restriction across legacy ownership arrays; that is
invalid legacy output, not a reason to require one exclusive verifier for every
future requirement. The controller resolves typed assertion/capability bindings,
while the Agent may propose several relevant checks without gaining authority.
Candidate execution and composition of those checks remain AEP-090 work; this
Completed registry task does not claim that integration or production promotion.

## Deliverable

A provider-neutral, versioned verifier capability registry and trusted resolver
for requirement/assertion bindings. AEP-090 implements candidate verifiers and
aggregation against this boundary; this task defines and resolves capabilities.

## Dependencies

* [AEP-095](AEP-095-separate-intent-constraints-and-supplementary-checks.md)
* [AEP-025](AEP-025-implement-schema-evaluation.md)
* [AEP-026](AEP-026-implement-patch-evaluation.md)

## Acceptance Criteria

* Describe each implementation by immutable identity/version, supported assertion
  families, input/evidence schemas, configuration digest and limitations. Resolve
  the permitted set from versioned Task/Evaluation/Policy configuration using
  existing Resource kinds; do not introduce model providers as Tools.
* Accept Agent-proposed outcomes and evidence strategies separately from trusted
  capability resolution. Unknown verifier names produce bounded feedback; an
  unsupported objective remains representable and UNKNOWN with a reason.
* Support bindings for exact text presence/absence, grounded structural facts,
  changed-path/operation constraints and configured build/test evidence without
  enumerating permitted natural-language phrases. Actual implementations and
  candidate evaluation remain AEP-090 work.
* Map explicit file constraints to changed-path evidence, not document insertion
  predicates. A path-set check cannot prove unrelated content requirements.
  Supplementary checks cannot create, remove or substitute user requirements.
* Semantic assessments carry reviewer Model/Prompt versions, candidate identity,
  supporting evidence and stated uncertainty. An Agent's confidence, agreement
  between models or ungrounded reviewer prose cannot itself establish a
  deterministic PASS or confer publication authority.
* Pin requirement, assertion, verifier, configuration, candidate and environment
  identities in bindings. Reject stale or forged evidence and incompatible
  capabilities; missing supported evidence is distinct from contradicting proof.
* Distinguish schema/reference errors, unavailable verification, failed execution
  of a verifier and verified requirement failure. Persist inspectable reasons;
  do not collapse every mismatch into a terminal semantic-evaluation error.
* Capability changes require explicit versioned configuration. Preserve exact
  replay and legacy schema interpretation; unsupported provider JSON Schema
  features cannot disable server-side validation.

## Required Tests

Use fixture verifier implementations to test resolution and rejection without
claiming production verification. Cover a known requirement with an unknown
verifier, an unknown requirement reference, an unsupported semantic objective,
changed-path versus whitespace checks, supplementary checks, stale evidence,
model opinions without proof, and distinct versions of a capability. Assert
deterministic bindings, explicit UNKNOWN and immutable replay configuration.

## Scope And Compatibility

Implemented the trusted Evaluation descriptor registry, typed assertion bindings,
pre-execution Policy restrictions, pinned candidate/environment/configuration
identities, and distinct UNKNOWN/evidence/error outcomes. Opt-in v2 planning
persists pre-candidate resolution and exposes permitted capabilities through
Context Builder. Fixture implementations test the boundary without claiming live
candidate verification. See [operations](../operations/proposal-repair.md).

Validation: the CPython 3.12 repository suite passed with 2,321 tests and four
skips. Focused capability and repair regressions cover version/configuration
bindings, explicit UNKNOWN, Policy denial, safe inspection and replay. Candidate
verifier execution and publication remain AEP-090/AEP-093 work.

This task does not implement all verifiers, run arbitrary Agent-supplied code,
make semantic assessment infallible, or authorize effects. AEP-090 owns actual
candidate verification and AEP-093 owns acceptance/publication policy. Update
contracts, deterministic fixtures, capability documentation and inspection.

## Design References

* [AEP-090](AEP-090-verify-candidate-outcomes-and-uncertainty.md)
* [ADR-009](../adr/ADR-009-intent-grounded-execution.md)
* [Execution plan](../execution-plan.md)
