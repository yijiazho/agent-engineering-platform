# OpenRouter Model Provider Operations

AEP dispatches each immutable Model configuration through a provider-keyed
`ModelAdapterRegistry`. OpenAI and OpenRouter have separate clients, secrets,
and quota state. Different Agents in one WorkflowExecution can use different
providers. The production `.ai/` bundle uses per-Agent policies and explicit budgets; see
[selection and budgets](../architecture/model-selection-budgets.md). It includes
dated Model snapshots and pinned pricing.

## Credentials And Configuration

| Setting | Meaning |
| --- | --- |
| `AEP_OPENROUTER_API_KEY_FILE` | Nonempty UTF-8 secret file mounted in the execution process |
| `AEP_OPENROUTER_API_URL` | Clean HTTPS API base; default `https://openrouter.ai/api/v1` |
| `AEP_STATE_ROOT` | Durable quota checkpoint root |
| `AEP_MODEL_WORKER_REPLICAS` | Must be `1` for current quota coordination |

The adapter appends `/responses` exactly once. URLs containing user information,
queries, fragments, whitespace, invalid ports, or an existing `/responses`
suffix are rejected. Authorization uses the file's value as a Bearer token.
Secrets stay outside Resources, evidence, readiness output, and error bodies.
The shared transport never follows redirects and bounds the whole HTTP exchange,
including response reads, by the remaining Model timeout.

Live composition discovers providers from Agent defaults or selection-policy
candidates and requires only their credentials. Credential-free Resource loading
and endpoint verification do not construct clients or read secret files.
OpenAI environment variables and the existing OpenAI quota checkpoint naming
remain compatible. Model providers are not Tools.

## Model Resource

See the [illustrative Model fixture](../../fixtures/resources/valid/openrouter-model.json):

```yaml
apiVersion: aep.dev/v1alpha1
kind: Model
metadata: {name: openrouter-structured-example, version: 1.0.0}
spec:
  provider: openrouter
  model: openai/gpt-4o-2024-08-06
  providerRouting: {endpoint: openai}
  capabilities: {structuredOutput: true}
  tokenLimit: 4096
  timeoutMs: 120000
  retryPolicy: {maxAttempts: 1, backoffMs: 1000}
  rateLimitPolicy: {requestsPerMinute: 2, tokensPerMinute: 80000}
```

The model and endpoint are examples, not a claim of current availability or
pricing. Verify the intended endpoint and structured-output support before
authoring an operational Model version. Add pinned USD `pricing` with input and
output rates per million tokens, `source`, and `effectiveAt` when configured
cost calculation or monetary admission is required. The sample deliberately
omits prices and credentials; its only credential reference is the environment
variable name in its description. Do not invent zero prices for missing data.

## Request And Routing Contract

The adapter uses `POST /api/v1/responses`, with one exact `model` slug, assembled
input and instructions, strict `text.format: json_schema`, and the effective
`max_output_tokens` when configured or budget-clamped. Supported optional Model
parameters are `temperature` and `top_p`. Other parameters are rejected before
quota admission, including attempts to override model, schema, output limits,
streaming, plugins, or provider routing.

`spec.provider: openrouter` names the gateway. `spec.model` names the upstream
model. `spec.providerRouting.endpoint` names one approved inference endpoint.
It translates to:

```json
{
  "provider": {
    "only": ["openai"],
    "allow_fallbacks": false,
    "require_parameters": true
  }
}
```

Use an exact endpoint slug when the provider exposes variants. Multi-endpoint
lists, model fallback arrays, automatic routers, `:floor`/`:nitro` variants,
and floating/latest aliases are rejected. AEP candidate order stays in AEP;
it is never sent as OpenRouter's `models` array or `provider.order`.

An OpenRouter Model must declare `capabilities.structuredOutput: true` for
dispatch. AEP applies its recursive strict-schema structural audit before
dispatch, sends the complete schema without silently removing constraints,
and validates returned JSON against the requested schema. Unsupported endpoints
or schema contracts fail permanently rather than downgrading to free text.

## Usage, Identity, And Cost Evidence

Input and output usage must be nonnegative integers. Missing or malformed usage
fails closed. Optional cached-input and reasoning-output counts appear in safe
`providerMetadata.cachedInputTokens` and `reasoningOutputTokens`; malformed
details are rejected too. They are subsets, not additional billable token totals.

Evidence retains the requested model, configured inference endpoint, returned
model, reported inference provider when available, hashed request/generation
identity, finish reason, latency, and attempt history. OpenRouter's selected
endpoint metadata can provide actual provider identity; raw routing summaries
and debug bodies are discarded. Missing actual identity is `UNAVAILABLE`, never
inferred from the request. A reported model mismatch is recorded as divergence.
A versioned Model pins AEP configuration, not the upstream model's weights.

| Fidelity | Cost source |
| --- | --- |
| `EXACT` | OpenRouter's finite, nonnegative per-request `usage.cost` in USD |
| `CONFIGURED` | Actual usage multiplied by complete pinned Model USD pricing |
| `ESTIMATED` | Reserved for an explicitly declared estimation rule; this adapter has none |
| `UNAVAILABLE` | Neither reliable provider cost nor complete configured pricing exists |

