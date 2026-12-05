# Deterministic Model Selection

AEP-081 adds opt-in selection before ModelInvocation creation. Agents without
`spec.modelSelectionRef` continue resolving their required `spec.modelRef`
directly. Production Agents declare individual policies and share the
[execution budget admission contract](model-selection-budgets.md).

## Configuration And Priority

`ModelSelectionPolicy` is a versioned Resource discovered under
`.ai/model-selection/`. The configuration author orders exact-version Model
references from highest to lowest priority. The first eligible candidate wins;
price, latency, availability, and model output never reorder the list. The
Agent's default `modelRef` must appear in the list but need not come first.

This conceptual policy illustrates a Code Generator preference, using placeholder
Model names rather than prescribing production models:

```yaml
apiVersion: aep.dev/v1alpha1
kind: ModelSelectionPolicy
metadata: {name: code-generation, version: 1.0.0}
spec:
  strategy: DECLARED_ORDER
  candidates:
    - {kind: Model, name: preferred-coder, version: 1.0.0}
    - {kind: Model, name: economical-coder, version: 1.0.0}
  constraints:
    requiredCapabilities: [structuredOutput, reasoning]
    minContextWindow: 32000
    maxInputTokens: 16000
    maxOutputTokens: 8000
    allowedProviders: [openai]
  budgetFallback: DENY
```

The Issue Analyzer might prefer an economical model first; the Planner might
require reasoning; the Code Generator might prefer a larger context window;
the PR Writer might use a short output allowance. Express each preference in a
separate versioned policy with a reviewed candidate order. Quality preferences
are authored priorities, not runtime scores.

## Constraints And Eligibility

Models may declare `spec.capabilities`: positive `contextWindow` and
`maxOutputTokens`, plus boolean `structuredOutput`, `toolCalling`, and
`reasoning`. Missing metadata cannot satisfy an explicit requirement. Legacy
Models remain valid where no requirement needs that metadata. A declared output
capability cannot exceed context capacity, and `tokenLimit` cannot exceed the
declared output capability.

Policy `spec.constraints`, Workflow/Task/Agent
`spec.modelSelectionConstraints`, and optional
`WorkflowExecution.modelSelectionConstraints` are intersected. Required
capabilities and denied providers are unions; allowed provider sets are
intersected; context minima take the maximum; input/output/cost maxima take the
minimum. An empty provider allowlist allows no provider. Lower scopes cannot
widen effective constraints, even if their declarations contain larger limits.

The resolver evaluates candidates in list order using the effective constraints:

1. Check provider restrictions and required capabilities.
2. Check the context minimum and, when context capacity is known, the supplied
   input requirement plus candidate output allowance.
3. Check input and output maxima and Model output limits.
4. Check pinned pricing and the per-invocation cost ceiling when required.

`resolve_agent` accepts optional `input_tokens` and `output_tokens`. Cognitive
Task handlers supply the ContextPackage's recorded token estimate (`tokenCount`)
as the input requirement; this is not a provider tokenizer measurement. Output
defaults to the Model's `tokenLimit`, then the effective selection
`maxOutputTokens`, then the declared output capability. A requested allowance exceeding
an explicit Model or selection maximum rejects that candidate. When selection
supplies an output cap for a Model without `tokenLimit`, the resolved
configuration carries that cap through dispatch. AEP-083 separately handles
remaining-budget clamping and candidate admission.

Monetary selection reuses Model `spec.pricing`: USD input/output rates per
million tokens with nonempty `source` and RFC3339 `effectiveAt`. Rates must
conservatively cover the requested token classes and endpoint. Selection uses
fixed-point decimal arithmetic, including the configured same-model retry
attempt allowance; no live catalog is consulted. Input must be
supplied or bounded by `maxInputTokens`, and output must be bounded. Missing
pricing or token bounds rejects the candidate rather than assuming zero cost.
The exact Model reference and pricing snapshot identify the price source; no
PriceCatalog Resource is introduced.

## Evidence And Failure Semantics

