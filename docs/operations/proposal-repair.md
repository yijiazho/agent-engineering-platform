# Verification Capabilities And Bounded Proposal Repair

The opt-in `intent-grounded/v2` analysis/planning route separates requested
outcomes, proposed constraints, and supplementary checks. Missing ownership is
a proposal error. Unavailable verification is uncertainty, not malformed intent
or proof of requirement failure. The production six-Task route retains its
legacy contract; these options do not enable candidate edits or publication.

## Legacy Ownership Recovery

`issue-to-pr:1.45.0` retains the six-Task legacy graph and opts
`analyze-issue:1.19.0` into the same repair controller with:

```json
"proposalRepair": {
  "contract": "documentation-scope/v1",
  "maxRepairs": 1,
  "maxFeedbackBytes": 65536
}
```

The Workflow declares `proposalRepair.maxRepairs: 1`. Both Resources declare all
five budget ceilings. AnalyzeIssue permits four aggregate model invocations,
including query embeddings, within its existing token/cost ceilings and a
600,000 ms elapsed ceiling. The Workflow permits ten invocations, retains its
token/cost ceilings, and bounds elapsed time to 1,800,000 ms. Provider transport
failures and semantic corrections retain their separate counts and shared ledger.

The adapter preserves the original failed AgentInvocation and publishes a
non-authorizing `ownership-repair/v1` assessment. Bounded feedback includes that
proposal, findings and the immutable request. Only a fully revalidated child may
publish the ordinary legacy `ISSUE_ANALYSIS`; planning and downstream consumers
receive no new artifact contract. Successful corrections retain criterion IDs,
declared literal insertions, typed outcome assertions (including absence), and
verified evaluator restrictions. Each assertion retains its path, scope type,
region and postcondition; schema-valid fields remain obligations even when
unrelated malformed fields are removed. Wording and retrieval explanations may
change when the formal outcome stays bound. For a criterion without a formal
outcome or literal anchor, the legacy bridge retains its text rather than
claiming it can prove arbitrary semantic equivalence. Unsupported obligations
remain unsupported; duplicate proof or a new unrelated check cannot replace them.
Corrections cannot
drop a file restriction or broaden its source-bound path set. Forged source
bindings and Policy denials block rather than request another model response.

Immutable request-source validation errors, such as exceeding the existing
source-count or line-size limits, return non-retryable `CONFIGURATION` failures
with their original message and available diagnostic metadata before any model
call. Repeating the same immutable request cannot fix those limits.

This is an explicit compatibility adapter, not production promotion of the v2
intent pipeline. Tasks without this opt-in keep their existing failure behavior.
Assessment ownership/digests, pinned Model selection, bounded feedback, durable
dispatch, per-attempt replay context and resume limits use the existing controller.

Historical non-recoverable executions, including issue #164, stay unchanged.
They are not eligible for ordinary resume and cannot acquire this new Resource
contract in place. Deploy the matching new code/image and Resource generation,
build its semantic index with the same image, then use a separately authorized
new run or supported explicit replay overrides. Do not rewrite failure status,
replace historical output, or reset its budgets to force recovery.

## Configure Capabilities

A Task may declare `verification.evaluationRefs`, a subset of its existing
`evaluations` references. Each referenced Evaluation describes a capability in
`spec.verification`: immutable name/version and implementation digest, assertion
families, `inputSchema`, `evidenceSchema`, `evidenceMode`, and limitations.
Use a separate schema Evaluation for the Task's proposal output.

Families describe evidence, not permitted natural-language phrases:
`TEXT_PRESENT`, `TEXT_ABSENT`, `STRUCTURAL_FACT`, `CHANGED_PATHS`,
`CHANGED_OPERATIONS`, `BUILD`, `TEST`, and `SEMANTIC_ASSESSMENT`.
`evidenceMode` is `DETERMINISTIC` or `SEMANTIC`. Descriptors do not install or
execute verifier code. AEP-090 owns actual candidate verifiers.

`VerificationCapabilities` resolves an Agent's proposed exact `name:version`
against the versioned Evaluation references. Unknown names and incompatible
families retain an UNKNOWN binding and bounded reason. Unknown obligation
references and invalid assertion structure are protocol errors. Optional check
IDs are not members of the frozen obligation set.

Unsupported families remain UNKNOWN during evidence checking even when the
proposed verifier name is configured. They cannot claim a resolved capability.

Evaluations listed in `verification.evaluationRefs` describe verifier capabilities
and are excluded when selecting the Task's proposal-output schema Evaluation.
Declare a separate output validator; exactly one is still required. Capability
Policy conditions are validated as JSON Schema before matching; malformed
conditions block authorization rather than skipping a deny or approval rule.

