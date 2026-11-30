# AEP-081: Define The Deterministic Model Selection Contract

**Status:** Completed

## Context

Before this task series, all four Agent resources under `.ai/agents/` bound
`Model/default-reasoning@1.1.0`, whose Model declares `provider: openai` and
`model: gpt-5`. AEP-042 made the live adapter provider-specific and AEP-046
coordinates OpenAI rate limits per model and configured quota. AEP-062 has
implemented hard execution budgets, atomic reservations, reconciliation, and
inspection, but treats a Model as an already-resolved, stable identity.
Agents can already declare different static `modelRef` values; ordered candidate
selection and provider dispatch were the missing capabilities. AEP-083 now
supplies per-Agent production policies and atomic budget admission; see
[selection and budgets](../architecture/model-selection-budgets.md).

Operators want different Agents to be able to use different models and
eventually route through OpenRouter. If selection happens inside a prompt, from
live price or availability, or through an adapter's hidden fallback, AEP cannot
answer four required questions:

* which model was allowed to run,
* why it was chosen over another,
* which budget or scope was charged,
* whether replay reproduces the decision.

Selection is a control-plane decision. It must be declarative, deterministic,
recorded before dispatch, and independent of Agent output. The contract must
also preserve today's static single-Model behavior for Agents that do not opt
in.

## Deliverable

Add a versioned `ModelSelectionPolicy` Resource, optional Model capability
metadata, extensions to existing pinned USD pricing, an optional Agent binding
to the policy, and a
`ModelSelectionDecision` runtime object with deterministic resolution and
load-time validation. This task defines the contract and resolution only; it
does not add a provider adapter, budget enforcement, or CLI rendering.

## Dependencies

* AEP-002
* AEP-012
* AEP-014
* AEP-042
* AEP-046
* AEP-052
* AEP-056
* AEP-057
* AEP-062

## Acceptance Criteria

* `ModelSelectionPolicy` is a versioned Resource with an exact-version, ordered
  `candidates` list of Model references. At least one candidate is required,
  duplicate references are rejected, and `latest` is rejected.
* A policy declares the constraints used for selection: required capabilities,
  minimum context window, maximum input and output tokens, optional maximum
  monetary cost per invocation, allowed and denied providers, and explicit
  budget-fallback behavior (`DENY` or `LOWER_PRIORITY_ONLY`). The default is
  `DENY`.
* A monetary policy uses complete declarative pricing on each eligible
  versioned Model. Reuse `spec.pricing` with its existing USD currency,
  input/output rates, `source`, and `effectiveAt`; require source and effective
  time for cost-constrained selection. Price identity is the exact Model
  reference plus its recorded pricing snapshot. No separate PriceCatalog
  Resource or live price lookup is introduced.
* The Model Resource schema supports optional capability metadata
  (`contextWindow`, `maxOutputTokens`, `structuredOutput`, `toolCalling`,
  `reasoning`) and retains existing optional `spec.pricing` metadata.
  Existing Models without these fields remain valid when no policy requires
  them.
* The Agent Resource supports optional `spec.modelSelectionRef`.
  `spec.modelRef` remains required as the declared default and must appear in
  the policy's candidate set. An Agent without `modelSelectionRef` resolves
  exactly one Model exactly as it does today.
* Resolution is deterministic. Candidates are filtered by immutable
  constraints in declared order; the first eligible candidate wins. No runtime
  score, price sort, random choice, provider availability, latency observation,
  or Agent output may reorder candidates.
* The policy author supplies priority through list order, highest first.
  `modelRef` must be present but need not be first. Non-budget constraints may
  skip ineligible candidates; budget rejection may advance only under
  `LOWER_PRIORITY_ONLY`. Determinism concerns selection from identical recorded
  inputs, not reproducibility of model output.
* Every rejected candidate records a stable reason such as
  `CAPABILITY_MISSING`, `CONTEXT_WINDOW_TOO_SMALL`, `PROVIDER_DISALLOWED`,
  `PRICE_UNAVAILABLE`, `BUDGET_INSUFFICIENT`, `MODEL_CONFIGURATION_INVALID`, or
  `DUPLICATE_CANDIDATE`.
* Higher scopes may only narrow a selection. Workflow, Task, Agent, and
  execution constraints are intersected; no lower scope can widen a hard limit
  or a provider restriction declared above it.
* Selection is computed before any ModelInvocation or provider request. When no
  candidate qualifies, resolution returns
  `MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE` with per-candidate reasons and
  dispatches no invocation.
* A `ModelSelectionDecision` runtime object records the policy reference, the
  ordered candidates, evaluated constraints, rejected candidates and reasons,
  selected Model reference, selection reason, pinned pricing identity, referenced
  budget snapshot when supplied, and creation time. It is immutable once
  terminal.
