# Intent Interpretation And Frozen Identities (AEP-095)

`Task.spec.executionContract: intent-grounded/v2` selects an isolated
AnalyzeIssue -> BuildImplementationPlan route. Both Tasks must select v2; mixed
versions, legacy consumers and downstream edit/publication Tasks are rejected by
DAG resolution. Production retains legacy artifacts and separately opts its
versioned AnalyzeIssue Task into the bounded ownership-repair adapter; that
adapter does not promote these v2 contracts into legacy consumers.
This implements interpretation/proposal contracts. Opt-in capability resolution
and bounded proposal repair extend this route; see
[proposal repair operations](../operations/proposal-repair.md). Scope grants,
candidate verifier implementations and production promotion remain separate.

## Separate Expression From Authority

The versioned analysis proposal has four independent collections:

* `requirements`: source-backed requested outcomes, interpretations, proposed
  exact literals, ambiguities and bounded read-target proposals.
* `constraints`: proposed path/operation/semantic restrictions with their own
  source references. Frozen constraints retain `resolution: PROPOSED`.
* `supplementaryChecks`: optional agent-proposed evidence strategies. The
  controller freezes them with `mandatory: false`; they are not obligations.
* `sourceCoverage`: one explicit role/disposition for every source unit,
  including context, examples and unresolved interpretation.

An explicitly requested whitespace check can be extracted as a requirement.
A routine suggested `git diff --check` is a supplementary check. Platform checks
remain versioned Task/Evaluation/Policy configuration, not manufactured user
requirements. Source attribution validates origin bytes, not semantic fidelity;
the controller does not claim to prove the interpretation through keyword matches.

There is no new whitelist of permitted natural-language requirements. Unknown
meaning and unavailable proof remain expressible. A proposal's label, confidence,
path or verification strategy never grants scope or establishes acceptance.
All interpretation assessments record `satisfaction: UNKNOWN`.

## Source Manifest And Identity Freeze

The controller hashes the exact original title/body and supplies nonblank source
units from **both** fields. Each unit retains its field, exact quote, source ID,
and half-open start/end offsets measured in Unicode code points in that field.
Source references inside proposals use half-open offsets relative to the cited
unit's quote. Quoted bytes and bounds are checked against the immutable request;
fabricated source references block the proposal.

Bounds are 512 KiB per request, 128 source units, and 4,096 characters per unit.
Existing ContextPackage and shared execution-budget ceilings also apply.
Blank lines remain bound by the original request digest even though they do not
need model coverage records.

An item can cite several spans; several items can cite one span. This removes
the v1 coupling between one source line and one criterion. Coverage can expose
omitted source units or dropped frozen obligations. It cannot independently
prove that an Agent correctly classified every source sentence. Raw sources,
interpretations and ambiguities remain available for review and later drift audit.
Every declared REQUIREMENT or CONSTRAINT source role needs a source-linked owner
of that same role. An owner for one role cannot discharge another role on a
mixed-role source unit.

After structural, source and coverage checks, the controller replaces local
proposal IDs with `requirement-*`, `constraint-*` and `check-*` identities. Their
inputs are contract version, request digest, role, canonical source anchors and
an accepted extraction slot; summaries, proposed targets and implementation
prose do not determine identity. Slots disambiguate items sharing an anchor.
The accepted manifest freezes those identities. Later proposals and replay reuse
the manifest/identities rather than re-extracting identity from their prose.
Independent reinterpretations or changed decompositions of the original request
are not asserted to be semantically identical automatically.

`INTENT_CONTRACT` version `2.0.0` stores the source manifest, frozen collections,
coverage, controller-derived analysis assessment and exact platform restrictions.
Trusted `ContractAuthority` supplies the expected source manifest and configured
restrictions; a model cannot replace them. Ambiguity findings remain attached to
the frozen manifest and cannot disappear merely because a plan omits ambiguity.
The assessment is recomputed after sorting and assigning frozen identities, so
finding locations, ordering and bounded selection describe the frozen collections.
Invalid raw proposal evidence retains locations in the original proposal.

Controller-owned amendments require both an exact parent intent reference and
an amendment reason. Parent artifacts retain their own source bytes/digests and
remain immutable; new request bytes require a new request authority. This is a
contract API, not an implemented clarification dispatch or approval controller.

## Planning References And Coverage

The planner receives the frozen intent and revision-bound grounding through
Context Builder. Controller-projected ResolvedAgent schemas narrow obligation,
literal and supplementary-check references to the corresponding frozen sets.
The specialized schema is bound before model-selection admission persists the
ResolvedAgent, decision and budget reservation. The declared Agent schema is
still validated against the Task contract first. Admission recovery requires
the same projected schema and reuses its existing reservation.
The specialized schema is persisted before model dispatch. Provider projection
is a generation aid; full server-side schema and reference checks remain active.
An empty reference set never becomes unrestricted authority.