Bindings pin intent, assertion, capability configuration, Task, candidate and
environment identities. Candidate/environment are null during planning; these
pre-candidate bindings cannot be used as acceptance proof. Actual evidence must
come from the trusted verifier boundary, not model-authored JSON, and match all
identities and the configured evidence schema. Missing evidence, failed verifier
execution, and a verified FAIL are distinct. Semantic reviewer Model/Prompt
versions, supporting addresses and uncertainty are required, and a model opinion
always remains UNKNOWN/review regardless of confidence.

The v2 planner interprets `verificationStrategy` as a proposed exact capability
name/version when the Task opts in. Scope constraints resolve against changed
paths/operations, never insertion predicates. A general outcome with no exact
literal needs semantic assessment; unavailable support retains review. An exact
literal can propose text-presence verification. Richer typed assertions can use
the resolver API without changing or parsing requirement prose.

Task, Workflow and referenced Evaluation pre-execution Policies restrict
capabilities using `verify:<name>:<version>`. Conditions inspect the capability,
Task reference, assertion family, and intent/candidate/environment digests. Deny
and require-approval rules fail closed; this resolver does not resolve approvals.

## Enable A Finite Repair Template

Configure the exact same-Task correction template explicitly:

```yaml
# Workflow.spec
proposalRepair:
  maxRepairs: 2
budget:
  maxModelInvocations: 6
  maxInputTokens: 500000
  maxOutputTokens: 64000
  maxCostUsd: 1
  maxElapsedMs: 600000

# Each opted-in Task.spec
executionContract: intent-grounded/v2
proposalRepair:
  maxRepairs: 1
  maxFeedbackBytes: 65536
budget:
  maxModelInvocations: 3
  maxInputTokens: 120000
  maxOutputTokens: 32000
  maxCostUsd: 0.5
  maxElapsedMs: 300000
```

Both Workflow and Task must declare all five budget ceilings. Cost budgets also
require Model pricing. Publish new immutable Resource versions when enabling or
changing these settings. No setting resets the existing execution ledger.

For a `REPAIR_REQUIRED` finding, the handler preserves the original response and
assessment and returns recoverable failure code `PROPOSAL_REPAIR`. The existing
scheduler creates a new TaskExecution with deterministic identity and parent
lineage. Task states are unchanged. Provider retries remain Model configuration;
semantic corrections consume their own stage/aggregate repair counts and the
same invocation/token/cost/time budgets. Existing dispatch claims and terminal
return recovery prevent duplicate provider work.

Semantic repair children do not consume the scheduler's ordinary retry allowance,
regardless of whether a transport failure precedes or follows the repair. They
also do not reset ordinary retries already consumed by that Task.

Context Builder supplies the original source manifest or frozen planning intent,
bounded findings, prior proposals in the repair lineage, and permitted
capabilities. The correction must pass full schema, source, reference, and
coverage validation. Prior source-backed obligations from any ancestor and
path/operation restrictions cannot be removed or broadened by reclassifying
them as context. The controller does not claim that
source coverage proves arbitrary semantic equivalence between paraphrases.

An EXACT_BYTES value that is null or mistypes its valid source quote can be corrected to
the cited bytes. The correction must retain the exact-byte mode and original
source citation; it cannot drop or move the literal obligation.

Repair preservation uses validated `sourceId`, `start`, `end`, and `quote` fields
against the immutable request. Extra properties on malformed source references
can be removed without losing an obligation or freezing invalid JSON fields.
Identical duplicate declarations establish one obligation; distinct identities
or declarations still require separate coverage. Coverage records for source
IDs absent from the immutable request establish no preservation obligation.

Uncertainty routes to REVIEW_REQUIRED and does not consume semantic repairs.
Source forgery and Policy/scope denial block correction. A `proposal-repair`
pre-execution Policy can deny the correction capability before another model
call. Disabled/exhausted correction and oversized feedback retain explicit
reasons and never publish invalid intent or plans.

## Inspect And Recover

Inspect the Workflow, its TaskExecution parent lineage, and attached
EVALUATION_REPORT artifacts using the existing `aep --state-file ...` inspection
commands. Failure details retain the repair code, assessment ID, and immutable
configuration digest. `interpretationSummary` exposes routing and findings;
proposal bodies, including `priorProposal`/`priorProposals` in repair context, are
redacted by default. Task `proposalRepairResult` exposes parent/configuration
bindings, prior/current finding codes and source-role coverage changes without
source quotes. Planning assessment bodies retain pre-candidate capability bindings.
Artifact `verificationSummary` exposes binding IDs, families, resolved capability
names and UNKNOWN reasons through default inspection, without strategy prose.

A restart can continue schedulable child attempts under the existing durable
claims. An ambiguous claimed dispatch is not automatically redispatched; use the
existing resume checks and reconcile its evidence. Resume does not reset repair
counts or budgets. Historical failed attempts remain immutable. Publication
remains unavailable on the isolated v2 route, including when analysis/planning
complete successfully with UNKNOWN satisfaction.

See [v2 interpretation](../architecture/intent-interpretation-v2.md),
[resume](workflow-resume.md), and the
[credential-free example](../../fixtures/proposal-repair/README.md).
