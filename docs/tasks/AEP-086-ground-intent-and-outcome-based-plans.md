# AEP-086: Ground Intent And Outcome-Based Plans

**Status:** Not Started

## Context

The live Planner classified a text-absence criterion as REQUIRED_INSERTION with an empty list. Analysis also confused quoted issue syntax and explicit content requirements.

## Deliverable

AnalyzeIssue and BuildImplementationPlan support for the new intent and outcome contracts using existing exact file/region/definition evidence.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-029](AEP-029-implement-analyzeissue-task-handler.md)
* [AEP-030](AEP-030-implement-buildimplementationplan-task-handler.md)
* [AEP-053](AEP-053-bind-planning-decisions-to-exact-repository-evidence.md)
* [AEP-068](AEP-068-support-multi-scope-planning-evidence.md)

## Acceptance Criteria

* Preserve original requirement identity/source and explicit restrictions; reject invented obligations and route unresolved interpretation to review rather than silently changing intent.
* Represent supported presence, absence, replacement and structural conditions independently of operation types/counts. Exact insertions remain assertions only where explicitly requested.
* Plans propose strategy, grounded targets, context needs and verification obligations. They cannot grant edit permission or fabricate evaluator success.
* Retain unsupported verification as UNKNOWN with reasons; permit safe planning to continue without claiming acceptance. DIFF_CHECK_PASSES is not a substitute for functional or content verification.
* Reject stale/cross-execution grounding and dropped criteria; allow paraphrases and equivalent decompositions. Expose context/scope requests using AEP-085 contracts.
* Keep legacy schemas/validation version-specific. Publish new artifacts only after structural and supported semantic checks; no global removal of insertion guards.

## Required Tests

Regress the observed absence/empty-insertion failure, misleading blockquote, invented diff-check criterion, criterion omission, shared outcomes, ambiguity and unsupported tests. Show new-mode acceptance of safe non-insertion plans and continued legacy fail-closed behavior.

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

