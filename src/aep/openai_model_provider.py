"""Live OpenAI Responses adapter, using the shared bounded provider runtime."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from aep.model_invocation import ModelErrorClass, ModelInvocationError, ModelRequest, ModelResponse, ModelUsage
from aep.model_provider_runtime import (
    BoundedResponsesAdapter, ModelProviderConfigurationError, ProviderHttpResponse,
    ProviderHttpTransport, UrllibProviderTransport, _failure, _non_negative_int,
    _request_id, _safe_provider_id, _provider_input,
)
from aep.provider_schema import (
    OPENAI_RESPONSES_GPT5_AEP_ONLY_KEYWORDS, StrictProviderSchemaError,
    validate_openai_strict_schema,
)

_DEFAULT_API_URL = "https://api.openai.com/v1"
_ALLOWED_PARAMETERS = frozenset({"temperature", "top_p"})
_PROVIDER_MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_UNSUPPORTED_SCHEMA_KEYWORDS = OPENAI_RESPONSES_GPT5_AEP_ONLY_KEYWORDS
_SCHEMA_MAP_KEYWORDS = frozenset({"$defs", "definitions", "dependentSchemas", "patternProperties", "properties"})

@dataclass(frozen=True)
class OpenAIProviderConfig:
    api_key: str = field(repr=False)
    api_url: str = _DEFAULT_API_URL

    def __post_init__(self) -> None:
        if not self.api_key.strip():
            raise ModelProviderConfigurationError("OpenAI credential is missing")
        parsed = urlsplit(self.api_url)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ModelProviderConfigurationError("OpenAI API URL must be a clean HTTPS URL")


class OpenAIModelAdapter(BoundedResponsesAdapter):
    """Bounded structured-output adapter for the OpenAI Responses API."""

    provider = "openai"

    def _coordinator_state_key(self, key: tuple[Any, ...]) -> str:
        # Keep durable OpenAI quota state compatible across this extraction.
        return f"{key[2]}:{key[-2]}:{key[-1]}"

    def _encode_request(self, request: ModelRequest) -> bytes:
        configuration = request.configuration
        if configuration.provider != "openai":
            raise ModelInvocationError(
                "model provider configuration is unsupported",
                classification=ModelErrorClass.PERMANENT,
                code="invalid_configuration",
                provider_metadata=_pre_dispatch_metadata(configuration.model),
            )
        unsupported_parameters = set(configuration.parameters) - _ALLOWED_PARAMETERS
        if unsupported_parameters:
            raise ModelInvocationError(
                "model provider configuration contains unsupported parameters",
                classification=ModelErrorClass.PERMANENT,
                code="invalid_configuration",
                provider_metadata=_pre_dispatch_metadata(configuration.model),
            )
        if configuration.timeout_ms is None:
            raise ModelInvocationError(
                "OpenAI model provider configuration requires timeoutMs",
                classification=ModelErrorClass.PERMANENT,
                code="invalid_configuration",
                provider_metadata=_pre_dispatch_metadata(configuration.model),
            )

        try:
            validate_openai_strict_schema(request.input["outputSchema"])
        except (KeyError, StrictProviderSchemaError) as error:
            path = (
                error.safe_path
                if isinstance(error, StrictProviderSchemaError)
                else "$.outputSchema"
            )
            raise ModelInvocationError(
                "model output schema is incompatible with the provider strict schema contract",
                classification=ModelErrorClass.PERMANENT,
                code="invalid_response_schema",
                provider_metadata=_pre_dispatch_metadata(
                    configuration.model, schema_path=path
                ),
            ) from None

        timeout_ms = configuration.timeout_ms
        try:
            instructions, provider_input = _provider_input(request.input)
            payload: dict[str, Any] = {
                "model": configuration.model,
                "instructions": instructions,
                "input": json.dumps(
                    provider_input,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "aep_structured_output",
                        "schema": _provider_schema(request.input["outputSchema"]),
                        "strict": True,
                    }
                },
                **dict(configuration.parameters),
            }
            if configuration.token_limit is not None:
                payload["max_output_tokens"] = configuration.token_limit
            encoded = json.dumps(
                payload, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (KeyError, RecursionError, TypeError, ValueError):
            raise ModelInvocationError(
                "model provider configuration cannot be serialized safely",
                classification=ModelErrorClass.PERMANENT,
                code="invalid_configuration",
                provider_metadata=_pre_dispatch_metadata(configuration.model),
            ) from None
        return encoded

    def _http_failure(self, response: ProviderHttpResponse) -> ModelInvocationError | None:
        return _http_failure(response)

    def _decode_response(self, response: ProviderHttpResponse, request: ModelRequest, latency_ms: int) -> ModelResponse:
        return _successful_response(response, request.configuration.model, latency_ms)


def openai_model_adapter_from_environment(
    provider: str,
    *,
    environ: Mapping[str, str] | None = None,
    transport: ProviderHttpTransport | None = None,
) -> OpenAIModelAdapter:
    """Select and configure the live adapter without putting secrets in Resources."""

    if provider != "openai":
        raise ModelProviderConfigurationError(f"unsupported Model provider {provider!r}")
    values = os.environ if environ is None else environ
    secret_file = values.get("AEP_OPENAI_API_KEY_FILE", "").strip()
    if not secret_file:
        raise ModelProviderConfigurationError("AEP_OPENAI_API_KEY_FILE is required")
    try:
        api_key = Path(secret_file).read_text(encoding="utf-8").strip()
    except OSError:
        raise ModelProviderConfigurationError("OpenAI credential file is unavailable") from None
    config = OpenAIProviderConfig(
        api_key=api_key,
        api_url=values.get("AEP_OPENAI_API_URL", _DEFAULT_API_URL).strip(),
    )
    replicas = values.get("AEP_MODEL_WORKER_REPLICAS", "1").strip()
    if replicas != "1":
        raise ModelProviderConfigurationError(
            "process-local Model rate-limit coordination requires exactly one worker replica"
        )
    state_root = values.get("AEP_STATE_ROOT", "").strip()
    if not state_root:
        raise ModelProviderConfigurationError(
            "AEP_STATE_ROOT is required for durable Model rate-limit coordination"
        )
    return OpenAIModelAdapter(
        config,
        transport=transport,
        coordinator_state_root=(
            Path(state_root)
            / "model-rate-limits"
            / sha256(
                (config.api_url + "\0" + api_key).encode(
                    "utf-8", errors="replace"
                )
            ).hexdigest()
        ),
    )


def verify_openai_model_provider_environment(
    provider: str, *, environ: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Verify selection and endpoint without reading or requiring credentials."""

    if provider != "openai":
        raise ModelProviderConfigurationError(f"unsupported Model provider {provider!r}")
    values = os.environ if environ is None else environ
    api_url = values.get("AEP_OPENAI_API_URL", _DEFAULT_API_URL).strip()
    # A disposable marker validates only endpoint syntax; it is never returned.
    OpenAIProviderConfig(api_key="verification-only", api_url=api_url)
    return {"status": "CONFIGURATION_VALID", "provider": "openai", "apiUrl": api_url}


