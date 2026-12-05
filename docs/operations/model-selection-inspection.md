# Inspect Model Selection

`aep executions show`, `aep tasks show`, `aep invocations show`, and `aep explain`
read the runtime checkpoint. They do not load current Resources, run selection,
fetch prices, or contact providers. Inspection remains read-only.

## Issue-To-PR Example

The [illustrative checkpoint](../../fixtures/inspection/model-selection.json)
contains thirteen schema-valid runtime objects. It captures two completed
cognitive Tasks in a running issue-to-PR execution: Issue Analyzer chooses
`router-efficient` and Planner chooses `router-coding`, using separate policies.
This deterministic example uses synthetic execution evidence.

```sh
aep --state-file fixtures/inspection/model-selection.json executions show workflowexecution-084000000001
aep --state-file fixtures/inspection/model-selection.json explain workflowexecution-084000000001
aep --state-file fixtures/inspection/model-selection.json --output json tasks show taskexecution-084000000001
aep --state-file fixtures/inspection/model-selection.json --output json invocations show agentinvocation-084000000002
```

The same commands run through `python -m aep.inspection_cli` in a local venv.
An abridged `show` result is:

```text
Workflow execution: workflowexecution-084000000001
Status: RUNNING
Workflow: issue-to-pr:1.40.0
budget maxCostUsd: configured=5 consumed=0.004992 reserved=0.0 remaining=4.995008 rule=Workflow
Model selection evidence: RECORDED
Tasks:
- taskexecution-084000000001  Task/analyze-issue:1.14.0 attempt 1  SUCCEEDED  depends on none
  Model selection: RECORDED
    Policy: ModelSelectionPolicy/issue-analyzer-models:1.0.0
    Decision: modelselectiondecision-084000000001 DECLARED_ORDER
    Default: Model/router-efficient:1.0.0
    Selected: Model/router-efficient:1.0.0
- taskexecution-084000000002  Task/build-implementation-plan:1.17.0 attempt 1  SUCCEEDED  depends on taskexecution-084000000001
  Model selection: RECORDED
    Policy: ModelSelectionPolicy/planner-models:1.0.0
    Decision: modelselectiondecision-084000000002 DECLARED_ORDER
    Default: Model/router-coding:1.0.0
    Selected: Model/router-coding:1.0.0
```

`explain` preserves the workflow outcome and decisive evidence, then shows each
Task's selection-to-consumption chain. An abridged excerpt is:

```text
Outcome: RUNNING
Task: taskexecution-084000000001
Model selection: RECORDED
  Ledger: workflowexecution-084000000001
  Policy: ModelSelectionPolicy/issue-analyzer-models:1.0.0
  Decision: modelselectiondecision-084000000001 DECLARED_ORDER
  Selected: Model/router-efficient:1.0.0
  ModelInvocation: modelinvocation-084000000001 SUCCEEDED
    Requested: openai/gpt-4.1-mini-2025-04-14 gateway=openrouter endpoint=openai
    Reported: model=openai/gpt-4.1-mini-2025-04-14 provider=OpenAI divergence=False
    Cost: 0.000832 EXACT
Task: taskexecution-084000000002
Model selection: RECORDED
  Policy: ModelSelectionPolicy/planner-models:1.0.0
  Selected: Model/router-coding:1.0.0
  ModelInvocation: modelinvocation-084000000002 SUCCEEDED
    Requested: openai/gpt-4.1-2025-04-14 gateway=openrouter endpoint=openai
    Reported: model=openai/gpt-4.1-2025-04-14 provider=OpenAI divergence=False
    Cost: 0.00416 EXACT
```

The full output includes authored candidate order, pinned pricing, admission
allowances, configured/effective output and retry bounds, provider attempts,
token usage, and reconciliation charges. Workflow budget totals are the
checkpoint's aggregate; Task scope displays retain their recorded budget
snapshots. Neither is recomputed from current Resources or live prices.

## Stable JSON Fields

All fields are additive to the AEP-056 views. Object keys are serialized in
sorted order. Decision and invocation lists use persisted creation time and ID;
candidate and retry-attempt arrays retain recorded order. Inspection generates
no timestamps, so repeated reads of the same checkpoint are byte-identical.

