"""Explicit single-model, single-endpoint OpenRouter Responses adapter."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker

from aep.model_invocation import ModelErrorClass, ModelInvocationError, ModelRequest, ModelResponse, ModelUsage
from aep.model_provider_runtime import (
    BoundedResponsesAdapter, ModelProviderConfigurationError, ProviderHttpResponse,
    ProviderHttpTransport, _non_negative_int, _provider_input, _request_id, _safe_provider_id,
    _safe_rate_limit_evidence,
)
from aep.model_selection import complete_pricing
from aep.provider_schema import StrictProviderSchemaError, project_openai_strict_schema, validate_openai_strict_schema


DEFAULT_API_URL = "https://openrouter.ai/api/v1"
_MODEL_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]{0,191}")
_REPORTED_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_ENDPOINT_SLUG = re.compile(r"[a-z0-9][a-z0-9._/-]{0,127}")
_PROVIDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,127}")
_PARAMETERS = frozenset({"temperature", "top_p"})


@dataclass(frozen=True)
class OpenRouterProviderConfig:
    api_key: str = field(repr=False)
    api_url: str = DEFAULT_API_URL

    def __post_init__(self) -> None:
        if not self.api_key.strip() or any(char.isspace() for char in self.api_key):
            raise ModelProviderConfigurationError("OpenRouter credential is missing or invalid")
        try:
            parsed = urlsplit(self.api_url)
            valid = (
                parsed.scheme == "https" and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and "?" not in self.api_url and "#" not in self.api_url
                and not any(char.isspace() for char in self.api_url)
                and (parsed.port is None or 1 <= parsed.port <= 65535)
                and not parsed.path.rstrip("/").endswith("/responses")
            )
        except ValueError:
            valid = False
        if not valid:
            raise ModelProviderConfigurationError("OpenRouter API URL must be a clean HTTPS base URL")


def _error(code: str, *, recoverable: bool = False, metadata: Mapping[str, Any] | None = None,
           completed_response: ModelResponse | None = None) -> ModelInvocationError:
    # Provider bodies, schema contents, and parameter values never enter errors.
    return ModelInvocationError(
        f"OpenRouter model request failed: {code}",
        classification=ModelErrorClass.RECOVERABLE if recoverable else ModelErrorClass.PERMANENT,
        code=code, provider_metadata=metadata, completed_response=completed_response,
    )


def validate_openrouter_model_spec(spec: Mapping[str, Any]) -> None:
    """Credential-free validation of routing and adapter-owned parameters."""
    model = spec.get("model")
    routing = spec.get("providerRouting")
    if (
        not isinstance(model, str) or not _MODEL_SLUG.fullmatch(model)
        or model.startswith("openrouter/")
        or re.search(r"(^|[-_/])latest($|[-_/])", model, re.IGNORECASE)
        or not isinstance(routing, Mapping) or set(routing) != {"endpoint"}
        or not isinstance(routing.get("endpoint"), str)
        or not _ENDPOINT_SLUG.fullmatch(routing["endpoint"])
        or set(spec.get("parameters", {})) - _PARAMETERS
    ):
        raise ModelProviderConfigurationError("OpenRouter requires one explicit model slug and inference endpoint")


class OpenRouterModelAdapter(BoundedResponsesAdapter):
    provider = "openrouter"

    def _encode_request(self, request: ModelRequest) -> bytes:
        config = request.configuration
        metadata = {"provider": self.provider, "requestedModel": config.model,
                    "attemptCount": 0, "attempts": [], "retryDecision": "suppressed", "quotaReserved": False}
        try:
            if config.provider != self.provider or config.timeout_ms is None:
                raise ModelProviderConfigurationError("unsupported configuration")
            validate_openrouter_model_spec({"model": config.model,
                "providerRouting": config.provider_routing, "parameters": config.parameters})
            if config.capabilities.get("structuredOutput") is not True:
                raise _error("unsupported_structured_output", metadata=metadata)
            schema = request.input["outputSchema"]
            validate_openai_strict_schema(schema)
            instructions, provider_input = _provider_input(request.input)
            payload = {
                "model": config.model, "instructions": instructions,
                "input": json.dumps(provider_input, sort_keys=True, separators=(",", ":"), allow_nan=False),
                "text": {"format": {"type": "json_schema", "name": "aep_structured_output",
                                    "strict": True, "schema": project_openai_strict_schema(schema)}},
                "provider": {"only": [config.provider_routing["endpoint"]],
                             "allow_fallbacks": False, "require_parameters": True},
                "stream": False, **dict(config.parameters),
            }
            if config.token_limit is not None:
                payload["max_output_tokens"] = config.token_limit
            return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except StrictProviderSchemaError:
            raise _error("invalid_response_schema", metadata=metadata) from None
        except (KeyError, RecursionError, TypeError, ValueError):
            raise _error("invalid_configuration", metadata=metadata) from None

    def _http_failure(self, response: ProviderHttpResponse) -> ModelInvocationError | None:
        if 200 <= response.status < 300:
            return None
        return _classified_failure(response.status, _document(response.body))

    def _decode_response(self, response: ProviderHttpResponse, request: ModelRequest, latency_ms: int) -> ModelResponse:
        document = _document(response.body)
        if document is None:
            raise _error("malformed_response")
        if document.get("error") is not None or document.get("status") == "failed":
            raise _classified_failure(response.status, document)
        status = document.get("status")
        terminal_error = None
        if status == "incomplete":
            details = document.get("incomplete_details", {})
            reason = details.get("reason") if isinstance(details, Mapping) else None
            if reason == "max_output_tokens":
                terminal_error = "output_token_limit"
            elif reason == "content_filter":
                terminal_error = "safety_refusal"
            else:
                raise _error("incomplete_response", recoverable=True)
        if status != "completed" and terminal_error is None:
            raise _error("incomplete_response", recoverable=True)
        usage = document.get("usage")
        if not isinstance(usage, Mapping) or not all(
            _non_negative_int(usage.get(key)) for key in ("input_tokens", "output_tokens")
        ):
            raise _error("malformed_usage")
        if "total_tokens" in usage and (
            not _non_negative_int(usage["total_tokens"])
            or usage["total_tokens"] != usage["input_tokens"] + usage["output_tokens"]
        ):
            raise _error("malformed_usage")
        details = {}
        for field_name, key, output_name, total in (
            ("input_tokens_details", "cached_tokens", "cachedInputTokens", usage["input_tokens"]),
            ("output_tokens_details", "reasoning_tokens", "reasoningOutputTokens", usage["output_tokens"]),
        ):
            value = usage.get(field_name)
            if value is None:
                continue
            if not isinstance(value, Mapping):
                raise _error("malformed_usage")
            if key in value:
                count = value[key]
                if not _non_negative_int(count) or count > total:
                    raise _error("malformed_usage")
                details[output_name] = count
        reported_model = document.get("model")
        if reported_model is not None and (not isinstance(reported_model, str) or not _REPORTED_MODEL.fullmatch(reported_model)):
            raise _error("malformed_response")
        provider = _actual_provider(document)
        if isinstance(reported_model, str) and self._config.api_key in reported_model:
            reported_model = None
        if isinstance(provider, str) and self._config.api_key in provider:
            provider = None
        config = request.configuration
        metadata = {
            "provider": self.provider, "requestedModel": config.model,
            "providerModel": reported_model,
            "modelIdentityStatus": "REPORTED" if reported_model is not None else "UNAVAILABLE",
            "inferenceProvider": provider,
            "providerIdentityStatus": "REPORTED" if provider is not None else "UNAVAILABLE",
            "requestedInferenceEndpoint": config.provider_routing["endpoint"],
            "modelDivergence": reported_model != config.model if reported_model is not None else None,
            "requestId": _safe_provider_id(document.get("id")) or _request_id(response.headers),
            "finishReason": reason if terminal_error is not None else "completed", **details,
            **_safe_rate_limit_evidence(response, now=self._wall_clock()),
        }
        # Declared prices cannot price an explicitly different reported model.
        # Exact per-request cost remains usable, including reported divergence.
        pricing = config.pricing if reported_model in (None, config.model) else {}
        cost, fidelity = _cost(usage, pricing)
        metadata["costSource"] = fidelity
        completed = ModelResponse(output=None, usage=ModelUsage(usage["input_tokens"], usage["output_tokens"]),
            latency_ms=max(0, latency_ms), provider_metadata=metadata, cost=cost, cost_source=fidelity)
        if terminal_error is not None:
            raise _error(terminal_error, metadata=metadata, completed_response=completed)
        try:
            output = _structured_output(document)
        except ModelInvocationError as error:
            raise _error(error.code, metadata=metadata, completed_response=completed) from None
        try:
            completed = replace(completed, output=output)
            errors = Draft202012Validator(request.input["outputSchema"], format_checker=FormatChecker()).iter_errors(output)
            if next(errors, None) is not None:
                raise _error("invalid_structured_output", metadata=metadata, completed_response=completed)
        except (RecursionError, TypeError, ValueError):
            raise _error("invalid_structured_output", metadata=metadata, completed_response=completed) from None
        return completed


def _document(body: bytes) -> Mapping[str, Any] | None:
    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return value if isinstance(value, Mapping) else None


def _structured_output(document: Mapping[str, Any]) -> Any:
    output = document.get("output")
    if not isinstance(output, list):
        raise _error("malformed_response")
    texts = []
    for item in output:
        if not isinstance(item, Mapping):
            raise _error("malformed_response")
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise _error("malformed_response")
        for part in content:
            if not isinstance(part, Mapping):
                raise _error("malformed_response")
            if part.get("type") == "refusal":
                raise _error("safety_refusal")
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
    if len(texts) != 1:
        raise _error("malformed_response")
    try:
        return json.loads(texts[0], parse_constant=_invalid_constant)
    except (TypeError, ValueError, RecursionError):
        raise _error("malformed_response") from None


def _invalid_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _actual_provider(document: Mapping[str, Any]) -> str | None:
    value = document.get("provider")
    if isinstance(value, str) and _PROVIDER_NAME.fullmatch(value):
        return value
    routing = document.get("openrouter_metadata")
    endpoints = routing.get("endpoints") if isinstance(routing, Mapping) else None
    available = endpoints.get("available") if isinstance(endpoints, Mapping) else None
    if isinstance(available, list):
        selected = [item.get("provider") for item in available
                    if isinstance(item, Mapping) and item.get("selected") is True]
        if len(selected) == 1 and isinstance(selected[0], str) and _PROVIDER_NAME.fullmatch(selected[0]):
            return selected[0]
    return None


def _cost(usage: Mapping[str, Any], pricing: Mapping[str, Any]) -> tuple[float | None, str]:
    if usage.get("cost") is not None:
        value = usage["cost"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
            raise _error("malformed_cost")
        return float(value), "EXACT"
    if complete_pricing({"pricing": pricing}):
        cost = (Decimal(usage["input_tokens"]) * Decimal(str(pricing["inputPerMillionTokens"]))
                + Decimal(usage["output_tokens"]) * Decimal(str(pricing["outputPerMillionTokens"]))) / Decimal(1_000_000)
        value = float(cost)
        if not isfinite(value):
            raise _error("malformed_cost")
        return value, "CONFIGURED"
    return None, "UNAVAILABLE"


def _classified_failure(status: int, document: Mapping[str, Any] | None) -> ModelInvocationError:
    document = document or {}
    error = document.get("error")
    error = error if isinstance(error, Mapping) else {}
    kind = document.get("error_type") or error.get("type") or error.get("code")
    if 200 <= status < 300 and isinstance(error.get("code"), int) and not isinstance(error["code"], bool):
        status = error["code"]
    metadata = error.get("metadata")
    if status == 402 and isinstance(metadata, Mapping) and metadata.get("limit_source") == "openrouter_in_flight_budget":
        return _error("rate_limit", recoverable=True, metadata={
            "httpStatus": status, "limitSource": "openrouter_in_flight_budget",
        })
    permanent = {
        "authentication": "authentication", "invalid_api_key": "authentication",
        "authorization": "authorization", "insufficient_credits": "provider_credit_exhausted",
        "insufficient_quota": "provider_credit_exhausted", "context_length_exceeded": "context_length",
        "invalid_request": "invalid_request", "invalid_prompt": "invalid_request",
        "invalid_response_format": "invalid_response_schema", "model_not_found": "unsupported_model",
        "refusal": "safety_refusal", "content_policy_violation": "safety_refusal",
    }
    if status == 402:
        code = "provider_credit_exhausted"
    elif status in (401, 403):
        code = "authentication" if status == 401 else "authorization"
    elif isinstance(kind, str) and kind in permanent:
        code = permanent[kind]
    elif status == 404:
        code = "unsupported_model"
    elif status in (400, 413, 422):
        code = "invalid_request"
    elif status == 429 or kind == "rate_limit_exceeded":
        return _error("rate_limit", recoverable=True, metadata={"httpStatus": status})
    elif status in (408, 409) or status >= 500 or kind in ("server", "server_error", "provider_overloaded", "provider_unavailable", "timeout"):
        return _error("provider_unavailable", recoverable=True, metadata={"httpStatus": status})
    else:
        code = "provider_error"
    return _error(code, metadata={"httpStatus": status})


def verify_openrouter_model_provider_environment(*, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    values = os.environ if environ is None else environ
    config = OpenRouterProviderConfig(api_key="verification-only", api_url=values.get("AEP_OPENROUTER_API_URL", DEFAULT_API_URL).strip())
    return {"status": "CONFIGURATION_VALID", "provider": "openrouter", "apiUrl": config.api_url}


def openrouter_model_adapter_from_environment(*, environ: Mapping[str, str] | None = None,
                                             transport: ProviderHttpTransport | None = None) -> OpenRouterModelAdapter:
    values = os.environ if environ is None else environ
    path = values.get("AEP_OPENROUTER_API_KEY_FILE", "").strip()
    if not path:
        raise ModelProviderConfigurationError("AEP_OPENROUTER_API_KEY_FILE is required")
    try:
        key = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise ModelProviderConfigurationError("OpenRouter credential file is unavailable") from None
    config = OpenRouterProviderConfig(api_key=key, api_url=values.get("AEP_OPENROUTER_API_URL", DEFAULT_API_URL).strip())
    if values.get("AEP_MODEL_WORKER_REPLICAS", "1").strip() != "1":
        raise ModelProviderConfigurationError("process-local Model rate-limit coordination requires exactly one worker replica")
    state_root = values.get("AEP_STATE_ROOT", "").strip()
    if not state_root:
        raise ModelProviderConfigurationError("AEP_STATE_ROOT is required for durable Model rate-limit coordination")
    return OpenRouterModelAdapter(config, transport=transport, coordinator_state_root=Path(state_root) / "model-rate-limits" / "openrouter" /
        sha256((config.api_url + "\0" + key).encode("utf-8")).hexdigest())
