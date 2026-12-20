# AEP-097: Add Bounded Analysis And Planning Proposal Repair

**Status:** Completed

## Context

A malformed first analysis currently terminates the workflow. Valid JSON does
not guarantee valid references or correct intent interpretation. Correctable
proposal errors need controller-owned feedback and bounded new attempts.

## Deliverable

An opt-in controller for analysis/planning proposal validation, feedback and
repair. Implement this before candidate-edit correction so a simple analysis
mistake need not wait for the whole AEP-091 follow-up subsystem.

## Dependencies

* [AEP-095](AEP-095-separate-intent-constraints-and-supplementary-checks.md)
* [AEP-096](AEP-096-resolve-versioned-verification-capabilities.md)
* [AEP-010](AEP-010-implement-workflow-scheduler.md)
* [AEP-011](AEP-011-implement-taskexecution-lifecycle.md)
* [AEP-057](AEP-057-implement-deterministic-execution-replay.md)
* [AEP-058](AEP-058-implement-workflow-execution-resume.md)
* [AEP-062](AEP-062-add-first-class-execution-budgets.md)
* [AEP-071](AEP-071-harden-durable-runtime-checkpoint-and-audit-events.md)
* [AEP-083](AEP-083-wire-model-selection-into-execution-budgets.md)

## Acceptance Criteria

* Versioned Workflow/Task configuration declares finite repair templates and
  per-stage/aggregate invocation, token, cost and elapsed-time ceilings. Provider
  transport retries and semantic repairs are separately counted; neither resets
  the requesting execution ledger or permits hidden model fallback.
* A correctable schema/reference/coverage error preserves the original response,
  structured finding and pinned inputs, then schedules a deterministic child
  attempt. Do not mutate terminal attempts or rewrite invalid output into a
  successful artifact. Invalid proposals never reach edit or publication Tasks.
* Give the repair Agent bounded relevant feedback, the original source-backed
  requirements, prior proposal and permitted references/capabilities. Ask for a
  corrected proposal, not for arbitrary Tasks, retrieval access or new authority.
* Revalidate the entire repaired proposal, source/constraint coverage and evidence
  bindings. Repair cannot erase a requirement, fabricate an origin quote, weaken
  a hard restriction, turn UNKNOWN into PASS, or claim unsupported verification.
* Route ambiguous intent or unavailable capability to explicit clarification/
  review dispositions. Such dispositions can complete analysis without claiming
  requirement satisfaction. Do not repeatedly retry uncertainty as malformed JSON.
* Policy denial, forged provenance, unauthorized scope, invalid immutable wiring
  and exhausted budgets cannot be bypassed through repair. Persist specific
  terminal or review reasons when correction is disabled or exhausted.
* Persist attempt lineage, atomic claims and the validated frontier. Crash,
  resume and concurrent reconciliation cannot duplicate provider calls, debit
  consumption twice or consume an unvalidated proposal. Replay retains explicit
  source lineage and its separate ledger; new intent requires an amendment.
* Expose the repaired/unrepaired proposal, feedback codes, coverage changes,
  budgets and routing through redacted inspection. Existing Task lifecycle states
  remain unchanged; distinguish completion of analysis from accepted publication.

## Required Tests

Replay the synthetic issue #153 response followed by a valid correction and
assert continuation to validated planning. Test unsuccessful correction, dropped
criteria, invented checks, unsupported outcomes, ambiguity, each limit, denied
scope/Policy, transport failure, crash around dispatch and attempt commitment,
concurrent claims, resume and exact replay. Prove finite attempts and exactly-once
accounting/publication boundaries without live provider calls.

## Scope And Compatibility

Implemented explicit same-Task repair templates with stage/Workflow ceilings,
bounded feedback, immutable assessment/attempt lineage, and the existing shared
execution budgets and scheduler dispatch claims. V2 handlers revalidate corrected
proposals and retain source-role obligations, exact literals and restrictions.
Replay keys repair contexts by attempt; resume retains counts and budgets.
Uncertainty stays UNKNOWN/review and denials remain blocking. See
[operations](../operations/proposal-repair.md) and the
[fixture](../../fixtures/proposal-repair/README.md).

Validation: the CPython 3.12 repository suite passed with 2,321 tests and four
skips. Additional focused recovery regressions cover pre-dispatch failures,
cancelled undispatched children, immutable parent feedback and shared limits.
The production six-Task Resource route is unchanged; promotion remains AEP-094
work.

This task repairs analysis/planning proposals only. AEP-091 composes the same
controller/ledger interfaces with candidate correction and context/scope follow-ups;
it must not introduce a competing retry loop. AEP-093 governs review publication
and AEP-094 promotes a complete production route. Preserve legacy behavior unless
a new immutable Resource generation explicitly opts in. Update schemas, fixtures,
architecture, inspection/runbooks and configuration examples.

## Design References

* [AEP-091](AEP-091-orchestrate-bounded-correction-and-context-followups.md)
* [ADR-009](../adr/ADR-009-intent-grounded-execution.md)
* [Execution plan](../execution-plan.md)
