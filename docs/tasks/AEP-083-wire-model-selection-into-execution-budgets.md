# AEP-083: Wire Model Selection Into Execution Budgets

**Status:** Completed

## Context

AEP-062 has implemented model-agnostic hard budgets, atomic reservations,
retry/resume accounting, reconciliation, and inspection in
`execution_budgets.py`. Extend this ledger rather than replace it.
AEP-081 defines how one
eligible Model is selected from an ordered candidate policy. AEP-082 adds the
OpenRouter adapter. Those pieces are not sufficient until a candidate attempt
and its budget charge are the same durable decision.

Before AEP-083, the four Agent Resources under `.ai/agents/` selected the same
`default-reasoning` Model. The desired behavior is that the Issue Analyzer,
Planner, Code Generator, and PR Writer may prefer different models for their
different jobs while remaining bound by one workflow budget. A fallback must
not reset consumption, and an exhausted budget must not silently pick a cheaper
model unless the policy explicitly allows it.

## Deliverable

Integrate selection and budget admission into the Task and Agent invocation
path, persist the linked decision and consumption evidence, and update the
repository Resource bundle so each Agent declares its own selection policy and
the issue-to-PR workflow declares explicit budgets.

## Dependencies

* AEP-010
* AEP-011
* AEP-012
* AEP-013
* AEP-040
* AEP-046
* AEP-058
* AEP-062
* AEP-081
* AEP-082

## Acceptance Criteria

* A TaskExecution attempt resolves its Agent selection policy, evaluates
  candidates against immutable constraints, and performs hard-budget preflight
  for each candidate before any ModelInvocation or provider request exists.
* The admission order is explicit and deterministic: resolve policy, filter
  candidates, then atomically check remaining budget, record the selection
  decision, and reserve the candidate allowance before dispatch. Failure
  dispatches no provider call and leaves no ambiguous reservation. Candidate
  checks use one ledger state under the store writer fence, not repeated
  mutating preflight calls for rejected candidates.
* Budgets retain AEP-062's WorkflowExecution, Task-identity across retries,
  Agent, and execution-override scopes, never a selected Model scope. Switching models does
  not reset, split, or create a new aggregate budget.
* Preserve invocation identity: one ModelInvocation may contain multiple
  same-model provider retries. Reserve granted attempts before dispatch and
  reconcile `attemptCount`, actual usage, and unreconciled attempts using
  AEP-062. Rejected pre-dispatch candidates consume no provider invocation
  units. New dispatched work is a new ModelInvocation; recovery honors pair
  claims and never duplicates uncertain dispatch.
* Model-level limits intersect with workflow and task budgets; the most
  restrictive applicable limit wins. A selection policy cannot widen a hard
  limit or exempt a candidate from it.
* With `budgetFallback: DENY`, a highest-priority candidate that cannot fit the
  remaining budget blocks the attempt with `BUDGET_INSUFFICIENT`; the system does
  not silently downgrade to a lower-priority model. Highest priority means the
  first otherwise eligible candidate, not necessarily the first list entry.
* With `budgetFallback: LOWER_PRIORITY_ONLY`, a lower-priority candidate may be
  selected only when it is eligible on every other constraint and fits the
  remaining budget. The decision records `BUDGET_CONSTRAINED` and each rejected
  higher-priority candidate with its minimum requirement.
* Under `LOWER_PRIORITY_ONLY`, when otherwise eligible candidates exist but
  none fits, the attempt ends with the stable
  `BUDGET_INSUFFICIENT_FOR_ALL_CANDIDATES` blocked reason. The evidence includes
  each candidate's minimum requirement and the budget rule responsible.
  No otherwise eligible candidate instead produces
  `MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE`. Preserve the underlying budget rule
  and scope alongside the selection-level reason.
* A monetary budget fails closed before dispatch when the selected candidate's
  cost is `UNAVAILABLE` or its pinned price source is missing. A budget that
  does not enforce monetary cost may proceed; record known actual cost when
  available and otherwise record `UNAVAILABLE`.
* Actual provider usage reconciles the reservation after each invocation. An
  overrun is recorded as budget evidence, is charged to the attempt, and blocks
  further governed work; it is never hidden by resetting a counter.
* Selection and reservation are atomic for a budget scope. Concurrent Tasks
  cannot both spend the last available invocation, token, or cost unit.
* Exact-limit behavior is well defined: consuming exactly the configured limit
  succeeds and leaves zero remaining; any next governed invocation is blocked.
* Retry and resume consumption follows the AEP-062 rule. A resumed execution
  retains its ledger. Recovery of an already claimed invocation uses its
  recorded selection and reservation without re-admitting or redispatching it.
  New work rechecks admission against remaining budget and pinned policy,
  candidate, and pricing identities, creating new linked evidence.
* Each of `.ai/agents/issue-analyzer.yaml`, `.ai/agents/planner.yaml`,
  `.ai/agents/code-generator.yaml`, and `.ai/agents/pr-writer.yaml` declares an
  explicit `modelSelectionRef` and is version-bumped. Their policies express
  different capability, context, quality, and cost priorities. At least two
  Agents select different Models for the same workflow inputs under normal
  budget conditions.