| Location | Meaning |
| --- | --- |
| `modelSelectionState` | Workflow/explanation state: `RECORDED` or `NOT_RECORDED` |
| `modelSelections[]` | Workflow/explanation entries keyed by `taskExecutionId` |
| `modelSelection` | Selection section in TaskExecution and AgentInvocation `show` |
| `state`, `decisions[]` | Presence state and persisted selection decisions; no decision is synthesized |
| `ledger.workflowExecutionId`, `ledger.sourceExecutionId` | Current ledger and optional replay source execution |
| `policyRef`, `candidates[]` | Exact policy version and authored candidate priority |
| `constraints`, `constraintScopes[]` | Persisted intersected restrictions and their originating scopes |
| `declaredDefaultModelRef`, `selectedModelRef` | Agent default and actual chosen AEP Model reference |
| `selectedConfiguration` | Pinned requested upstream model, gateway, endpoint, and declared bounds |
| `pricingIdentity` | Exact Model reference and pinned USD pricing source/rates/effective time |
| `rejectedCandidates[]` | Model reference, persisted `reason`, rejecting `constraint`, and optional `budgetRule` |
| `admission.allowance`, `admission.reservation` | Configured/effective allowance and originally committed reservation |
| `admission.decision`, `admission.rejection` | Recorded allowance decision or later dispatch rejection, including rule and scope |
| `modelInvocations[]` | Correlated provider invocations, each containing same-model retry attempts |
| `identity` | Requested slug, gateway, configured endpoint, reported model/provider, availability states, and divergence |
| `configuredBounds`, `effectiveOutputTokenLimit`, `effectiveProviderAttemptLimit` | Declared and granted limits |
| `providerEvidence.attempts[]` | Safe provider attempt evidence within one ModelInvocation |
| `tokenUsage`, `cost`, `reconciliation` | Actual recorded usage, amount/fidelity, and ledger charge |
| `causalChain[]` | `SELECTION`, `ADMISSION`, then `MODEL_INVOCATION`, `PROVIDER_USAGE`, and `RECONCILIATION` for each invocation |
| `modelEvidence` | The same safe invocation projection in direct ModelInvocation `show` |

`cost.amount` is null with fidelity `UNAVAILABLE` when no reliable actual cost
is recorded. Known zero cost remains zero with its recorded fidelity. Other
fidelity labels are `EXACT`, `CONFIGURED`, and `ESTIMATED`. Budget consumption is
the ledger's known accumulated amount, accompanied by its separate cost status;
it is not an assertion that missing provider cost was zero. Reconciliation retains
each scope's `remaining.configured` rule objects (`value`, `scope`, and optional
`resourceRef`), alongside scalar consumed, reserved, and remaining amounts.

Reported identities use `REPORTED` or `UNAVAILABLE`. Missing identity produces
null divergence, not a substitution claim. Inspection displays reported
divergence without guessing whether an upstream alias represents the same model.

## Blocks, Recovery, And Privacy

Selection reason codes come directly from persisted decisions:
`DECLARED_ORDER`, `REPLAY_REUSED`, `BUDGET_CONSTRAINED`,
`BUDGET_INSUFFICIENT`, `BUDGET_INSUFFICIENT_FOR_ALL_CANDIDATES`, and
`MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE`. Failed selection before ResolvedAgent
creation remains discoverable by its owned TaskExecution decision. `explain`
uses `MODEL_SELECTION_BLOCKED` for failed eligibility and retains existing
`BUDGET_BLOCKED` outcomes when Task budget rules block the attempt.

Rejections preserve capability, context, provider restriction, price, and budget
reason codes and their exact rejecting constraint. Budget rule details include
the original reason, dimension, scope, Resource reference, required amount, and
remaining allowance. Numeric overruns, sticky unknown spend, and elapsed
rejections retain their persisted evidence.

An admitted checkpoint remains inspectable before the handler attaches the Task's
top-level `resolvedAgentId`: inspection validates and follows
`modelAdmission.resolvedAgentId` during that recovery interval. Two present,
conflicting links are rejected.

Resume displays the same ledger and decision. Replay displays the new ledger
alongside `sourceDecisionId` and its source execution ID; it never reads or adds
source consumption to current totals. A historical Task or invocation without
selection evidence reports `NOT_RECORDED`, even if a static Model reference exists.

Default human and JSON views filter provider metadata and selection snapshots.
They omit prompts, source/output bodies, credentials, raw provider payloads,
provider errors, and arbitrary extra metadata. Pricing URLs omit user information,
query parameters, and fragments. Numeric token usage remains visible.
`--unsafe-debug` is the existing explicit opt-in for raw supported object fields;
the new correlated projection itself stays allowlisted. Cross-execution links,
missing decisions, and mismatched Model/pricing bindings fail with
`RUNTIME_REFERENCE_MALFORMED` rather than joining unrelated evidence.

This view introduces no provider-error cross-model fallback or hidden gateway
failover. See [selection and budgets](../architecture/model-selection-budgets.md)
and [OpenRouter operations](openrouter-model-provider.md) for execution semantics.
