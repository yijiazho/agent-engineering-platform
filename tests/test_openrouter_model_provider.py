from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import traceback

import pytest

from aep.model_invocation import ModelConfiguration, ModelInvocationError, ModelRequest
from aep.model_providers import ModelAdapterRegistry, model_adapter_registry_from_environment, required_model_providers
from aep.model_provider_runtime import ModelProviderConfigurationError, ProviderHttpResponse
from aep.openai_model_provider import OpenAIModelAdapter, OpenAIProviderConfig
from aep.openrouter_model_provider import (
    OpenRouterModelAdapter, OpenRouterProviderConfig,
    openrouter_model_adapter_from_environment, verify_openrouter_model_provider_environment,
)
from aep.resource_loader import ResourceCollection, ResourceRef, ResourceLoader, ResourceValidationError
from test_openai_model_provider import ScriptedTransport, model_request as openai_request, success as openai_success
from test_model_selection import resources, write_bundle, PREFERRED


KEY = "sk-or-test-credential"
SLUG = "openai/gpt-4o-2024-08-06"
PRICE = {"currency": "USD", "inputPerMillionTokens": 2, "outputPerMillionTokens": 10,
         "source": "reviewed-fixture-prices", "effectiveAt": "2026-11-28T00:00:00Z"}


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def wall(self):
        return datetime(2026, 11, 28, tzinfo=timezone.utc) + timedelta(seconds=self.now)


def request(**changes):
    original = openai_request()
    values = {"model_ref": {"kind": "Model", "name": "router-model", "version": "1.0.0"},
        "provider": "openrouter", "model": SLUG, "timeout_ms": 10000, "token_limit": 100,
        "provider_routing": {"endpoint": "openai"}, "capabilities": {"structuredOutput": True}}
    values.update(changes)
    return replace(original, configuration=ModelConfiguration(**values))


def response(status=200, document=None, headers=None):
    if document is None:
        document = {"id": "gen-example", "model": SLUG, "status": "completed",
            "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30, "cost": 0.00014,
                "input_tokens_details": {"cached_tokens": 4}, "output_tokens_details": {"reasoning_tokens": 3}},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"answer":42}'}]}],
            "openrouter_metadata": {"attempt": 1, "endpoints": {"available": [
                {"provider": "OpenAI", "model": SLUG, "selected": True}]}}}
    return ProviderHttpResponse(status, headers or {}, json.dumps(document).encode())


def document():
    return json.loads(response().body)


def adapter(outcomes, *, clock=None, **options):
    clock = clock or Clock()
    transport = ScriptedTransport(outcomes)
    value = OpenRouterModelAdapter(OpenRouterProviderConfig(KEY), transport=transport,
        monotonic_clock=clock.monotonic, sleeper=clock.sleep, wall_clock=clock.wall,
        wall_time=lambda: clock.wall().timestamp(), jitter=lambda: 0, **options)
    return value, transport, clock


def test_structured_request_has_one_exact_model_endpoint_and_enforced_bounds():
    model, transport, _ = adapter([response()])
    result = model.invoke(request())
    sent = transport.requests[0]
    assert sent["url"] == "https://openrouter.ai/api/v1/responses"
    assert sent["headers"]["Authorization"] == f"Bearer {KEY}"
    payload = json.loads(sent["body"])
    assert payload["model"] == SLUG
    assert payload["max_output_tokens"] == 100
    assert payload["provider"] == {"only": ["openai"], "allow_fallbacks": False, "require_parameters": True}
    assert payload["text"]["format"]["schema"] == request().input["outputSchema"]
    assert payload["text"]["format"]["strict"] is True
    assert "models" not in payload
    assert result.output == {"answer": 42}
    assert result.usage.as_record() == {"input": 20, "output": 10}
    assert result.provider_metadata["cachedInputTokens"] == 4
    assert result.provider_metadata["reasoningOutputTokens"] == 3
    assert result.provider_metadata["inferenceProvider"] == "OpenAI"
    assert result.provider_metadata["requestedInferenceEndpoint"] == "openai"
    assert result.provider_metadata["requestId"] == "redacted:sha256:" + sha256(b"gen-example").hexdigest()
    assert result.cost == 0.00014 and result.cost_source == "EXACT"


