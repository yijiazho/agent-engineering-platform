# AEP-082: Implement The OpenRouter Model Provider Adapter

**Status:** Completed

## Context

Before AEP-082, the live runtime constructed one OpenAI adapter from environment
configuration at process startup. `OpenAIModelAdapter` requires
`provider == "openai"` and speaks the OpenAI Responses API. The Model schema also
permits `anthropic`, `google`, and `local`, but these have no live adapters.
Provider-keyed dispatch was needed to execute AEP-081's selected Model through
the correct gateway.

OpenRouter exposes many upstream models through one HTTPS API. It can provide
useful per-request usage and cost data, but it also introduces routing behavior,
upstream capability differences, and provider-specific failure codes. Adding it
as a single global adapter would make the Model Resource's provider identity
ambiguous and could hide spend from AEP-062 budgets.

This task adds OpenRouter as one explicit provider behind the existing
provider-neutral ModelInvocation boundary. Model selection remains an AEP-081
control-plane decision; the adapter executes exactly the Model it is given.

## Deliverable

Implement an `OpenRouterModelAdapter`, register it behind a provider-keyed
adapter registry, and normalize OpenRouter request, response, usage, cost,
capability, and failure evidence. Add environment configuration, sample
Resources, and credential-free adapter tests.

## Dependencies

* AEP-014
* AEP-042
* AEP-046
* AEP-052
* AEP-062
* AEP-081

## Acceptance Criteria

* The Model Resource provider enum includes `openrouter`, and a provider-keyed
  adapter registry resolves the adapter from the immutable Model configuration.
  Existing OpenAI behavior and environment variables remain unchanged.
* Runtime composition no longer assumes one global model adapter. Two Agents or
  Tasks in one execution may resolve different providers and models without
  sharing provider-specific clients or state.
* OpenRouter credentials are read from `AEP_OPENROUTER_API_KEY_FILE`; the API
  base URL comes from `AEP_OPENROUTER_API_URL` and must be a clean HTTPS URL.
  Secrets never appear in Resources, runtime evidence, logs, or test output.
* The adapter sends exactly the requested Model's `spec.model` slug for one
  ModelInvocation. OpenRouter-side automatic model fallback lists are rejected
  unless a later task defines how each hidden attempt is separately evidenced
  and budgeted. Pre-dispatch budget fallback creates only the selected Model's
  invocation; rejected candidates create no invocation. Provider-error-driven
  cross-model fallback is deferred and would require a new ModelInvocation.
* OpenRouter's response is normalized into the existing ModelResponse contract:
  output, input and output token usage, optional cached or reasoning token
  details, latency, provider request or generation identity, finish reason, and
  safe provider metadata. Missing or malformed required usage fails closed.
* Cost evidence records a fidelity label: `EXACT` when OpenRouter reports the
  request cost, `CONFIGURED` when pinned Model pricing computes it from usage,
  `ESTIMATED` only for an explicitly declared estimation rule, and
  `UNAVAILABLE` when no reliable value exists. Unavailable cost is never
  persisted or displayed as zero.
* The requested structured-output schema is validated before dispatch, and
  returned output is validated against that schema after the response.
  A model that does not support the required structured-output contract fails
  with a stable terminal configuration error and is never silently downgraded.
* Provider failures map to stable classifications: authentication and
  authorization are permanent; insufficient credit is a permanent
  `provider_credit_exhausted` condition, not a retry; rate limiting is
  recoverable and honors `Retry-After`; transient server failures are bounded
  and recoverable; invalid request, context-length, schema, and unknown-model
  failures are permanent.
* Timeout, retry, and output-token bounds come from the immutable Model
  Resource. The adapter does not add a second retry loop or exceed
  `retryPolicy`. Existing ModelInvocation pair claims prevent ambiguous replay
  after restart.
* Extend the existing per-model and quota coordinator isolation so admission
  is keyed by gateway provider, API endpoint, upstream model, and configured
  quota. Safe OpenRouter rate-limit
  headers and reset hints are persisted without raw bodies.
* Tests cover a successful structured response, normalized usage, cached or
  reasoning token fields when present, exact and configured and unavailable
  cost, insufficient credit, rate limiting with and without `Retry-After`,
  transient server failure, schema rejection, unsupported model, timeout,
  retry bounds, adapter registry selection, routing-field enforcement,
  single-endpoint restrictions, missing actual identity, rejection of model
  fallback lists, and credential redaction.
* Documentation describes OpenRouter configuration, credential handling,
  supported request parameters, cost fidelity, failure mapping, and a sample
  Model Resource. The sample uses a placeholder credential reference only.

## Out Of Scope

* The model selection policy and candidate ordering (AEP-081).
* Budget reservation, per-candidate preflight, and blocked reasons (AEP-083).
* Inspection CLI rendering (AEP-084).
* Automatic discovery of OpenRouter models or live price synchronization.
* Provider-side fallback that consumes budget without a recorded AEP attempt.

## Implementation State

`aep.model_providers` provides immutable provider-keyed dispatch and composes
separate OpenAI/OpenRouter clients from the referenced Agent/Model graph.
`aep.model_provider_runtime` shares one bounded Responses transport, retry loop,
and quota-admission implementation while preserving existing OpenAI public
interfaces, environment settings, and durable quota checkpoint names.

