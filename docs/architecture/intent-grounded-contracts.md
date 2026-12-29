# Intent-Grounded Evidence Contracts

AEP-085 implements version `1.0.0` of the evidence boundary in
[ADR-009](../adr/ADR-009-intent-grounded-execution.md). These contracts are
available to opt-in callers. AEP-086 adds an isolated
[analysis/planning route](../operations/intent-grounded-planning.md) using these
contracts and separate pre-candidate assessment schemas. The production Resource
bundle still selects existing insertion contracts for all six Tasks.

AEP-095 adds explicit `2.0.0` versions of INTENT_CONTRACT, GROUNDED_CONTEXT and
OUTCOME_PLAN for an opt-in v2 interpretation boundary. See
[v2 interpretation and findings](intent-interpretation-v2.md) for its separate
collections, frozen identities, source authority and amendment/replay rules.
Existing v1 payload interpretation below is unchanged; AEP-088 adds v2
`SCOPE_GRANT` and `FOLLOWUP_PROPOSAL` contracts and the controller grant/context
services. v2 candidate verification and publication decisions remain unimplemented.

## Payloads And Ownership

The schemas under `schemas/runtime/intent-grounded/v1/` describe JSON payloads
stored behind the existing immutable GeneratedArtifact envelope. Payloads are
not declarative Resources or new TaskExecution states. The envelope supplies
timestamps, trace, producer and provenance; the payload repeats execution,
TaskExecution and repository revision so a reader can check ownership exactly.

| Artifact type | Contents and authority |
| --- | --- |
| INTENT_CONTRACT | Original Event/request digest, criterion IDs and source quotes/locations, mandatory flags, interpretations, literals/examples, ambiguity, hard path/operation restrictions and immutable amendment lineage |
| GROUNDED_CONTEXT | Complete file/definition/document/absent-file identities, byte spans, preimages, snapshot, source IDs; separate advisory relevance and explicit omissions |
| OUTCOME_PLAN | Proposed strategy, assertions, many-to-many criterion/target coverage, read-only context and risks; no grant authority |
| SCOPE_GRANT | Controller-issued intent/plan/context bindings, exact grounded units, permitted operations, resolved Policies, required approval IDs and superseding lineage |
| CANDIDATE_CHANGE | Grant/intent/plan bindings, canonical patch/tree/environment digests, declared changes and attempt number |
| VERIFICATION_EVIDENCE | Candidate/plan/environment, assertion IDs, versioned verifier, PASS/FAIL/UNKNOWN and content-addressed raw evidence |
| REQUIREMENT_RESULTS | Every criterion and all its assertions, evidence references, PASS/FAIL/UNKNOWN, and separate routing |
| EXECUTION_FEEDBACK | Subject identity, typed category/reason, criterion IDs, bounded diagnostics and routing |
| FOLLOWUP_PROPOSAL | Candidate/context/scope/clarification response union, feedback and attempt lineage, pinned configuration, limits and shared budget-ledger identity |
| INTENT_DECISION | Intent/grant/candidate/results, resolved Policies, action/target digest and approval bindings; accepted publication and review-only publication are distinct actions |

Grounding, intent, grants, verification, results, feedback and decisions require
trusted producer actors. OUTCOME_PLAN, CANDIDATE_CHANGE and FOLLOWUP_PROPOSAL may
be Agent proposals. An actor name inside Agent JSON never establishes authority.
`ContractAuthority` must be built from trusted controller configuration and
authenticated artifact provenance, not from model output or an untrusted import.
The artifact store itself is a trusted dependency, not an authentication service.

## Structural And Binding Validation

`aep.intent_contracts.validate_payload` checks only the selected JSON Schema.
All new payload objects reject unknown fields and use finite discriminated types.
Collections contain at most 128 items unless a smaller bound is specified;
strings, paths, questions and attempt counts have explicit ceilings. Repository
paths are portable relative identifiers, rejecting absolute paths, traversal,
backslashes, drive prefixes and control characters without touching a filesystem.

`IntentContracts.publish`, `validate` and `read` additionally check references
against the artifact store and controller-owned `ContractAuthority`:

* IDs, content digests, exact payload versions, producing execution and revision
  must agree, including dependencies reached through a reference.
  A read is limited to 100 active reference levels and 4,096 distinct artifacts.
  Already validated references reuse the cache without consuming another descent
  level; a complete 100-proposal attempt lineage remains readable at its limit.
* Reference roles cannot be interchanged: a plan or context is not a grant.
* Every criterion must remain in plan and result coverage. An assertion may cover
  several criteria; a criterion may require several assertions. No insertion map,
  operation count or model-label equality is required.
* Exact-byte assertions require an explicit matching EXACT_BYTES criterion.
  EXAMPLE source quotes do not become exact byte obligations. Source quote text,
  including Markdown `>` syntax, remains preserved for explanation.
* Grants match exact grounded preimages/spans and cannot widen user path or
  operation restrictions. Absent targets permit CREATE only. Whole-file rewrite
  or deletion requires an explicit FILE unit; a document section is insufficient.
* Candidate declarations must cite matching grant paths, preimages and operations,
  with declared spans inside granted units. Several change records may address
  one file, including different operation classes in separately granted regions.
  All records for that path must agree on the complete file preimage and final
  postimage digests, and every operation must match a permitted unit and span.
  These checks do not independently derive a diff or prove actual preservation;
  AEP-089 implements that boundary.
