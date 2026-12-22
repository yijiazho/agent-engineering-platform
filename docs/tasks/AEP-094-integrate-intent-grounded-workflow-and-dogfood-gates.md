# AEP-094: Integrate Intent-Grounded Workflow And Dogfood Gates

**Status:** Not Started

## Context

Individually passing contracts do not prove the entire issue-to-PR flow preserves intent or safe edits. Prior failures crossed multiple apparently passing gates.

### Dogfood #164 Production Follow-Up

Issue [#164](https://github.com/yijiazho/agent-engineering-platform/issues/164)
requested one README paragraph and restricted changes to `README.md`. At
revision `3cb6ee78d65612a7156b7c6a020d166cf9a28b60`, execution
`workflowexecution-315e6cd0-a9f7-5c46-9358-60ac21a662f1` failed
`analyze-issue:1.18.0` with:

```text
CONFLICTING_OWNERSHIP: criterion has multiple owners
```

The Model invocation succeeded and the JSON Schema Evaluation passed. The
legacy `documentation-scope/v1` semantic validator then rejected criterion
`ac2`: the model correctly assigned its file restriction to
`PATCH_EVALUATION/CHANGED_PATHS_WITHIN_SCOPE`, but also put `ac2` in
`planningPredicates`. That extra predicate tried to find the issue's file-scope
instruction in README content and proposed a whole-file scope. The validator
correctly rejected the proposal; a source instruction does not become
repository text or an edit grant.

The earlier [issue #162](https://github.com/yijiazho/agent-engineering-platform/issues/162)
requested the same README addition and file restriction. Execution
`workflowexecution-ce455ba6-d09a-5989-8f9c-f9064ec8a42f` passed analysis and
planning, then failed a Git deadline during Patch Evaluation. PR #163 corrected
that deadline/failure-classification path; it did not activate proposal repair
for AnalyzeIssue. Preserve both original executions as evidence of distinct
failures; the request, revision and model inputs are not assumed identical.

AEP-095 separates requirements, constraints and supplementary checks. AEP-096
resolves configured verifier capabilities, and AEP-097 supplies bounded proposal
repair. Those components originally served an isolated opt-in v2 analysis/planning
route; the incident used the legacy six-Task route and made this correctable
ownership error terminal. AEP-097's interim adapter now opts new legacy Resource
versions into bounded ownership repair without changing their artifact contract.
This does not implement the full v2 integration owned by this task, with AEP-090 providing actual candidate verification
and AEP-091 composing follow-ups. Switching only the analysis contract cannot
make legacy downstream consumers understand the new artifacts.

The remediation must preserve flexible AI interpretation while keeping evidence
and authority typed and controller-owned. Do not weaken the legacy validator,
silently drop one conflicting declaration, add wording-specific exceptions, or
force every objective into a document predicate. A future explicit association
between one obligation and several relevant checks is distinct from malformed
legacy duplicate ownership.

The interim recovery uses `analyze-issue:1.19.0` and `issue-to-pr:1.45.0` with one
repair and shared budgets. Synthetic coverage proves a conflicting first proposal
can continue through legacy planning while the original failure remains immutable.
This does not satisfy this task's full-pipeline v2 promotion or live evidence gates;
its status remains Not Started for that integration.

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
* Include issue #164's conflicting-ownership shape in the versioned production
  migration regressions. Supply bounded structured feedback identifying the
  conflicting references and source-backed obligation, then demonstrate a new
  validated child attempt retaining both the content outcome and file
  constraint. Exercise the route actually selected by production Resources;
  opt-in fixture success alone does not satisfy this gate. Keep repair lineage,
  invocation/token/cost/time limits and hard-denial behavior intact.
* Compare a valid first response, a correctable conflict, repeated invalid
  corrections, uncertainty and hard denial for the same requested outcomes.
  Repaired proposals must pass all source, coverage and capability checks before
  editing. Exhaustion remains explicit, and no repair silently removes a
  restriction, fabricates a source, grants broader scope or claims proof.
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

Derive credential-free synthetic fixtures from issue #164's two ownership
entries; do not copy provider payloads or credentials. Assert that JSON Schema
can pass while semantic ownership fails, that bounded correction preserves the
file restriction, and that fabricated document predicates are never accepted
as changed-path proof. Preserve the historical failing proposal and execution;
follow-up live evidence must come from a separately authorized run.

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