`OpenRouterModelAdapter` requires a typed single inference endpoint and declared
structured-output support. It validates schema before dispatch and output after
response, disables hidden routing, normalizes actual identities, usage, optional
cached/reasoning details, USD cost fidelity, and stable failures. Safe rate-limit
evidence includes numeric and HTTP-date retry hints. Cost fidelity persists even
without an execution budget, with unavailable cost omitted rather than zeroed.
Valid accounting on a completed response survives output-validation failure via
`ModelInvocationError.completed_response`; failed invocations retain usage and
cost while earlier unknown retry attempts remain conservatively reserved.
Compatible replay adapters retain shared quota coordinators when the original
registry is restored. Empty capability mappings normalize consistently on the
static Model path.

Credential-free tests cover request enforcement, identities, costs, failure
mapping, production-Agent schema projection with full local validation,
retry/deadline bounds, quota isolation, two provider invocations in one
workflow, pair-claim reuse, deployment guards, and credential redaction. The
sample Model and self-hosting configuration are documented in
[OpenRouter operations](../operations/openrouter-model-provider.md). Production
`.ai/` Resources were unchanged by AEP-082; AEP-083 adds per-Agent production
policies. The self-hosting Compose file now includes the required OpenRouter
secret directly; no overlay is needed. Existing curated KnowledgeBase source paths
cover the maintained README, architecture, task, schemas, source, and tests;
no derived knowledge snapshot is hand-edited. No live OpenRouter call is claimed.

## Implementation Notes

### OpenRouter API And Routing Contract

Use OpenRouter's Responses API (`POST /api/v1/responses`), matching the existing
AEP Responses request shape. OpenRouter also supports Chat Completions; this
task does not implement both endpoints. `AEP_OPENROUTER_API_URL` is the API base
URL, defaulting to `https://openrouter.ai/api/v1`; append `/responses` exactly
once. Authenticate with the secret file's value as a Bearer token.

Send one `model` slug, assembled input, `text.format` with strict `json_schema`,
and budget-clamped `max_output_tokens`. Reject `models` fallback arrays,
automatic model routers, floating/latest aliases, and substitution settings.
Do not forward arbitrary Model parameters over adapter-owned model, routing,
schema, or output-limit fields.

Distinguish three identities: AEP `spec.provider: openrouter` names the gateway;
`spec.model` names the requested upstream model; OpenRouter's request `provider`
object controls the inference endpoint serving it. AEP's candidate list is never
sent as OpenRouter's `models` list or `provider.order`.

For this initial integration, add typed Model routing configuration for
OpenRouter and require exactly one approved inference endpoint for each
OpenRouter-backed Model. Translate it to `provider.only: [<endpoint-slug>]`,
`allow_fallbacks: false`, and `require_parameters: true`. Use an exact endpoint
slug when the provider exposes variants. Reject multi-endpoint routing,
provider sorting, and conflicting routing parameters. Broader provider routing
and hidden failover are deferred until attempt evidence and pricing can safely
account for them. Endpoint support can change; capability metadata does not
replace request-level parameter enforcement or response validation.

Persist requested model slug, returned model identity, reported inference
provider identity when available, and request/generation ID. Missing actual
identity is explicitly unavailable; never infer it from the requested endpoint.
A versioned AEP Model pins configuration, not the upstream provider's weights.

Preserve the current retry boundary: one ModelInvocation may contain multiple
same-model provider attempts under one bounded adapter loop. Persist attempt
metadata and report `attemptCount` to the budget reconciler. Do not layer SDK
retries underneath it. Cross-model fallback after provider errors is deferred.

The existing `ModelResponse.cost_source` supports all four fidelity labels.
Reuse it and AEP-062 reconciliation. Pinned pricing is needed before monetary
admission even when exact provider cost is available only after completion.
Normalize reported cost only when its currency and meaning are known;
otherwise retain `UNAVAILABLE` or use the documented configured calculation.

Preserve the provider-neutral `ModelAdapter` boundary. OpenRouter request
translation belongs inside the adapter, and runtime evidence must retain both
the requested AEP Model reference and the upstream provider model identity.
Use a scripted transport for all deterministic tests; live credentials are not
required for the suite. Do not import OpenRouter SDK behavior into the
scheduler or budget layer.

## Design References

* [Workflow Runtime](../architecture/workflow-runtime.md)
* [Observability](../architecture/observability.md)
* [Tool Platform](../architecture/tool-platform.md)
* [OpenRouter Provider Routing](https://openrouter.ai/docs/guides/routing/provider-selection)
* [OpenRouter Model Fallbacks](https://openrouter.ai/docs/guides/routing/model-fallbacks)
* [OpenRouter Structured Outputs](https://openrouter.ai/docs/guides/features/structured-outputs)
* [OpenRouter Responses API](https://openrouter.ai/docs/api/api-reference/responses/create-a-response)
* [OpenRouter Errors](https://openrouter.ai/docs/api_reference/errors-and-debugging)

OpenRouter API references reviewed on 2026-11-28. Routing and endpoint behavior
must be covered by scripted tests, not assumed from OpenAI API compatibility.
