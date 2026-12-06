# AEP-089: Support General Edits Within Verified Scope

**Status:** Not Started

## Context

The current insert-oriented representation prevents ordinary replacements/removals. Simply permitting full-file replacement would reintroduce destructive synthesis.

## Deliverable

Sandbox candidate application for insert/replace/delete and independently validated canonical diffs within immutable grants.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)
* [AEP-088](AEP-088-implement-context-negotiation-and-scope-grants.md)
* [AEP-051](AEP-051-bind-patch-generation-to-editable-target-context.md)
* [AEP-066](AEP-066-generate-localized-evidence-bound-patches.md)
* [AEP-067](AEP-067-derive-trusted-region-authorization-server-side.md)
* [AEP-068](AEP-068-support-multi-scope-planning-evidence.md)

## Acceptance Criteria

* Require complete editable preimages/units and matching revision/digests. Allow equivalent one/many-operation implementations without model-label or partition equality.
* Derive actual changed paths/spans server-side, enforce operation classes and preserve bytes outside grants before mutation/publication.
* Handle scope boundary transformation so inserted Markdown/AST structure cannot enlarge authority. Reject stale, ambiguous, overlapping, unsafe and out-of-scope operations.
* Whole-file rewrite/delete requires explicit grant and any Policy-required artifact approval; size thresholds cannot create permission.
* Retain rejected candidates and preservation evidence without publishable artifacts or unguarded Tool writes. Context completeness alone does not prove safety.
* Support a canonical internal representation independent of Agent edit format; any unified-diff adapter must pass the same checks. Keep legacy operation contracts intact.

## Required Tests

Replay safe fixtures derived from missing-context destruction and complete-context 121-line deletion; test targeted replacements/removals, operation regrouping, CRLF, rename/whole-file restrictions, region movement, stale preimages and out-of-region edits. Verify isolated clean-checkout applicability.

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

