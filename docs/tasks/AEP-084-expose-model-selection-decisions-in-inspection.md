# AEP-084: Expose Model Selection Decisions In Execution Inspection

**Status:** Completed

## Context

AEP-056 provides execution inspection and explanation over persisted runtime
objects. AEP-062 already exposes configured limits, consumed, reserved, and
remaining amounts, cost status, and blocked-budget rules in `inspection_cli.py`.
Extend those views rather than introducing another budget renderer. With
AEP-081 and AEP-083, operators also need to see why a particular model ran, why
another was rejected, what it cost, and whether the provider actually used the
selected model.

Once selection is implemented, without a first-class view operators would
have to correlate ModelSelectionDecision, ResolvedAgent,
AgentInvocation, ModelInvocation, and budget records manually, which defeats the
explanation contract.

## Deliverable

Extend the AEP-056 inspection CLI and its machine-readable output to render
model selection decisions, candidate rejection reasons, budget admission
evidence, and requested versus selected versus actual provider identity. Keep
the default output redacted and deterministic.

## Dependencies

* AEP-056
* AEP-057
* AEP-062
* AEP-081
* AEP-082
* AEP-083

## Acceptance Criteria

* `show` for a TaskExecution, AgentInvocation, or WorkflowExecution includes the
  linked `ModelSelectionDecision` when one exists: policy reference, ordered
  candidates, selected Model reference, selection reason, and pinned pricing
  identity.
* Every rejected candidate is displayed with its stable reason and the
  constraint that rejected it. The output distinguishes capability, context
  window, provider restriction, missing price, and budget insufficiency.
* `explain` renders the causal chain from selection policy through budget
  admission, reservation, ModelInvocation, actual provider usage, and
  post-invocation reconciliation.
* The view distinguishes declared default Model, selected Model, requested
  upstream slug, gateway (`openrouter` or `openai`), configured inference
  endpoint, and reported actual model/provider identity. Display reported
  divergence and explicitly unavailable identities; missing identity alone
  does not prove substitution.
* Budget display preserves each configured limit, consumed amount, reserved
  amount, remaining
  amount, and the stable budget rule that blocked or allowed the attempt. It
  covers invocation, input token, output token, duration, and cost dimensions
  where configured.
* Monetary cost display includes its fidelity label (`EXACT`, `CONFIGURED`,
  `ESTIMATED`, or `UNAVAILABLE`) and never renders unavailable cost as zero.
* Selecting a lower-priority candidate because of budget is explained as
  `BUDGET_CONSTRAINED`; blocking because no candidate fits is explained as
  `BUDGET_INSUFFICIENT_FOR_ALL_CANDIDATES`.
* Historical executions without a selection decision render an explicit
  `NOT_RECORDED` state rather than implying static selection or fabricating a
  decision.
* Default human-readable and JSON output omit prompts, prompt bodies, source
  bodies, credentials, raw provider request or response bodies, and raw
  provider error bodies. Existing unsafe-debug behavior remains explicit and
  separately gated.
* Field names, candidate ordering, and reason codes are stable and documented.
  The same persisted evidence produces byte-identical machine output apart from
  explicit volatile fields such as generation timestamps.
* The view works for successful selection, no eligible candidate, budget
  blocked, budget fallback, same-model provider retries, resume, replay, and
  missing cost metadata. It does not imply support for deferred provider-error
  cross-model fallback or hidden OpenRouter provider failover.
* Tests cover an ordered multi-candidate selection, a rejected candidate for
  each constraint class, a budget-constrained lower-priority choice, a
  no-eligible-candidate block, requested versus actual model divergence,
  unavailable cost, a historical record without selection evidence, replay
  reuse, and redaction of sensitive fields.
* Documentation shows example `show` and `explain` output for an issue-to-PR
  execution with two Agents using different candidate policies.

## Out Of Scope

* New selection or budget semantics.
* Live provider queries or price lookups during inspection.
* Mutating or re-selecting a model from the CLI.
* Cross-registration access control changes.

## Implementation State

The existing inspector now adds correlated selection sections to workflow,
Task, and Agent views and explanation output. `model_selection_inspection.py`
projects safe persisted fields without consulting current Resources or providers.
It preserves authored candidate order, rejection codes, pinned pricing,
admission/reservation evidence, configured/effective bounds, same-model attempts,
actual usage, cost fidelity, and reconciliation in an explicit causal chain.

Owner and binding checks reject cross-execution references and mismatched Task,
Model, and pricing identities. Historical evidence explicitly reports
`NOT_RECORDED`; missing actual identities and costs remain unavailable. The
existing budget renderer retains scope rules and displays reserved amounts.
Safe output filters raw provider metadata, Model parameters, snapshots, and
payloads while retaining numeric token counts. Unsafe raw-object inspection
remains opt-in.

The schema-valid two-Agent checkpoint and CLI examples are documented in
[model selection inspection](../operations/model-selection-inspection.md).
Focused tests cover all rejection classes, fallback/blocked/no-eligible states,
retries, replay lineage, resume stability, cost fidelity, identity divergence,
redaction, deterministic output, historical records, and malformed references.
The curated KnowledgeBase source paths already include the updated README,
architecture, tasks, source, and tests; no source configuration bump or manual
edit of derived knowledge is needed.

Validation: `.\.venv\Scripts\python.exe -m pytest -q` passed with 1,656 tests
and four skips on CPython 3.12.1. Changed-document links and `git diff --check`
also pass.

## Implementation Notes

Preserve the public CLI commands (`aep executions show` and `aep explain`) and
additive JSON compatibility. Show candidates in authored order, configured
versus effective output/attempt bounds, provider attempts within a
ModelInvocation, and pricing snapshots identified by exact Model reference.
Resume retains its ledger; replay starts a new ledger linked to source
selection without inheriting source consumption. Tests distinguish these cases.

Read only from immutable runtime evidence. Resolve linked objects through their
existing IDs rather than re-deriving selection from current Resources, because
Resources may have advanced since the execution. Keep the selection section
additive so AEP-056 output consumers continue to work. Reason codes shown to
operators must match the persisted codes from AEP-081 and AEP-083, not a
separate presentation vocabulary.

## Design References

* [AEP-056: Build Execution Inspection and Explanation CLI](AEP-056-build-execution-inspection-and-explaination-cli.md)
* [AEP-062: Add First-Class Execution Budgets](AEP-062-add-first-class-execution-budgets.md)
* [Workflow Runtime](../architecture/workflow-runtime.md)
* [Observability](../architecture/observability.md)