def test_success_also_preserves_only_safe_rate_limit_headers():
    model, _, _ = adapter([response(headers={"x-ratelimit-remaining-requests": "3",
        "x-ratelimit-reset-tokens": "2s", "Authorization": KEY})])
    metadata = model.invoke(request()).provider_metadata
    assert metadata["remainingRequests"] == 3 and metadata["resetTokensMs"] == 2000
    assert KEY not in json.dumps(dict(metadata))


@pytest.mark.parametrize("exact,pricing,expected,fidelity", [
    (0.0, {}, 0.0, "EXACT"), (None, PRICE, 0.00014, "CONFIGURED"),
    (None, {}, None, "UNAVAILABLE"), (None, {"currency": "USD"}, None, "UNAVAILABLE"),
])
def test_cost_fidelity_and_unavailable_cost_are_preserved(exact, pricing, expected, fidelity):
    body = document()
    body["usage"]["cost"] = exact
    model, _, _ = adapter([response(document=body)])
    result = model.invoke(request(pricing=pricing))
    assert result.cost == expected and result.cost_source == fidelity


@pytest.mark.parametrize("key,value", [
    ("input_tokens", None), ("input_tokens", True), ("output_tokens", -1), ("output_tokens", 1.5),
    ("total_tokens", 0), ("input_tokens_details", {"cached_tokens": 100}),
    ("output_tokens_details", {"reasoning_tokens": "3"}),
])
def test_malformed_usage_fails_closed(key, value):
    body = document()
    body["usage"][key] = value
    model, transport, _ = adapter([response(document=body)])
    with pytest.raises(ModelInvocationError) as caught:
        model.invoke(request(retry_policy={"maxAttempts": 3}))
    assert caught.value.code == "malformed_usage"
    assert not caught.value.recoverable and len(transport.requests) == 1


@pytest.mark.parametrize("cost", [-1, True, "0.1", float("inf"), float("nan")])
def test_malformed_exact_cost_never_falls_back_to_zero_or_configured_price(cost):
    body = document()
    body["usage"]["cost"] = cost
    model, _, _ = adapter([response(document=body)])
    with pytest.raises(ModelInvocationError, match="malformed_cost"):
        model.invoke(request(pricing=PRICE))


@pytest.mark.parametrize("status,kind,code,recoverable", [
    (401, None, "authentication", False), (403, None, "authorization", False),
    (402, None, "provider_credit_exhausted", False), (429, None, "rate_limit", True),
    (503, None, "provider_unavailable", True), (400, "context_length_exceeded", "context_length", False),
    (400, "invalid_response_format", "invalid_response_schema", False),
    (404, None, "unsupported_model", False), (422, None, "invalid_request", False),
    (200, "authentication", "authentication", False), (200, "rate_limit_exceeded", "rate_limit", True),
])
def test_provider_failures_are_classified_without_raw_body(status, kind, code, recoverable):
    body = {"error": {"code": "server_error", "message": KEY, "metadata": {"raw": KEY}}}
    if kind:
        body["error_type"] = kind
    model, transport, _ = adapter([response(status, body)])
    with pytest.raises(ModelInvocationError) as caught:
        model.invoke(request())
    assert caught.value.code == code and caught.value.recoverable is recoverable
    assert caught.value.provider_metadata["attemptCount"] == 1
    assert KEY not in json.dumps(dict(caught.value.provider_metadata))
    assert len(transport.requests) == 1


@pytest.mark.parametrize("retry_after", [None, "2", "Sat, 28 Nov 2026 00:00:02 GMT"])
def test_bounded_retries_honor_retry_after_and_normalize_headers(retry_after):
    headers = {"x-ratelimit-remaining-requests": "0", "Authorization": KEY, "x-ratelimit-reset-tokens": "1s"}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    model, transport, clock = adapter([response(429, {"error": {"code": 429}}, headers), response()])
    result = model.invoke(request(retry_policy={"maxAttempts": 2, "backoffMs": 100}))
    assert len(transport.requests) == 2
    assert result.provider_metadata["attemptCount"] == 2
    first = result.provider_metadata["attempts"][0]
    assert first["retryAfterReceived"] is (retry_after is not None)
    assert first["remainingRequests"] == 0
    assert clock.now >= (2 if retry_after is not None else 1)
    assert KEY not in json.dumps(dict(result.provider_metadata))


