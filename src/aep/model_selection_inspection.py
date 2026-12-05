"""Allowlisted presentation of persisted model-selection evidence.

No Resource loading, provider calls, or selection algorithms belong here.
"""

from collections.abc import Mapping
from copy import deepcopy
from math import isfinite
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def fields(value: Any, names: str) -> dict[str, Any]:
    """Copy only scalar evidence fields, never arbitrary nested provider data."""
    if not isinstance(value, Mapping):
        return {}
    return {key: item for key in names.split() if key in value
            and (isinstance(item := value[key], (str, bool)) or item is None
                 or isinstance(item, (int, float)) and isfinite(item))}


def reference(value: Any) -> dict[str, Any] | None:
    return fields(value, "kind name version") or None


def numbers(value: Any, names: str) -> dict[str, Any]:
    return {key: item for key, item in fields(value, names).items()
            if isinstance(item, (int, float)) and not isinstance(item, bool)}


def constraints(value: Any) -> dict[str, Any]:
    result = numbers(value, "minContextWindow maxInputTokens maxOutputTokens maxCostUsd")
    if isinstance(value, Mapping):
        for key in ("requiredCapabilities", "allowedProviders", "deniedProviders"):
            if isinstance(items := value.get(key), (list, tuple)):
                result[key] = [item for item in items if isinstance(item, str)]
    return result


def pricing(value: Any) -> dict[str, Any] | None:
    result = fields(value, "currency inputPerMillionTokens outputPerMillionTokens source effectiveAt")
    source = result.get("source")
    if isinstance(source, str) and "://" in source:
        try:
            uri = urlsplit(source)
            result["source"] = urlunsplit((uri.scheme, uri.netloc.rsplit("@", 1)[-1], uri.path, "", ""))
        except ValueError:
            result["source"] = "[REDACTED]"
    return result or None