`ModelResponse.cost_source` and persisted `costSource` carry the label.
Unavailable cost is omitted, not persisted as zero. Malformed reported costs
fail closed instead of falling back to configured rates. Known zero provider
cost remains an explicit `EXACT` zero. A reported different model cannot borrow
the requested Model's configured prices; without exact cost it remains
unavailable. Cached and reasoning usage use the pinned total-token rates
conservatively; operators must declare rates covering the
endpoint and token classes. AEP-062 reconciles returned usage and cost with the
existing ledger. Exact cost available after completion cannot replace pinned
pricing needed for pre-dispatch monetary admission.

## Failure And Retry Behavior

| Condition | Classification / stable code |
| --- | --- |
| Authentication / authorization | Permanent `authentication` / `authorization` |
| Insufficient credit (HTTP 402) | Permanent `provider_credit_exhausted`, never retried |
| Explicitly typed temporary in-flight spending pressure | Recoverable `rate_limit` with safe `limitSource` evidence |
| Rate limiting | Recoverable `rate_limit`; honors numeric and HTTP-date `Retry-After` |
| Transient server or transport failure | Recoverable `provider_unavailable` |
| Timeout | Recoverable `timeout` within the remaining deadline |
| Invalid request / context overflow / unknown model | Permanent `invalid_request` / `context_length` / `unsupported_model` |
| Unsupported or invalid structured schema | Permanent `unsupported_structured_output` / `invalid_response_schema` |
| Malformed usage/cost/output | Permanent normalized validation code |

The adapter also classifies errors embedded in HTTP 200 Responses bodies using
OpenRouter's typed error information. Provider messages, error metadata, prompts,
and raw bodies never enter normalized diagnostics.
The documented `error.metadata.limit_source: openrouter_in_flight_budget`
identifies temporary spending admission pressure even on HTTP 402; it is not
insufficient credit. Only this exact marker permits the normal bounded throttle
retry path. A `Retry-After` header alone never makes a credit-exhaustion error
retryable.

One bounded retry loop serves both gateway adapters. Same-model attempts remain
within one ModelInvocation and are reported through `attemptCount` and the
ordered attempt history. Retry and output limits retain AEP-062's budget clamps.
No SDK adds a second loop. AEP's invocation pair claims prevent duplicate
dispatch on recovery. A retry that cannot fit the remaining timeout is deferred
with a safe retry-eligibility timestamp.

Quota admission is isolated by gateway, API base, model, inference endpoint, and
configured request/token capacities, under a credential-scoped durable root.
Normalized rate-limit counts, reset hints, and retry delays are persisted;
arbitrary headers are not. Current coordination still requires one worker.

## Self-Hosting Configuration

The single self-hosting `compose.yaml` includes the OpenRouter secret required
by the repository Agent policies and retains the OpenAI mount. Populate the
settings in `.env`, including `AEP_OPENROUTER_API_KEY_FILE`, and use:

```sh
docker compose --env-file deploy/self-hosting/.env -f deploy/self-hosting/compose.yaml config --quiet
```

The Compose file mounts the OpenRouter secret only into Workflow Runtime and
Agent Resolver. OpenAI secret requirements remain. Deployments previously started
with an overlay should now use only `compose.yaml` and recreate containers with
`up -d`; `restart` does not update environment variables or secret mounts.
Provider selection changes only when reviewed, version-bumped Agent/Model
Resources reference OpenRouter. Complete the existing
[self-hosting gates](self-hosting-dogfood.md) before accepting live work.

Credential-free verification:

```sh
python -m pytest tests/test_openrouter_model_provider.py tests/test_openai_model_provider.py tests/test_model_invocation.py tests/test_agent_invocation.py
```

The tests use scripted transports. A live OpenRouter call is not required or
claimed by this implementation.

## Replay And Failed-Output Accounting

Replay composition reuses a provider adapter when its credentials, API base,
and durable quota root match the original runtime. A replacement transport
shares the same coordinator pool and lock. Model, inference-endpoint, and quota
keys still isolate individual scopes. Restoring the original registry therefore
retains replay reservations and `Retry-After` throttles; changed credentials,
API bases, or state roots do not borrow that state.

A completed response can have valid billing evidence and invalid cognitive
output. Terminal incomplete responses caused by `max_output_tokens` or
`content_filter` also retain valid billing evidence while rejecting their output.
`ModelInvocationError.completed_response` carries the independently
validated usage, cost, and safe metadata through this failure path. The
invocation remains failed, invalid output is not published, and accounting is
persisted and reconciled rather than reclassified as unavailable. Earlier retry
attempts without reliable usage remain reserved and can still block monetary
work. Correct accounting for the final response never clears those unknowns.

## API References

Reviewed on 2026-11-28:

* [Responses API](https://openrouter.ai/docs/api/api-reference/responses/create-a-response)
* [Provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)
* [Structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs)
* [Errors and debugging](https://openrouter.ai/docs/api_reference/errors-and-debugging)

## Structured Output Schema Projection

OpenAI and OpenRouter share one projection of the strict output schema.
AEP-only constraints (`uniqueItems`, `minLength`, and `maxLength`) are removed
from the provider request, including nested schemas. The immutable Agent schema
is retained and the full constraints are enforced on returned output. This
prevents provider HTTP 400 schema rejections while preserving local acceptance
checks. Production Agent schemas are covered by offline request-encoding tests.