def test_insufficient_credit_is_never_retried_even_with_retry_after():
    model, transport, _ = adapter([response(402, {"error": {"code": 402}}, {"Retry-After": "1"})])
    with pytest.raises(ModelInvocationError, match="provider_credit_exhausted"):
        model.invoke(request(retry_policy={"maxAttempts": 4}))
    assert len(transport.requests) == 1


def test_explicit_temporary_inflight_budget_pressure_is_not_credit_exhaustion():
    body = {"error": {"code": 402, "message": KEY,
        "metadata": {"limit_source": "openrouter_in_flight_budget", "raw": KEY}}}
    model, transport, clock = adapter([response(402, body, {"Retry-After": "2"}), response()])
    result = model.invoke(request(retry_policy={"maxAttempts": 2}))
    assert len(transport.requests) == 2 and clock.now >= 2
    assert result.provider_metadata["attempts"][0]["code"] == "rate_limit"
    assert result.provider_metadata["attempts"][0]["limitSource"] == "openrouter_in_flight_budget"
    assert KEY not in json.dumps(dict(result.provider_metadata))


def test_transport_timeout_and_transient_server_failures_obey_retry_limit():
    model, transport, _ = adapter([TimeoutError(KEY), response(503, {}), response()])
    with pytest.raises(ModelInvocationError) as caught:
        model.invoke(request(retry_policy={"maxAttempts": 2, "backoffMs": 10}))
    assert caught.value.code == "provider_unavailable"
    assert caught.value.provider_metadata["attemptCount"] == 2
    assert len(transport.requests) == 2


def test_retry_beyond_deadline_defers_without_second_request():
    model, transport, _ = adapter([response(429, {}, {"Retry-After": "60"})])
    with pytest.raises(ModelInvocationError) as caught:
        model.invoke(request(timeout_ms=100, retry_policy={"maxAttempts": 2}))
    assert caught.value.code == "rate_limit_deferred"
    assert caught.value.provider_metadata["attemptCount"] == 1
    assert len(transport.requests) == 1


@pytest.mark.parametrize("changes,code", [
    ({"provider_routing": {"only": ["openai", "other"]}}, "invalid_configuration"),
    ({"provider_routing": {}}, "invalid_configuration"),
    ({"provider_routing": {"endpoint": "openai", "allow_fallbacks": True}}, "invalid_configuration"),
    ({"model": "openrouter/auto"}, "invalid_configuration"),
    ({"model": "openai/gpt-latest"}, "invalid_configuration"),
    ({"model": "openai/gpt-4o:floor"}, "invalid_configuration"),
    ({"parameters": {"models": "other"}}, "invalid_configuration"),
    ({"parameters": {"provider": "other"}}, "invalid_configuration"),
    ({"parameters": {"max_output_tokens": 99999}}, "invalid_configuration"),
    ({"parameters": {"plugins": "auto-router"}}, "invalid_configuration"),
    ({"timeout_ms": None}, "invalid_configuration"),
    ({"capabilities": {"structuredOutput": False}}, "unsupported_structured_output"),
])
def test_invalid_routing_or_capabilities_never_dispatch(changes, code):
    model, transport, _ = adapter([])
    with pytest.raises(ModelInvocationError) as caught:
        model.invoke(request(**changes))
    assert caught.value.code == code
    assert caught.value.provider_metadata["attemptCount"] == 0
    assert not transport.requests


def test_schema_is_validated_before_dispatch_and_output_after_response():
    model, transport, _ = adapter([])
    bad = replace(request(), input={**request().input, "outputSchema": {"type": "object"}})
    with pytest.raises(ModelInvocationError, match="invalid_response_schema"):
        model.invoke(bad)
    assert not transport.requests
    body = document()
    body["output"][0]["content"][0]["text"] = '{"answer":"wrong type"}'
    model, _, _ = adapter([response(document=body)])
    with pytest.raises(ModelInvocationError, match="invalid_structured_output"):
        model.invoke(request())