* The repository bundle adds the referenced `.ai/model-selection/*.yaml`
  policies and any OpenRouter-backed `.ai/models/*.yaml` candidates with
  explicit versions, capability metadata, and pinned pricing where a monetary
  budget or cost ceiling applies. `latest` is never used.
* `.ai/workflows/issue-to-pr.yaml` declares a workflow-level `spec.budget`,
  and the cognitive Tasks declare applicable task-level limits where they are
  narrower. The existing `inputContextTokenBudget` remains independent of
  output-token and aggregate workflow budgets.
* Selection and budget evidence remain linked to the same TaskExecution and
  AgentInvocation. Replay preserves the source decision as provenance and uses
  its recorded Model choice by default, but starts a new ledger under AEP-062;
  it never copies source consumption or reservations. New provider dispatch
  requires admission even when the Model choice is reused. Explicit selection
  overrides create new decisions without rewriting source evidence.
* Tests cover exact-limit success, pre-invocation rejection, post-invocation
  exhaustion, per-Agent policy differences, budget fallback charging only the
  dispatched candidate,
  budget-denied fallback, no eligible candidate, missing cost metadata,
  concurrent reservation, overrun recording, retry accounting, resume reuse,
  and failure to widen a higher-scope limit.
* Documentation includes bounded issue-to-PR and evaluation-suite examples that
  show per-Agent selection, budget scope, fallback behavior, and the stable
  blocked reasons.

## Out Of Scope

* Implementing AEP-062's budget ledger or inspector itself.
* New provider adapters beyond OpenRouter.
* Automatic model promotion from ExperimentResult or EvaluationSuite scores.
* Live price lookup or provider-driven candidate ordering.
* Cross-registration budget pooling.

## Implementation State

`model_admission.py` now joins deterministic selection to the AEP-062 ledger.
Candidate plans read one fenced ledger snapshot; only the selected allowance is
reserved. The decision, ResolvedAgent, reservation, and immutable TaskExecution
recovery link commit together, with rollback on failure. Both cognitive handler
paths use this boundary; static `modelRef` retains its existing preflight.

Budget fallback records stable selection-level reasons, underlying rule/scope,
and minimum requirements. Invocation evidence links the selection decision and
records configured/effective bounds. Resume reuses admission and pair claims;
replay retains source choice provenance but reserves against a new ledger.
Recovery normalizes incomplete pricing before validating persisted budget
evidence. Unclaimed dispatch rechecks numeric limits, sticky scope blocks, and
elapsed limits, counting its full existing allowance once without reserving
twice; rejected admissions retain rejection evidence and
release unused allowances once.
Handler schema and Tool checks run before the admission transaction commits.

The production bundle version-bumps all four Agents and cognitive Tasks and
adds four policies, two dated OpenRouter Models with pinned prices, and explicit
workflow/task budgets. The self-hosting inventory and references are synchronized.
See [selection and budgets](../architecture/model-selection-budgets.md) for
per-Agent order, bounded issue-to-PR/evaluation examples, reasons, and recovery.

Focused tests cover admission denial/fallback, missing prices, minimum positive
allowances, exact limits, overrun/retry accounting, concurrent writers, rollback,
resume/replay, uncertain dispatch, linked handler evidence, and Agent differences.
The curated KnowledgeBase already includes the updated README, architecture,
tasks, schemas, source, and tests; its source configuration needs no version bump.
No derived knowledge snapshot is hand-edited and no live Model call is claimed.

## Implementation Notes

### Candidate Fit And Existing Admission

Use AEP-062's allowance calculation: bound output tokens and retry attempts by
remaining budget and Model limits. A candidate fits if a safe positive allowance
can be reserved; its full configured maximum need not fit. Record configured
and effective output/attempt bounds. Do not introduce an undeclared minimum
useful output size. Monetary admission requires pinned conservative pricing
even when exact cost is reported later. Missing price is not zero; known actual
cost may still be recorded without monetary limits.

### Production Configuration And Recovery

Document candidate order separately for each Agent; list order is authored
priority, not a price sort. Use exact Model versions and OpenRouter endpoint
restrictions from AEP-082. Budget fallback happens before dispatch; provider
failures do not advance to another model in this series. Retries remain bounded
attempts on the selected Model.

Extend the existing cross-process budget transaction to commit selection and
reservation together. Keep source decisions immutable and link superseding
decisions. Distinguish resume within one ledger from replay into a new ledger.
Update dependent Resource versions, reference graphs, and the self-hosting
expected inventory together when changing the production bundle.

Treat the selection decision and the budget reservation as two linked records
written in the same admission step. If the active runtime store cannot provide
an atomic reserve-and-record operation, serialize admission for the affected
budget scope rather than allowing a race. Do not compute remaining budget from
mutable provider responses alone. The `.ai` bundle should remain credential-free:
model slugs, capability metadata, and prices are declarative; API keys stay in
environment-referenced secret files.

## Design References

* [AEP-062: Add First-Class Execution Budgets](AEP-062-add-first-class-execution-budgets.md)
* [AEP-081: Define The Deterministic Model Selection Contract](AEP-081-define-deterministic-model-selection-contract.md)
* [Workflow Runtime](../architecture/workflow-runtime.md)
* [Small-Scale Deployment](../architecture/small-scale-deployment.md)