def budget_rule(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    result = fields(value, "allowed reason budgetReason dimension scope internalScope limit consumed reserved remaining required sticky decidedAt modelSelectionDecisionId effectiveOutputTokenLimit estimatedInputTokens")
    if "resourceRef" in value:
        result["resourceRef"] = reference(value["resourceRef"])
    if "minimumRequirement" in value:
        result["minimumRequirement"] = fields(value["minimumRequirement"], "inputTokens outputTokens providerAttempts costUsd")
    return result


def provider_evidence(value: Any) -> dict[str, Any]:
    rate_fields = "httpStatus retryAfterMs limitRequests remainingRequests limitTokens remainingTokens resetRequestsMs resetTokensMs estimatedInputTokens outputTokenAllowance reservedTokens coordinatorDelayMs delayMs"
    result = fields(value, "provider requestedModel providerModel modelIdentityStatus modelDivergence inferenceProvider providerIdentityStatus requestedInferenceEndpoint requestId finishReason retryDecision errorCode retryEligibleAt quotaReserved costSource providerErrorReason rateLimitScope limitSource delaySource retryAfterReceived")
    result.update(numbers(value, "attemptCount cachedInputTokens reasoningOutputTokens " + rate_fields))
    attempts = value.get("attempts") if isinstance(value, Mapping) else None
    if isinstance(attempts, (list, tuple)):
        result["attempts"] = [{**fields(item, "code requestId retryDecision delaySource retryEligibleAt quotaReserved providerErrorReason rateLimitScope limitSource retryAfterReceived"),
                               **numbers(item, "attempt " + rate_fields)} for item in attempts]
    return result


def charge(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    result = fields(value, "invocationCount unreconciledDispatchedAttempts inputTokens outputTokens latencyMs costUsd costStatus provider model chargedAt effectiveOutputTokenLimit")
    # A missing or unavailable cost is never presented as known zero spend.
    if result.get("costStatus") == "UNAVAILABLE":
        result["costUsd"] = None
    remaining = value.get("remaining")
    if isinstance(remaining, Mapping):
        dimensions = "maxModelInvocations maxInputTokens maxOutputTokens maxElapsedMs maxCostUsd"
        result["remaining"] = {}
        for scope in ("workflow", "task", "agent"):
            section = remaining.get(scope)
            if not isinstance(section, Mapping):
                continue
            projected = {name: numbers(section[name], dimensions)
                         for name in ("consumed", "reserved", "remaining") if name in section}
            configured = section.get("configured")
            if isinstance(configured, Mapping):
                projected["configured"] = {
                    dimension: {**fields(rule, "value scope"),
                                **({"resourceRef": reference(rule["resourceRef"])} if "resourceRef" in rule else {})}
                    for dimension in dimensions.split()
                    if isinstance(rule := configured.get(dimension), Mapping)
                }
            result["remaining"][scope] = projected
    return result


def invocation(value: Mapping[str, Any]) -> dict[str, Any]:
    config = value.get("modelConfiguration", {})
    config = config if isinstance(config, Mapping) else {}
    config_identity = fields(config, "model provider")
    metadata = provider_evidence(value.get("providerMetadata", {}))
    requested = config_identity.get("model") or metadata.get("requestedModel")
    actual = metadata.get("providerModel")
    actual_provider = metadata.get("inferenceProvider")
    routing = config.get("providerRouting", {})
    routing = routing if isinstance(routing, Mapping) else {}
    amount = value.get("cost")
    known = isinstance(amount, (int, float)) and not isinstance(amount, bool) and isfinite(amount)
    fidelity = value.get("costSource", "EXACT" if known else "UNAVAILABLE")
    if not known or fidelity not in {"EXACT", "CONFIGURED", "ESTIMATED"}:
        amount, fidelity = None, "UNAVAILABLE"
    return {
        **fields(value, "id status agentInvocationId modelSelectionDecisionId effectiveOutputTokenLimit effectiveProviderAttemptLimit"),
        "modelRef": reference(value.get("modelRef")),
        "identity": {"requestedModel": requested, "gateway": config_identity.get("provider") or metadata.get("provider"),
            "configuredInferenceEndpoint": fields(routing, "endpoint").get("endpoint") or metadata.get("requestedInferenceEndpoint"),
            "reportedModel": actual, "reportedModelState": "REPORTED" if actual else "UNAVAILABLE",
            "reportedProvider": actual_provider, "reportedProviderState": "REPORTED" if actual_provider else "UNAVAILABLE",
            "modelDivergence": metadata.get("modelDivergence", actual != requested if actual and requested else None)},
        "configuredBounds": {**fields(config, "tokenLimit timeoutMs"),
                             "maxProviderAttempts": fields(config.get("retryPolicy"), "maxAttempts").get("maxAttempts", 1)},
        "providerEvidence": metadata,
        "tokenUsage": numbers(value.get("tokenUsage"), "input output"),
        "cost": {"amount": amount, "fidelity": fidelity},
        "reconciliation": charge(value.get("budgetCharge")),
    }


def decision(value: Mapping[str, Any], *, task: Mapping[str, Any], models: list[Mapping[str, Any]]) -> dict[str, Any]:
    identity = value.get("pricingIdentity")
    snapshot = value.get("budgetSnapshot", {})
    snapshot = snapshot if isinstance(snapshot, Mapping) else {}
    admission = task.get("modelAdmission", {})
    admission = admission if isinstance(admission, Mapping) else {}
    reservation = admission.get("reservation", {}) if admission.get("modelSelectionDecisionId") == value["id"] else {}
    reserved = admission.get("reserved", {}) if reservation else {}
    rejection = task.get("modelAdmissionRejection") or task.get("budgetDecision")
    selected = value.get("selectedModelSnapshot", {})
    selected = selected if isinstance(selected, Mapping) else {}
    config = selected.get("spec", {})
    config = config if isinstance(config, Mapping) else {}
    result = {
        **fields(value, "id kind status taskExecutionId selectionReason budgetFallback inputTokens outputTokens sourceDecisionId createdAt completedAt"),
        "policyRef": reference(value.get("policyRef")),
        "declaredDefaultModelRef": reference(value.get("defaultModelRef")),
        "selectedModelRef": reference(value.get("selectedModelRef")),
        "selectedConfiguration": {**fields(config, "provider model tokenLimit timeoutMs"),
                                  "providerRouting": fields(config.get("providerRouting"), "endpoint")},
        "candidates": [reference(item) for item in value.get("candidates", ())],
        "constraints": constraints(value.get("constraints")),
        "constraintScopes": [{**fields(scope, "scope"), "constraints": constraints(scope.get("constraints"))}
                             for scope in value.get("constraintScopes", ()) if isinstance(scope, Mapping)],
        "rejectedCandidates": [{"modelRef": reference(item.get("modelRef")),
            **fields(item, "reason constraint"), "budgetRule": budget_rule(item.get("details"))}
            for item in value.get("rejectedCandidates", ()) if isinstance(item, Mapping)],
        "pricingIdentity": {"modelRef": reference(identity.get("modelRef")), "pricing": pricing(identity.get("pricing"))} if isinstance(identity, Mapping) else None,
        "admission": {"allowance": fields(snapshot.get("allowance"), "configuredOutputTokenLimit configuredProviderAttempts effectiveOutputTokenLimit effectiveProviderAttemptLimit estimatedInputTokens reservedOutputTokens reservedCostUsd"),
            "reservation": fields(reserved, "modelInvocations inputTokens outputTokens costUsd"),
            "decision": budget_rule(reservation.get("decision")) if isinstance(reservation, Mapping) else None,
            "rejection": budget_rule(rejection)},
        "modelInvocations": [invocation(item) for item in models],
    }
    result["causalChain"] = [
        {"stage": "SELECTION", "policyRef": reference(value.get("policyRef")), "decisionId": value["id"], "reason": value.get("selectionReason")},
        {"stage": "ADMISSION", **deepcopy(result["admission"])},
    ]
    for item in result["modelInvocations"]:
        result["causalChain"].extend([
            {"stage": "MODEL_INVOCATION", "modelInvocationId": item.get("id"),
             **deepcopy({key: item[key] for key in ("status", "identity", "configuredBounds", "providerEvidence") if key in item})},
            {"stage": "PROVIDER_USAGE", "modelInvocationId": item.get("id"),
             "tokenUsage": deepcopy(item["tokenUsage"]), "cost": deepcopy(item["cost"])},
            {"stage": "RECONCILIATION", "modelInvocationId": item.get("id"), "charge": deepcopy(item["reconciliation"])},
        ])
    return result