def test_missing_actual_identity_is_unavailable_and_divergence_is_evidence():
    body = document()
    body.pop("model")
    body.pop("openrouter_metadata")
    model, _, _ = adapter([response(document=body)])
    result = model.invoke(request())
    assert result.provider_metadata["providerModel"] is None
    assert result.provider_metadata["inferenceProvider"] is None
    assert result.provider_metadata["modelIdentityStatus"] == "UNAVAILABLE"
    body["model"] = "other/model-version"
    model, _, _ = adapter([response(document=body)])
    assert model.invoke(request()).provider_metadata["modelDivergence"] is True


def test_reported_native_model_identity_is_retained_without_borrowing_wrong_prices():
    body = document()
    body["model"] = "different-native-model-version"
    body["usage"].pop("cost")
    model, _, _ = adapter([response(document=body)])
    result = model.invoke(request(pricing=PRICE))
    assert result.provider_metadata["providerModel"] == "different-native-model-version"
    assert result.provider_metadata["modelDivergence"] is True
    assert result.cost is None and result.cost_source == "UNAVAILABLE"


def test_gateway_registry_dispatches_two_providers_without_sharing_transports():
    router, rt, _ = adapter([response()])
    ot = ScriptedTransport([openai_success()])
    openai = OpenAIModelAdapter(OpenAIProviderConfig("sk-openai-test"), transport=ot)
    registry = ModelAdapterRegistry({"openai": openai, "openrouter": router})
    assert registry.invoke(openai_request()).output == {"answer": 42}
    assert registry.invoke(request()).output == {"answer": 42}
    assert registry.providers == ("openai", "openrouter")
    assert rt.requests[0]["url"] != ot.requests[0]["url"]
    assert rt.requests[0]["headers"]["Authorization"] != ot.requests[0]["headers"]["Authorization"]
    with pytest.raises(ModelInvocationError, match="no configured adapter"):
        registry.invoke(request(provider="local"))


def test_factory_reads_only_referenced_credentials_and_keeps_them_out_of_readiness(tmp_path):
    values = resources(change=lambda v: v[PREFERRED]["spec"].update(provider="openrouter", model=SLUG,
        providerRouting={"endpoint": "openai"}))
    secret = tmp_path / "key"
    secret.write_text(KEY)
    environment = {"AEP_OPENROUTER_API_KEY_FILE": str(secret), "AEP_STATE_ROOT": str(tmp_path / "state")}
    model = openrouter_model_adapter_from_environment(environ=environment, transport=ScriptedTransport([response()]))
    assert KEY not in repr(model._config)
    assert KEY not in json.dumps(model.readiness())
    assert required_model_providers(values) == ("openai", "openrouter")
    with pytest.raises(ModelProviderConfigurationError, match="AEP_OPENAI_API_KEY_FILE"):
        model_adapter_registry_from_environment(values, environ=environment)
    environment["AEP_OPENAI_API_KEY_FILE"] = str(secret)
    registry = model_adapter_registry_from_environment(values, environ=environment,
        transports={"openai": ScriptedTransport([]), "openrouter": ScriptedTransport([response()])})
    assert registry.invoke(request()).cost_source == "EXACT"
    assert verify_openrouter_model_provider_environment(environ={})["provider"] == "openrouter"


@pytest.mark.parametrize("url", ["http://example.com", "https://u:p@example.com", "https://example.com?key=secret",
    "https://example.com#fragment", "https://example.com/responses", "https://example.com:bad", "https://example.com/ with-space"])
def test_api_url_must_be_a_clean_https_base(url):
    with pytest.raises(ModelProviderConfigurationError, match="clean HTTPS base URL"):
        OpenRouterProviderConfig(KEY, api_url=url)


def test_rate_limit_state_is_isolated_by_gateway_endpoint_model_and_inference_endpoint(tmp_path):
    first, _, _ = adapter([response(), response()], coordinator_state_root=tmp_path)
    first.invoke(request())
    first.invoke(request(provider_routing={"endpoint": "openai/other"}))
    other = OpenRouterModelAdapter(OpenRouterProviderConfig(KEY, "https://other.example/api/v1"),
        transport=ScriptedTransport([response()]), coordinator_state_root=tmp_path)
    other.invoke(request())
    assert len(list(tmp_path.glob("*.json"))) == 3


