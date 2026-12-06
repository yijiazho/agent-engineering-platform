# AEP-087: Add Bounded Repository Relationship Context

**Status:** Not Started

## Context

The design prefers graph/AST evidence, but current Python indexing provides definitions without relationship traversal. Larger text dumps do not establish sufficient context.

## Deliverable

A revision-bound relationship provider and bounded Context Builder expansion over Python definitions, statically resolvable imports/references, and associated test/document hints.

## Dependencies

* [AEP-016](AEP-016-build-repository-knowledge-query-api.md)
* [AEP-017](AEP-017-implement-context-builder.md)
* [AEP-039](AEP-039-provision-revision-bound-execution-checkouts.md)
* [AEP-063](AEP-063-build-symbol-aware-repository-knowledge-graph.md)
* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)

## Acceptance Criteria

* Define typed edges with source location, producer/version, revision/snapshot, resolution status and explicit deterministic versus inferred provenance.
* Extract statically resolvable Python relationships without imports/execution. Dynamic/ambiguous/external targets remain unresolved; unsupported languages preserve file evidence.
* Use bounded traversal with cycle detection, hop/node/result/byte/token ceilings and stable order; edges may contain cycles although the Workflow DAG cannot.
* Materialize complete selected definitions/units, deduplicate overlap and report omissions/ambiguity. Never silently present truncated evidence as complete.
* Support exact/lexical fallback with explicit missing relationships. Test/document association heuristics remain advisory and confer no edit authority.
* Keep AEP-069/AEP-070 semantic retrieval optional and compatible; no graph database or full-language dependency is required.

## Required Tests

Use small cyclic/import-alias, unresolved/dynamic import, generated-file, associated-test, stale-revision and budget-exhaustion fixtures. Compare relevant context found, omissions and bytes against current retrieval; prove graph neighbors remain read-only without grants.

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