`model_selection.select_model` returns an immutable `ModelSelectionDecision`.
The resolver persists it through the caller's RuntimeObjectStore before any
ModelInvocation exists. Standalone callers may inspect the detached decision
without a store. A successful ResolvedAgent retains the selected `modelRef`,
declared `defaultModelRef`, `modelSelectionRef`, `modelSelectionDecisionId`, and
selected effective model configuration. Existing consumers keep using `modelRef`.
Empty optional capability mappings are omitted from the effective configuration,
consistently with `ModelConfiguration.as_record()`; they do not invalidate a
legacy static Model. The declared Resource snapshot is preserved unchanged.

Decisions record ordered candidates, scope constraints, effective constraints,
input/output requirements, first rejection reason per evaluated candidate,
selected Model snapshot, pricing identity, optional supplied budget snapshot,
creation/completion times, and terminal status. Candidates after the winner are
not evaluated and are not reported as rejected. Unknown token requirements and
unavailable pricing are null, not invented zero values. Deterministic decision
IDs make identical requests idempotent; the runtime store preserves terminal
immutability across restarts.

| Reason | Meaning |
| --- | --- |
| `CAPABILITY_MISSING` | Required capability is missing or false |
| `CONTEXT_WINDOW_TOO_SMALL` | Required context exceeds declared capacity or required capacity is unknown |
| `PROVIDER_DISALLOWED` | Provider violates an allowlist or denylist |
| `PRICE_UNAVAILABLE` | Complete pinned pricing or bounded token requirements are missing |
| `INPUT_TOKEN_LIMIT_EXCEEDED` | Input requirement exceeds the effective maximum |
| `OUTPUT_TOKEN_LIMIT_EXCEEDED` | Output allowance exceeds a Model or selection limit |
| `COST_LIMIT_EXCEEDED` | Pinned rates price the allowance above the invocation ceiling |

No eligible candidate creates a `FAILED` decision with
`MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE`; the resolver raises a structured
AgentResolutionError containing that decision and dispatches no invocation.
Malformed Resources, duplicate candidates, missing/default references, and
contradictory capability metadata fail configuration validation. A monetary
policy without any completely priced candidate also fails load-time validation.
Well-formed but ineligible candidates remain valid policy entries.

Composition validates all candidates reachable from Agents against configured
adapter providers without constructing clients during Resource loading. The
live composition supports `openai` and `openrouter` through a provider-keyed
adapter registry. OpenRouter Models declare one inference endpoint with hidden
fallback disabled; see [OpenRouter operations](../operations/openrouter-model-provider.md).

## Replay And Inspection

Execution replay collects policy and candidate versions from selection
provenance and links each Task to its latest source decision. By default the
resolver copies the recorded choice into a new immutable decision with
`REPLAY_REUSED` and `sourceDecisionId`, rather than rerunning ordering. It rejects
changed constraints, input/output requirements, or selected Model snapshots
without an explicit override. Agent, Model, and ModelSelectionPolicy overrides
trigger fresh selection with source lineage; historical evidence is untouched.

Resume uses the same durable decision for identical selection inputs. Replay
starts a new budget ledger under AEP-062. Selection reuse does not bypass later
budget admission or authorize duplicate provider dispatch.

`budgetFallback` defaults to `DENY`; `LOWER_PRIORITY_ONLY` explicitly permits
budget downgrade. AEP-083 links candidate fit and reservations atomically; see
[selection and budgets](model-selection-budgets.md). Provider-error cross-model fallback
and hidden provider failover are deferred. AEP-084 exposes persisted selection, budget, identity, and reconciliation evidence
in the existing inspection CLI; see [model selection inspection](../operations/model-selection-inspection.md).

See [Workflow Runtime](workflow-runtime.md),
[AEP-081](../tasks/AEP-081-define-deterministic-model-selection-contract.md), and
the deterministic [policy fixture](../../fixtures/resources/valid/model-selection-policy.json)
and [decision fixture](../../fixtures/runtime/valid/modelselectiondecision.json).