def test_load_time_rejects_fallback_parameters_and_accepts_typed_single_endpoint(tmp_path):
    values = resources(change=lambda v: v[PREFERRED]["spec"].update(provider="openrouter", model=SLUG,
        providerRouting={"endpoint": "openai"}))
    write_bundle(tmp_path, values)
    assert ResourceLoader(tmp_path).load().get(PREFERRED).data["spec"]["provider"] == "openrouter"
    path = tmp_path / ".ai/models/preferred.yaml"
    body = json.loads(path.read_text())
    body["spec"]["parameters"] = {"models": "hidden-fallback"}
    path.write_text(json.dumps(body))
    with pytest.raises(ResourceValidationError, match="explicit model slug"):
        ResourceLoader(tmp_path).load()


def test_error_tracebacks_do_not_contain_credentials_prompts_or_raw_bodies():
    model, _, _ = adapter([ConnectionError(KEY + " secret prompt body")])
    with pytest.raises(ModelInvocationError) as caught:
        model.invoke(request())
    rendered = "".join(traceback.format_exception(caught.value))
    assert KEY not in rendered and "secret prompt body" not in rendered
    assert KEY not in json.dumps(dict(caught.value.provider_metadata))


def test_two_provider_invocations_in_one_workflow_persist_identity_cost_and_reuse_claims():
    from aep.agent_invocation import invoke_agent
    from aep.runtime_store import InMemoryRuntimeObjectStore
    from test_agent_invocation import resolved_agent, context_package, prompt

    body = document()
    body["output"][0]["content"][0]["text"] = '{"summary":"router output"}'
    router, router_transport, _ = adapter([response(document=body)])
    openai_transport = ScriptedTransport([openai_success(output='{"summary":"openai output"}')])
    registry = ModelAdapterRegistry({"openai": OpenAIModelAdapter(OpenAIProviderConfig("sk-test"),
        transport=openai_transport), "openrouter": router})
    store = InMemoryRuntimeObjectStore()
    for index, config in enumerate((openai_request().configuration, request().configuration), start=1):
        resolved = resolved_agent()
        resolved.update(id=f"resolvedagent-{index:012x}", modelRef=dict(config.model_ref),
            modelConfiguration=config.as_record(), modelParameters=dict(config.parameters))
        resolved["provenance"]["resourceRefs"][3] = dict(config.model_ref)
        args = {"store": store, "invocation_id": f"agentinvocation-{index:012x}",
            "model_invocation_id": f"modelinvocation-{index:012x}", "resolved_agent": resolved,
            "context_package": context_package(), "prompt": prompt(), "model_configuration": config,
            "adapter": registry, "started_at": "2026-11-28T00:00:00Z", "completed_at": "2026-11-28T00:00:01Z"}
        result = invoke_agent(**args)
        assert result["status"] == "SUCCEEDED"
        assert invoke_agent(**args) == result
        saved = store.get(args["model_invocation_id"])
        assert saved["modelRef"] == dict(config.model_ref)
        assert saved["modelConfiguration"]["provider"] == config.provider
        assert saved["costSource"] == ("EXACT" if config.provider == "openrouter" else "UNAVAILABLE")
        if config.provider == "openai":
            assert "cost" not in saved
    assert len(router_transport.requests) == len(openai_transport.requests) == 1


def test_openrouter_only_composition_needs_no_openai_credential(tmp_path):
    def change(values):
        for ref, value in values.items():
            if ref.kind == "Model":
                value["spec"].update(provider="openrouter", model=SLUG, providerRouting={"endpoint": "openai"})
    bundle = resources(change=change)
    secret = tmp_path / "router-secret"
    secret.write_text(KEY)
    registry = model_adapter_registry_from_environment(bundle,
        environ={"AEP_OPENROUTER_API_KEY_FILE": str(secret), "AEP_STATE_ROOT": str(tmp_path / "state")},
        transports={"openrouter": ScriptedTransport([response()])})
    assert registry.providers == ("openrouter",)
    assert registry.invoke(request()).cost_source == "EXACT"