def _successful_response(
    response: ProviderHttpResponse,
    requested_model: str,
    latency_ms: int,
) -> ModelResponse:
    try:
        document = json.loads(response.body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _malformed() from None
    if not isinstance(document, Mapping):
        raise _malformed()
    request_id = _safe_provider_id(document.get("id")) or _request_id(response.headers)
    provider_model = document.get("model")
    if not isinstance(provider_model, str) or not _PROVIDER_MODEL_PATTERN.fullmatch(
        provider_model
    ):
        raise _malformed(request_id=request_id, model=requested_model)
    status = document.get("status")
    refusal = _refusal(document)
    if refusal:
        raise ModelInvocationError(
            "model provider refused the structured request",
            classification=ModelErrorClass.PERMANENT,
            code="safety_refusal",
            provider_metadata=_response_metadata(
                requested_model, provider_model, request_id, finish_reason="refusal"
            ),
        )
    if status == "failed":
        raise ModelInvocationError(
            "model provider failed the structured request",
            classification=ModelErrorClass.PERMANENT,
            code="provider_error",
            provider_metadata=_response_metadata(
                requested_model, provider_model, request_id, finish_reason="failed"
            ),
        )
    if status == "incomplete":
        raise _incomplete_failure(
            document,
            requested_model=requested_model,
            provider_model=provider_model,
            request_id=request_id,
        )
    if status != "completed":
        raise ModelInvocationError(
            "model provider returned an incomplete response",
            classification=ModelErrorClass.RECOVERABLE,
            code="incomplete_response",
            provider_metadata=_response_metadata(
                requested_model, provider_model, request_id, finish_reason="incomplete"
            ),
        )
    output_text = _output_text(document)
    try:
        output = json.loads(output_text)
    except (TypeError, json.JSONDecodeError, RecursionError):
        raise _malformed(request_id=request_id, model=requested_model) from None
    usage = document.get("usage")
    if not isinstance(usage, Mapping):
        raise _malformed(request_id=request_id, model=requested_model)
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if not _non_negative_int(input_tokens) or not _non_negative_int(output_tokens):
        raise _malformed(request_id=request_id, model=requested_model)
    try:
        response = ModelResponse(
            output=output,
            usage=ModelUsage(input_tokens, output_tokens),
            latency_ms=max(0, latency_ms),
            provider_metadata={
            "provider": "openai",
            "requestedModel": requested_model,
            "providerModel": provider_model,
            "requestId": request_id,
            "finishReason": "completed",
            },
        )
    except (RecursionError, ValueError, TypeError):
        raise _malformed(request_id=request_id, model=requested_model) from None
    return response


def _output_text(document: Mapping[str, Any]) -> str:
    output = document.get("output")
    if not isinstance(output, list):
        raise _malformed()
    for item in output:
        if not isinstance(item, Mapping) or item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                return part["text"]
    raise _malformed()


def _refusal(document: Mapping[str, Any]) -> bool:
    output = document.get("output")
    if not isinstance(output, list):
        return False
    return any(
        isinstance(part, Mapping) and part.get("type") == "refusal"
        for item in output
        if isinstance(item, Mapping) and isinstance(item.get("content"), list)
        for part in item["content"]
    )


def _http_failure(response: ProviderHttpResponse) -> ModelInvocationError | None:
    if 200 <= response.status < 300:
        return None
    if response.status == 429:
        reason, scope = _provider_error_reason(response.body)
        permanent = {
            "quota": "quota",
            "billing": "billing",
            "authentication": "authentication",
            "authorization": "authorization",
            "invalid_request": "invalid_request",
            "unsupported_model": "unsupported_model",
        }
        if reason in permanent:
            return _failure(
                permanent[reason],
                recoverable=False,
                metadata={"httpStatus": 429, "providerErrorReason": reason},
            )
        return _failure(
            "rate_limit",
            recoverable=True,
            metadata={
                "httpStatus": 429,
                "providerErrorReason": reason or "temporary_throttle",
                "rateLimitScope": scope,
            },
        )
    if response.status in {408, 409} or response.status >= 500:
        return _failure("provider_unavailable", recoverable=True)
    if response.status in {401, 403}:
        code = "authentication" if response.status == 401 else "authorization"
        return _failure(code, recoverable=False, metadata={"httpStatus": response.status})
    if response.status == 400:
        details = _safe_invalid_request_evidence(response.body)
        if details:
            return _failure(
                "invalid_request", recoverable=False,
                metadata={"httpStatus": 400, **details},
            )
    return _failure("provider_error", recoverable=False)


def _pre_dispatch_metadata(
    requested_model: str, *, schema_path: str | None = None
) -> dict[str, Any]:
    """Evidence for adapter validation failures that never reached the transport."""

    metadata: dict[str, Any] = {
        "provider": "openai",
        "requestedModel": requested_model,
        "attemptCount": 0,
        "attempts": [],
        "retryDecision": "suppressed",
        "quotaReserved": False,
    }
    if schema_path is not None:
        metadata["schemaPath"] = schema_path
    return metadata


def _incomplete_failure(
    document: Mapping[str, Any],
    *,
    requested_model: str,
    provider_model: str,
    request_id: str | None,
) -> ModelInvocationError:
    details = document.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if reason == "content_filter":
        return ModelInvocationError(
            "model provider filtered the structured response",
            classification=ModelErrorClass.PERMANENT,
            code="safety_refusal",
            provider_metadata=_response_metadata(
                requested_model,
                provider_model,
                request_id,
                finish_reason="content_filter",
            ),
        )
    if reason == "max_output_tokens":
        return ModelInvocationError(
            "model provider exhausted the configured output token limit",
            classification=ModelErrorClass.PERMANENT,
            code="output_token_limit",
            provider_metadata=_response_metadata(
                requested_model,
                provider_model,
                request_id,
                finish_reason="max_output_tokens",
            ),
        )
    return ModelInvocationError(
        "model provider returned an incomplete response",
        classification=ModelErrorClass.RECOVERABLE,
        code="incomplete_response",
        provider_metadata=_response_metadata(
            requested_model, provider_model, request_id, finish_reason="incomplete"
        ),
    )


def _malformed(*, request_id: str | None = None, model: str | None = None) -> ModelInvocationError:
    metadata = {"provider": "openai", "requestId": request_id}
    if model is not None:
        metadata["requestedModel"] = model
    return ModelInvocationError(
        "model provider returned a malformed structured response",
        classification=ModelErrorClass.PERMANENT,
        code="malformed_response",
        provider_metadata=metadata,
    )


def _response_metadata(
    requested_model: str,
    provider_model: str,
    request_id: str | None,
    *,
    finish_reason: str,
) -> dict[str, Any]:
    return {
        "provider": "openai",
        "requestedModel": requested_model,
        "providerModel": provider_model,
        "requestId": request_id,
        "finishReason": finish_reason,
    }


def _provider_error_reason(body: bytes) -> tuple[str | None, str]:
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None, "unknown"
    error = document.get("error") if isinstance(document, Mapping) else None
    if not isinstance(error, Mapping):
        return None, "unknown"
    values = {error.get("type"), error.get("code")}
    known = {value for value in values if isinstance(value, str)}
    mappings = {
        "insufficient_quota": ("quota", "quota"),
        "billing_hard_limit_reached": ("billing", "billing"),
        "invalid_api_key": ("authentication", "access"),
        "authentication_error": ("authentication", "access"),
        "permission_denied": ("authorization", "access"),
        "invalid_request_error": ("invalid_request", "request"),
        "context_length_exceeded": ("invalid_request", "tokens"),
        "model_not_found": ("unsupported_model", "model"),
        "unsupported_model": ("unsupported_model", "model"),
        "tokens": ("temporary_throttle", "tokens"),
        "requests": ("temporary_throttle", "requests"),
        "rate_limit_exceeded": ("temporary_throttle", "unknown"),
    }
    for value in sorted(known):
        if value in mappings:
            return mappings[value]
    return None, "unknown"


def _safe_invalid_request_evidence(body: bytes) -> dict[str, Any]:
    """Extract only fixed classifications and a sanitized schema parameter."""

    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return {}
    error = document.get("error") if isinstance(document, Mapping) else None
    if not isinstance(error, Mapping):
        return {}
    error_type = error.get("type")
    error_code = error.get("code")
    schema_codes = {"invalid_json_schema", "invalid_response_format"}
    safe_parameter = _safe_schema_parameter(error.get("param"))
    if error_code not in schema_codes and safe_parameter is None:
        return {}
    evidence: dict[str, Any] = {"providerErrorReason": "invalid_response_format"}
    if error_type == "invalid_request_error":
        evidence["providerErrorType"] = "invalid_request_error"
    if error_code in schema_codes:
        evidence["providerErrorCode"] = error_code
    if safe_parameter is not None:
        evidence["schemaParameter"] = safe_parameter
    return evidence


def _safe_schema_parameter(value: Any) -> str | None:
    """Normalize a provider schema path while redacting dynamic schema names."""

    if not isinstance(value, str):
        return None
    prefixes = ("text.format.schema", "response_format.json_schema.schema")
    prefix = next(
        (candidate for candidate in prefixes if value == candidate or value.startswith(candidate + ".")),
        None,
    )
    if prefix is None:
        return None
    remainder = value[len(prefix):].removeprefix(".")
    if not remainder:
        return prefix
    segments = remainder.split(".")
    structural = {"properties", "items", "required", "anyOf", "oneOf", "allOf", "$defs"}
    rendered: list[str] = []
    redact_next = False
    for segment in segments:
        if not segment or not re.fullmatch(r"[A-Za-z0-9_$-]+", segment):
            return None
        if redact_next:
            rendered.append("<redacted>")
            redact_next = False
        elif segment in structural or segment.isdigit():
            rendered.append(segment)
            redact_next = segment in {"properties", "$defs"}
        else:
            return None
    if redact_next:
        return None
    return ".".join((prefix, *rendered))


def _provider_schema(value: Any) -> Any:
    """Project an AEP schema to the provider-supported structural subset.

    The coordinator still validates the returned value against the complete,
    immutable ResolvedAgent schema. Removing unsupported generation hints here
    never weakens AEP's publication contract.
    """

    if isinstance(value, Mapping):
        projected: dict[str, Any] = {}
        for key, item in value.items():
            if key in _UNSUPPORTED_SCHEMA_KEYWORDS:
                continue
            if key in _SCHEMA_MAP_KEYWORDS and isinstance(item, Mapping):
                projected[str(key)] = {
                    str(name): _provider_schema(schema)
                    for name, schema in item.items()
                }
            else:
                projected[str(key)] = _provider_schema(item)
        return projected
    if isinstance(value, (list, tuple)):
        return [_provider_schema(item) for item in value]
    return value
