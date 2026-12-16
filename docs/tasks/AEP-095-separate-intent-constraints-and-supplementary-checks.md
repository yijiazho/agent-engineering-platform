# AEP-095: Separate Intent, Constraints And Supplementary Checks

**Status:** Not Started

## Context

Issue #153 failed when AnalyzeIssue invented a `diffcheck` reference and left
`onlyreadmechanged` without ownership. The existing JSON shape was valid, but
the proposal conflated requested outcomes, file restrictions and routine checks.
Prompt examples alone cannot guarantee consistent interpretation.

## Deliverable

A versioned opt-in analysis boundary that separates source-backed requirements,
interpretations, hard constraints and supplementary checks before planning.
Extend AEP-085/AEP-086 through explicit new contract versions where necessary;
do not reinterpret their existing payloads or production Resources.

## Dependencies

* [AEP-085](AEP-085-define-intent-grounded-execution-contracts.md)
* [AEP-086](AEP-086-ground-intent-and-outcome-based-plans.md)

## Acceptance Criteria

* Preserve the original request digest, source spans/quotes, interpretations and
  ambiguity. The controller assigns stable requirement identities after a
  structurally valid extraction; later proposals reference those identities.
  Source attribution is inspectable evidence, not proof of semantic fidelity.
* Separate required outcomes from explicit path/operation restrictions and
  optional agent-proposed checks. A supplementary `git diff --check` may supply
  useful evidence without inventing a user criterion or becoming mandatory.
* Represent an explicit restriction such as "only README.md may change" as a
  proposed constraint for trusted resolution by AEP-088 and verification by
  AEP-072/AEP-090. An Agent label never grants or broadens write authority.
* Resolve ambiguity explicitly. Do not silently narrow the user's intent,
  discard obligations, promote examples into exact literals, or transform an
  ambiguous scope into a whole-file permission. Clarification/amendments retain
  source provenance and immutable lineage.
* Plans may group several requirements into one change or use several changes
  for one requirement. Natural-language summaries, decomposition and operation
  counts are not byte-equality contracts; exact requested literals remain exact.
* Publish machine-readable findings with code, payload location, reference,
  explanation and correction disposition. Distinguish UNKNOWN_CRITERION_ID,
  UNOWNED_CRITERION, UNSUPPORTED_VERIFICATION and AMBIGUOUS_INTENT from scope,
  provenance and Policy denials. A missing capability is uncertainty, not an
  assertion that the requested outcome failed.
* Derive later reference choices from the frozen identity set where supported
  by provider schema projection, while retaining server-side reference checks.
  Schema validity never claims that natural-language intent was understood.
* Preserve malformed proposals and findings as non-authorizing attempt evidence
  for AEP-097. No proposal can certify its own interpretation, evidence or grant.

## Required Tests

Use deterministic public/synthetic equivalents of issue #153, including the
unknown `diffcheck` reference and unowned scope restriction. Cover equivalent
paraphrases and decompositions, exact sentences, examples, supplementary checks,
ambiguous paths, omitted requirements and fabricated source references. Assert
precise findings, stable identities and unchanged hard authorization boundaries.

## Scope And Compatibility

This task owns interpretation/proposal contracts and diagnostics, not a verifier
registry (AEP-096), attempt scheduling (AEP-097/AEP-091), scope grants (AEP-088),
or production promotion (AEP-094). Preserve historical failed executions and
legacy validators. Update schemas, fixtures, architecture and inspection docs.

## Design References

* [ADR-009](../adr/ADR-009-intent-grounded-execution.md)
* [Intent-grounded execution](../architecture/intent-grounded-execution.md)
* [Execution plan](../execution-plan.md)