def test_budget_clamping_preserves_routing_capabilities_and_pinned_pricing():
    config = request(pricing=PRICE, retry_policy={"maxAttempts": 3}).configuration
    bounded = config.with_budget_bounds(token_limit=25, max_provider_attempts=1)
    assert bounded.token_limit == 25 and bounded.max_attempts == 1
    assert bounded.provider_routing == config.provider_routing
    assert bounded.capabilities == config.capabilities and bounded.pricing == config.pricing


def test_optional_token_details_may_be_absent():
    body = document()
    body["usage"].pop("input_tokens_details")
    body["usage"].pop("output_tokens_details")
    model, _, _ = adapter([response(document=body)])
    result = model.invoke(request())
    assert "cachedInputTokens" not in result.provider_metadata
    assert "reasoningOutputTokens" not in result.provider_metadata


@pytest.mark.parametrize("hybrid", [False, True])
def test_deployment_discovers_openrouter_credentials_after_verifying_checkout(tmp_path, hybrid):
    from aep.dogfood_deployment import verify_dogfood_environment
    from test_dogfood_deployment import dogfood_environment, git, git_head

    environment = dogfood_environment(tmp_path, service="agent-resolver")
    root = Path(environment["AEP_REPOSITORY_ROOT"])
    path = root / ".ai/models/default-reasoning.yaml"
    value = json.loads(path.read_text())
    value["spec"].update(provider="openrouter", model=SLUG, providerRouting={"endpoint": "openai"},
        capabilities={"structuredOutput": True})
    path.write_text(json.dumps(value), encoding="utf-8")
    task_path = root / ".ai/tasks/analyze-issue.yaml"
    if not hybrid:
        task = json.loads(task_path.read_text())
        task["spec"].pop("hybridRetrieval")
        task_path.write_text(json.dumps(task), encoding="utf-8")
        git(root, "add", ".ai/tasks/analyze-issue.yaml")
    git(root, "add", ".ai/models/default-reasoning.yaml")
    git(root, "commit", "-m", "Configure fixture OpenRouter Model")
    environment["AEP_RESOURCE_REVISION"] = git_head(root)
    environment["AEP_OPENROUTER_API_KEY_FILE"] = environment["AEP_OPENAI_API_KEY_FILE"]
    if not hybrid:
        environment.pop("AEP_OPENAI_API_KEY_FILE")
    result = verify_dogfood_environment(environment)
    assert result["modelProvider"] == ("mixed" if hybrid else "openrouter") and result["status"] == "READY"


def router_only_bundle():
    def change(values):
        for ref, value in values.items():
            if ref.kind == "Model":
                value["spec"].update(provider="openrouter", model=SLUG, providerRouting={"endpoint": "openai"})
    return resources(change=change)


@pytest.mark.parametrize("replace_transport", [False, True])
def test_replay_throttle_is_retained_when_original_registry_is_restored(tmp_path, replace_transport):
    secret = tmp_path / "credential"
    secret.write_text(KEY)
    environment = {"AEP_OPENROUTER_API_KEY_FILE": str(secret), "AEP_STATE_ROOT": str(tmp_path / "state")}
    bundle = router_only_bundle()
    normal_transport = ScriptedTransport([response(), response()])
    original = model_adapter_registry_from_environment(bundle, environ=environment,
        transports={"openrouter": normal_transport})
    original.invoke(request(timeout_ms=1000))  # Restore/checkpoint the original coordinator first.
    throttled = response(429, {"error": {"code": 429}}, {"Retry-After": "60"})
    if replace_transport:
        replay_transport = ScriptedTransport([throttled])
        transports = {"openrouter": replay_transport}
    else:
        normal_transport.outcomes.insert(0, throttled)
        replay_transport = normal_transport
        transports = None
    replay = model_adapter_registry_from_environment(bundle, environ=environment,
        transports=transports, previous=original)
    with pytest.raises(ModelInvocationError) as replay_error:
        replay.invoke(request(timeout_ms=1000))
    assert replay_error.value.code == "rate_limit"
    calls = len(normal_transport.requests)
    with pytest.raises(ModelInvocationError) as normal_error:
        original.invoke(request(timeout_ms=1000))
    assert normal_error.value.code == "rate_limit_deferred"
    assert normal_error.value.provider_metadata["attemptCount"] == 0
    assert len(normal_transport.requests) == calls
    assert len(replay_transport.requests) == (1 if replace_transport else 2)


