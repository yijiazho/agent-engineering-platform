"""Provider-keyed ModelAdapter dispatch and live runtime composition."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

from aep.model_invocation import ModelAdapter, ModelErrorClass, ModelInvocationError, ModelRequest, ModelResponse
from aep.model_provider_runtime import BoundedResponsesAdapter, ModelProviderConfigurationError, ProviderHttpTransport
from aep.openai_model_provider import openai_model_adapter_from_environment, verify_openai_model_provider_environment
from aep.openrouter_model_provider import openrouter_model_adapter_from_environment, verify_openrouter_model_provider_environment
from aep.resource_loader import ResourceCollection, ResourceRef


SUPPORTED_MODEL_PROVIDERS = ("openai", "openrouter")
PROVIDER_CREDENTIAL_FILES = MappingProxyType({
    "openai": "AEP_OPENAI_API_KEY_FILE", "openrouter": "AEP_OPENROUTER_API_KEY_FILE",
})


class ModelAdapterRegistry(ModelAdapter):
    """Dispatch exactly the resolved provider; no model selection or fallback."""

    def __init__(self, adapters: Mapping[str, ModelAdapter]) -> None:
        if not all(isinstance(key, str) and key and isinstance(value, ModelAdapter)
                   for key, value in adapters.items()):
            raise TypeError("adapter registry requires provider names and ModelAdapters")
        self._adapters = MappingProxyType(dict(adapters))

    @property
    def providers(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))

    def invoke(self, request: ModelRequest) -> ModelResponse:
        adapter = self._adapters.get(request.configuration.provider)
        if adapter is None:
            raise ModelInvocationError("resolved Model provider has no configured adapter",
                classification=ModelErrorClass.PERMANENT, code="unsupported_provider",
                provider_metadata={"provider": request.configuration.provider,
                    "attemptCount": 0, "attempts": [], "retryDecision": "suppressed"})
        return adapter.invoke(request)


def required_model_providers(resources: ResourceCollection) -> tuple[str, ...]:
    providers = set()
    for agent in resources.by_kind("Agent"):
        spec = agent.data["spec"]
        candidates = [spec["modelRef"]]
        if "modelSelectionRef" in spec:
            policy = resources.get(ResourceRef.from_mapping(spec["modelSelectionRef"]))
            if policy is None:
                raise ModelProviderConfigurationError("model selection policy is unavailable")
            candidates = policy.data["spec"]["candidates"]
        for reference in candidates:
            model = resources.get(ResourceRef.from_mapping(reference))
            if model is None:
                raise ModelProviderConfigurationError("referenced Model is unavailable")
            provider = model.data["spec"]["provider"]
            if provider not in SUPPORTED_MODEL_PROVIDERS:
                raise ModelProviderConfigurationError("referenced Model provider has no live adapter")
            providers.add(provider)
    return tuple(sorted(providers))


def verify_model_provider_environment(providers: Iterable[str], *, environ: Mapping[str, str]):
    results = []
    for provider in sorted(set(providers)):
        if provider == "openai":
            results.append(verify_openai_model_provider_environment(provider, environ=environ))
        elif provider == "openrouter":
            results.append(verify_openrouter_model_provider_environment(environ=environ))
        else:
            raise ModelProviderConfigurationError("referenced Model provider has no live adapter")
    return results


def model_adapter_registry_from_environment(
    resources: ResourceCollection, *, environ: Mapping[str, str],
    transports: Mapping[str, ProviderHttpTransport] | None = None,
    previous: ModelAdapterRegistry | None = None,
) -> ModelAdapterRegistry:
    adapters = {}
    for provider in required_model_providers(resources):
        transport = (transports or {}).get(provider)
        if provider == "openai":
            adapters[provider] = openai_model_adapter_from_environment(provider, environ=environ, transport=transport)
        else:
            adapters[provider] = openrouter_model_adapter_from_environment(environ=environ, transport=transport)
        existing = previous._adapters.get(provider) if previous is not None else None
        if isinstance(existing, BoundedResponsesAdapter) and existing.matches_runtime_scope(adapters[provider]):
            # Model, inference-endpoint, and quota identities remain separate
            # keys within this adapter's shared coordinator cache.
            if transport is None:
                adapters[provider] = existing
            else:
                adapters[provider].share_admission_state(existing)
    return ModelAdapterRegistry(adapters)