* `ResolvedAgent` records the effective selected `modelRef`, the declared
  `defaultModelRef`, `modelSelectionRef`, decision ID, and selected model
  configuration. Existing consumers that read `modelRef` continue to work.
* Monetary constraints fail closed when required price metadata is unavailable.
  Implicit zero cost, a live provider price lookup, or a provider default is
  never treated as AEP policy.
* Replay uses the recorded selection decision by default. An explicit selection
  override creates a new decision and cannot rewrite historical evidence.
* Load-time validation rejects missing or unversioned references, malformed or
  internally inconsistent metadata, duplicate candidates, and a default Model
  absent from the list. Runtime composition validates adapter support against
  its configured registry; credential-free Resource loading constructs no
  provider clients. Well-formed candidates failing effective capability,
  context, provider, or pricing constraints are recorded as ineligible at
  resolution rather than invalidating the whole list. A monetary policy with
  no candidate carrying complete pinned pricing is invalid.
* Tests cover static single-Model fallback, ordered selection, capability
  rejection, context-window rejection, provider allow and deny, missing price,
  no eligible candidate, duplicate candidate, default candidate absent from the
  policy, decision immutability, and replay reuse.
* Documentation defines the selection algorithm, scope precedence, decision
  evidence fields, and conceptual per-Agent policy examples without changing
  production Resources.

## Implementation State

The Resource loader discovers `.ai/model-selection/` policies, validates exact
references and cross-Resource invariants, and preserves candidate declaration
order. Model capability metadata and Workflow/Task/Agent selection constraint
schemas are additive. Existing USD Model pricing is reused.

`aep.model_selection` intersects scope restrictions and emits deeply immutable,
schema-validated decisions with stable rejection reasons, selected Model and
pricing snapshots, and optional budget snapshots. The Agent resolver and both
cognitive handler paths persist decisions before invocation, preserve static
selection, and dispatch the selected configuration. Live composition validates
candidate providers against its supported adapters without credential lookup
during Resource loading.

Replay collects selection dependencies, links source decisions, reuses recorded
choices by default, and creates new evidence for explicit overrides. Selected
Model or requirement drift fails closed; the runtime store preserves terminal
evidence across restart. Focused tests cover these contracts, malformed and
missing configuration, monetary bounds, scope intersection, and handler
dispatch. The production Resource bundle is unchanged. Curated KnowledgeBase
source paths already cover the updated README, architecture, task, schemas,
source, and tests; no source configuration change or derived snapshot edit is
needed.

See [Deterministic Model Selection](../architecture/model-selection.md) for
public fields, examples, precedence, and the AEP-082/AEP-083/AEP-084 boundaries.

## Out Of Scope

* The OpenRouter provider adapter (AEP-082).
* Budget reservation and enforcement wiring (AEP-083).
* Inspection CLI rendering (AEP-084).
* Automatic promotion of a selected model based on evaluation scores.
* Provider-side fallback that hides attempts from AEP accounting.

## Implementation Notes

### Authoring Candidate Priority

The following is a conceptual policy fragment, not an existing Resource:

```yaml
strategy: DECLARED_ORDER
budgetFallback: DENY
candidates:
  - {kind: Model, name: preferred-coder, version: 1.0.0}
  - {kind: Model, name: economical-coder, version: 1.0.0}
```

Each Agent can reference a different policy and order. AEP-083 chooses the
production candidates and documents why each order suits its Agent; these names
are placeholders. Quality preferences are expressed through authored order,
not a runtime quality score.

### Existing Implementation Boundaries

Extend `agent_resolver.py`, Resource discovery/reference validation, runtime
schemas, and replay persistence. Reuse `execution_budgets.py` pricing and scope
semantics. Higher-scope selection constraint fields are new contracts to define
here; existing `spec.budget` fields remain the budget configuration. Pricing
must conservatively cover the permitted endpoint and requested token classes;
unsupported pricing cannot satisfy a cost ceiling.

Provider-error-driven cross-model fallback is deferred. This series selects
before dispatch, supports explicit budget fallback, and retries only the same
selected Model under its bounded retry policy. Provider failure never silently
advances the candidate list.

Use a single explicit strategy, `DECLARED_ORDER`. Do not introduce a numeric
scoring model or a live optimization loop. Price and capability metadata are
declarative inputs so that a decision can be reproduced from Resources rather
than from provider behavior. `ModelSelectionDecision` is evidence, not a second
configuration source: the selected Model must still be the exact versioned
Resource referenced by the decision. A policy may be shared by several Agents,
but the decision remains bound to one TaskExecution attempt.

## Design References

* [Deterministic Model Selection](../architecture/model-selection.md)
* [Workflow Runtime](../architecture/workflow-runtime.md)
* [Context Builder](../architecture/context-builder.md)
* [Observability](../architecture/observability.md)