@pytest.mark.parametrize("changed", ["credential", "endpoint", "state_root"])
def test_replay_does_not_share_quota_with_a_different_runtime_scope(tmp_path, changed):
    secret = tmp_path / "credential"
    secret.write_text(KEY)
    environment = {"AEP_OPENROUTER_API_KEY_FILE": str(secret), "AEP_STATE_ROOT": str(tmp_path / "state")}
    bundle = router_only_bundle()
    original = model_adapter_registry_from_environment(bundle, environ=environment,
        transports={"openrouter": ScriptedTransport([response(429, {}, {"Retry-After": "60"})])})
    with pytest.raises(ModelInvocationError):
        original.invoke(request(timeout_ms=1000))
    changed_environment = dict(environment)
    if changed == "credential":
        secret.write_text(KEY + "-rotated")
    elif changed == "endpoint":
        changed_environment["AEP_OPENROUTER_API_URL"] = "https://other.example/api/v1"
    else:
        changed_environment["AEP_STATE_ROOT"] = str(tmp_path / "other-state")
    transport = ScriptedTransport([response()])
    fresh = model_adapter_registry_from_environment(bundle, environ=changed_environment,
        transports={"openrouter": transport}, previous=original)
    assert fresh.invoke(request(timeout_ms=1000)).output == {"answer": 42}
    assert transport.requests[0]["url"] == changed_environment.get("AEP_OPENROUTER_API_URL", "https://openrouter.ai/api/v1") + "/responses"


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter"])
@pytest.mark.parametrize("usage", [None, {"input_tokens": -1, "output_tokens": 10, "cost": 0.00014}])
def test_terminal_incomplete_response_does_not_trust_invalid_usage(reason, usage):
    body = document()
    body.update(status="incomplete", incomplete_details={"reason": reason}, usage=usage)
    router, transport, _ = adapter([response(document=body)])
    with pytest.raises(ModelInvocationError) as caught:
        router.invoke(request())
    assert caught.value.code == "malformed_usage"
    assert caught.value.completed_response is None
    assert len(transport.requests) == 1


@pytest.mark.parametrize("unknown_prior_attempt", [False, True])
@pytest.mark.parametrize("failure", ["schema", "json", "max_output_tokens", "content_filter"])
def test_invalid_output_preserves_accounting_and_reconciles_monetary_budget(unknown_prior_attempt, failure):
    from aep.execution_budgets import TaskBudgetManager
    from aep.model_invocation import ModelResponse, ModelUsage
    from test_analyze_issue import (resource_collection, setup_handler, TASK_EXECUTION_ID,
        WORKFLOW_ID, TIMESTAMP)

    schema = {"type": "object", "additionalProperties": False, "required": ["summary"],
              "properties": {"summary": {"type": "string"}}}
    bundle, task = resource_collection(schema, workflow_budget={"maxCostUsd": 1, "maxModelInvocations": 5},
        model_pricing=PRICE, model_retry_policy={"maxAttempts": 3}, model_token_limit=100)
    model_resource = bundle.by_kind("Model")[0]
    model_resource.data["spec"].update(provider="openrouter", model=SLUG,
        providerRouting={"endpoint": "openai"}, capabilities={"structuredOutput": True})
    # This valid JSON does not satisfy AnalyzeIssue's output schema, but its
    # provider usage and exact cost are independently valid accounting evidence.
    body = document()
    if failure == "json":
        body["output"][0]["content"][0]["text"] = "invalid JSON"
    elif failure in ("max_output_tokens", "content_filter"):
        body.update(status="incomplete", incomplete_details={"reason": failure})
        body.pop("output")  # Accounting must not depend on usable output.
    outcomes = ([response(503, {})] if unknown_prior_attempt else []) + [response(document=body)]
    router, transport, _ = adapter(outcomes)
    store, handler, task, _ = setup_handler(
        ModelResponse(output={}, usage=ModelUsage(0, 0), latency_ms=0),
        resource_set=(bundle, task), adapter=router)
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert not result.succeeded
    task_record = store.get(TASK_EXECUTION_ID)
    agent_record = store.get(task_record["agentInvocationIds"][0])
    model_record = store.get(agent_record["modelInvocationIds"][0])
    for record in (agent_record, model_record):
        assert record["status"] == "FAILED"
        assert record["tokenUsage"] == {"input": 20, "output": 10}
        assert record["cost"] == 0.00014 and record["costSource"] == "EXACT"
        assert "output" not in record
        assert record["budgetCharge"]["costStatus"] == "EXACT"
        assert record["budgetCharge"]["unreconciledDispatchedAttempts"] == int(unknown_prior_attempt)
    assert model_record["schemaValidation"] == "FAILED"
    expected_code = {"schema": "invalid_structured_output", "json": "malformed_response",
                     "max_output_tokens": "output_token_limit", "content_filter": "safety_refusal"}[failure]
    assert model_record["providerMetadata"]["errorCode"] == expected_code
    if failure in ("max_output_tokens", "content_filter"):
        assert model_record["providerMetadata"]["finishReason"] == failure
    assert len(transport.requests) == 1 + int(unknown_prior_attempt)
    workflow = store.get(WORKFLOW_ID)
    consumption = workflow["budgetConsumption"]["workflow"]
    assert consumption["inputTokens"] == 20 and consumption["outputTokens"] == 10
    assert consumption["costUsd"] == 0.00014
    if unknown_prior_attempt:
        assert consumption["blockedReason"] == "BUDGET_COST_UNAVAILABLE"
    else:
        assert consumption["blockedReason"] is None
        assert consumption["reservedModelInvocations"] == 0
        assert consumption["reservedCostUsd"] == 0
        budget = TaskBudgetManager(store, bundle, lambda: TIMESTAMP).prepare(
            workflow_execution=workflow, task_execution=task_record, task=task,
            agent=bundle.by_kind("Agent")[0], model=model_resource)
        assert budget.preflight(estimated_input_tokens=20, configured_output_token_limit=100,
            configured_provider_attempts=1, timestamp=TIMESTAMP) is not None
        budget.release()