Plans contain strategy, steps, explicit obligation coverage, exact literal
bindings, optional check selections and ambiguities. Steps and obligations form
a many-to-many relation. A requirement may use several steps, and one step may
cover several requirements. Summaries and operation counts are not equality
contracts. Every requirement **and constraint** needs exactly one coverage entry;
step references and coverage references must agree. Constraints do not acquire
insertion predicates just to fill a planner schema.
A requirement marked PLANNED must bind at least one step. The step may implement
the outcome or inspect evidence that it is already satisfied; mutation is not
required. A requirement marked UNKNOWN may retain no steps and routes to review.
Global constraints can have coverage without a step binding.

Frozen EXACT_BYTES claims retain their exact source-bound value in literal
bindings. OUTCOME and EXAMPLE entries do not become exact literals through a
plan. An extraction that proposes exactness for an example source retains an
explicit review finding; source presence alone cannot prove that exactness was
intended. Unavailable verification retains UNKNOWN/review and a reason while a
safe, non-authorizing planning proposal can still be persisted.

Version `2.0.0` GROUNDED_CONTEXT and OUTCOME_PLAN payloads bind the same intent,
request authority and revision. They are not v1 payloads with a changed label.
Only INTENT_CONTRACT, GROUNDED_CONTEXT and OUTCOME_PLAN are supported v2 evidence
types here. There is no v2 scope grant or accepted-publication decision.

## Findings And Attempt Evidence

Each finding carries `code`, JSON-pointer-style `location`, optional `reference`,
bounded `explanation`, and `disposition`. There are at most 128 retained findings;
blocking/repair findings take precedence over review notes at that bound. The
complete raw JSON response remains available in private attempt evidence.

| Findings | Disposition |
| --- | --- |
| INVALID_SCHEMA, UNKNOWN_CRITERION_ID, UNOWNED_CRITERION, duplicate/unknown references, literal-binding errors | REPAIR |
| UNSUPPORTED_VERIFICATION, AMBIGUOUS_INTENT | REVIEW |
| SOURCE_BINDING_MISMATCH, PROVENANCE_DENIED, SCOPE_DENIED, POLICY_DENIED | BLOCK |

Hard denials cannot be downgraded to repair. Uncertainty is not retried as bad
JSON or reported as verified requirement failure. Preflight/admission failures
without a model response retain their existing Task failure classification.

The handler uses the existing invocation, schema Evaluation and budget pipeline.
A malformed response remains a failed proposal; it produces no trusted intent
or plan. An `EVALUATION_REPORT` with payload type INTERPRETATION_ASSESSMENT
retains its original JSON, invocation ID, request digest and structured findings.
Valid uncertain interpretations may complete analysis/planning with review
routing; this does not claim that requirements passed or authorize effects.
Without `proposalRepair`, failures retain the original terminal behavior.
Explicit versioned Task/Workflow settings can schedule finite child attempts
for REPAIR findings through the existing scheduler and execution budget ledger.
REVIEW uncertainty never becomes a semantic retry, and BLOCK findings cannot
be repaired into authority. Each attempt and response remains immutable.

An optional typed `GeneratedArtifact.interpretationSummary` exposes phase,
protocol validity, UNKNOWN satisfaction, routing and findings through
`aep artifacts show <assessment-id> --json`. Default inspection redacts raw
proposals, source quotes and interpretation bodies. Invalid model output is also
retained by the existing AgentInvocation boundary; declared JSON Schema
Evaluation remains distinct from semantic reference/coverage findings.

## Compatibility And Remaining Consumers

V1 schema interpretation and readers remain exact. V2 does not migrate existing
artifacts or weaken the production insertion route. Rebuilt replay normalizes
known v2 execution ownership while retaining source/manifest/proposal meaning;
historical evidence and sources remain immutable. Unknown versions fail closed.

AEP-088 implements trusted constraint resolution and scope grants. AEP-072/AEP-090 own actual
changed-path and candidate verification. AEP-096 adds opt-in versioned capability
resolution; a strategy string alone does not certify capability availability.
AEP-097 adds bounded proposal repair, AEP-091 owns the other follow-up kinds, and AEP-094 owns
production promotion. There is no live pilot or verifier execution in AEP-095.

The [v2 schema directory](../../schemas/runtime/intent-planning/v2/definitions.schema.json),
[fixture guide](../../fixtures/intent-interpretation/README.md) and
[regressions](../../tests/test_intent_interpretation.py) cover this boundary.