* Supported verifier name/version pairs come from the controller, with none
  enabled by default. Non-UNKNOWN verification must cite an enabled verifier.
  Raw evidence is checked for content integrity, ownership and revision. An
  explicitly recorded provenance revision must agree with the top-level revision;
  legacy raw reports without that optional provenance field remain supported.
* PASS requires passing candidate-bound evidence covering every assertion for
  that criterion. FAIL requires contradicting evidence for an applicable assertion,
  even when other cited assertions have PASS or UNKNOWN evidence. An unrelated
  failed assertion cannot establish this criterion's failure. Mixed evidence
  remains retained and does not weaken the requirements for a PASS result.
  Ambiguous criteria remain UNKNOWN. Missing/unsupported evidence cannot become
  PASS; neither passing builds nor model summaries substitute for other assertions.
* Mandatory FAIL/UNKNOWN or unresolved ambiguity prevents CONTINUE routing.
  REVIEW_REQUIRED is routing, not a runtime lifecycle status or a passing result.

The validator authenticates evidence bindings and declared capability; it does
not run text, structural, behavioral or build/test verifiers. Fixtures declare
their synthetic verifier explicitly. AEP-090 will supply real implementations.

## Decisions, Approvals And Follow-Ups

Decision action digests use the existing `approval_digest` function over the
action, repository/branch target, revision, intent/grant/candidate/results digests
and a canonical digest of resolved Policy references. Changing any of these
invalidates the binding. Approval references must carry that same action digest;
required grant approval IDs must be accounted for by an ALLOW decision.

This is a decision-evidence contract, not an approval resolver or permission to
perform a Tool call. AEP-059 still owns human identity, approval status and
expiry. AEP-088/AEP-093 must resolve required approvals, capability and publication
Policy, hard denials and explicitly enabled review-only actions before effects.
A review-only decision retains UNKNOWN/FAIL results and REVIEW_REQUIRED routing;
it never authorizes merge or deployment. Hard Policy denials cannot be overridden
by a proposal, a result or an approval binding.

Follow-up limits identify pinned Workflow/Task configuration and the existing
execution-budget ledger. Each response is bounded independently of provider
retry policy. Per-kind ceilings may be zero to disable a kind; the aggregate
ceiling is positive and at most 100. Limits must equal trusted resolved values.
Attempt numbers advance through immutable parent proposals; the aggregate and
per-kind counts cannot reset in that lineage. POLICY_DENIED,
INVALID_CONFIGURATION and ATTEMPTS_EXHAUSTED feedback routes to STOP, never an
automatic correction. Provider failures remain a distinct category.

Feedback and follow-up validation resolve an exact subject's original intent,
including verification evidence through its candidate and feedback through its
own subject. Criterion IDs must belong to that intent. Omitting criterion IDs
does not permit attaching a follow-up for a different intent or amendment.

These schemas do not schedule work, reserve budgets, or arbitrate competing
proposal branches. AEP-091 must instantiate a finite acyclic Task frontier,
enforce shared time/token/cost/invocation budgets and persist atomic claims.
Agents cannot submit arbitrary Tasks, retrieve knowledge or alter scheduling.

## Canonical Identity And Historical Compatibility

`canonical_bytes` uses UTF-8 JSON, sorted object keys, compact separators,
unescaped Unicode and no NaN/infinity. Array order is authored order and is
significant. Producers must choose deterministic order before publication.
Strings are not normalized: CRLF/LF, Unicode representations, whitespace and
quotation markers remain different bytes. `content_digest(bytes)` hashes the
original bytes; `content_digest(mapping)` hashes canonical JSON. This matches
the existing artifact store's structured-content encoding.

The whole payload participates in its content digest, including type/version,
ownership and lineage. Envelope timestamps do not participate. Artifact IDs
remain immutable storage identities: every reference binds both ID and digest,
not a natural-language summary. Readers reject noncanonical new-mode JSON and
duplicate members. Policy lists are compared as sets and sorted by name/version
for the action digest; payload array ordering remains significant for content.

Readers dispatch on exact contractType/schemaVersion. Only version 1.0.0 is
implemented. Unknown versions fail explicitly; no `latest` lookup or fallback
to legacy interpretation exists. Future incompatible revisions need separate
schemas and explicit readers, preserving the old definitions and fixtures.

Amendments publish new INTENT_CONTRACT artifacts with parent references and
reasons. Original criterion IDs and source provenance remain readable unchanged;
interpretation changes are recorded in the new artifact. Existing request bytes
are never overwritten. A genuinely new request uses its own Event/request
binding and explicit controller-managed execution lineage.

Legacy ISSUE_ANALYSIS, IMPLEMENTATION_PLAN, PATCH and other runtime payloads
retain their original schema selection, insertion requirements and replay
interpretation. No automatic conversion is provided. A future migration must
explicitly choose the new pinned Resource route and produce new evidence; it
must not reinterpret a historical REQUIRED_INSERTION plan. Resume continues
the persisted mode/ledger; replay retains source lineage with its separate
ledger and pinned schema interpretation. AEP-094 owns production promotion.

## Validation And Curated Sources

The [fixture guide](../../fixtures/runtime/intent-grounded/v1/README.md) describes
positive linked scenarios and schema/semantic rejection cases. Run:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_intent_contracts.py -q
.\.venv\Scripts\python.exe -m pytest
```

The existing `.ai/knowledge/aep-repository.yaml` source declarations already
include README, architecture, ADRs, tasks, schemas, source and tests. Updating
those maintained sources synchronizes curated facts without changing a production
Resource version or hand-editing a derived knowledge snapshot.