@pytest.mark.parametrize("agent_name", ["issue-analyzer", "planner", "code-generator", "pr-writer"])
def test_production_agent_schema_is_projected_without_mutating_local_contract(agent_name):
    root = Path(__file__).parents[1]
    schema = json.loads((root / f".ai/agents/{agent_name}.yaml").read_text(encoding="utf-8"))["spec"]["outputSchema"]
    original = deepcopy(schema)
    req = replace(request(), input={**request().input, "outputSchema": schema})
    model, _, _ = adapter([])
    projected = json.loads(model._encode_request(req))["text"]["format"]["schema"]

    def verify(source, target):
        if isinstance(source, dict):
            for keyword in ("uniqueItems", "minLength", "maxLength"):
                assert keyword not in target
            for key, item in source.items():
                if key in ("uniqueItems", "minLength", "maxLength"):
                    continue
                if key in ("properties", "$defs"):
                    assert target[key].keys() == item.keys()
                    for name in item:
                        verify(item[name], target[key][name])
                else:
                    verify(item, target[key])
        elif isinstance(source, list):
            assert len(source) == len(target)
            for item, projected_item in zip(source, target):
                verify(item, projected_item)
        else:
            assert source == target
    verify(schema, projected)
    assert schema == original


@pytest.mark.parametrize("field,value", [("names", ["duplicate", "duplicate"]), ("label", "")])
def test_projected_constraints_are_still_enforced_on_returned_output(field, value):
    schema = {"type": "object", "properties": {
        "names": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
        "label": {"type": "string", "minLength": 1, "maxLength": 8}},
        "required": ["names", "label"], "additionalProperties": False}
    output = {"names": ["one"], "label": "valid", field: value}
    result = document()
    result["output"][0]["content"][0]["text"] = json.dumps(output)
    model, transport, _ = adapter([response(document=result)])
    req = replace(request(), input={**request().input, "outputSchema": schema})
    with pytest.raises(ModelInvocationError) as error:
        model.invoke(req)
    assert error.value.code == "invalid_structured_output"
    sent = json.loads(transport.requests[0]["body"])["text"]["format"]["schema"]
    assert "uniqueItems" not in sent["properties"]["names"]
    assert "minLength" not in sent["properties"]["label"]
    assert "maxLength" not in sent["properties"]["label"]
    assert req.input["outputSchema"] == schema
