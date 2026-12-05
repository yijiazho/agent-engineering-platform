"""Deterministic, provider-neutral selection from immutable Model Resources.

Selection evaluates immutable eligibility and can consult atomic budget admission.
Provider dispatch remains a separate control-plane boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource as SchemaResource

from aep.resource_loader import Resource, ResourceCollection, ResourceRef
from aep.runtime_store import RuntimeObjectStore
from aep.runtime_validation import is_rfc3339_timestamp


class ModelSelectionError(ValueError):
    """Invalid selection configuration or malformed historical evidence."""

    code = "MODEL_SELECTION_CONFIGURATION_INVALID"


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(child) for child in value)
    return deepcopy(value)


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(child) for child in value]
    return deepcopy(value)


@dataclass(frozen=True)
class ModelSelectionDecision(Mapping[str, Any]):
    """Deeply immutable evidence; persistence uses the terminal store contract."""

    _data: Mapping[str, Any]

    @classmethod
    def from_mapping(cls, record: Mapping[str, Any]) -> ModelSelectionDecision:
        value = _thaw(record)
        errors = list(_validator("runtime", "modelselectiondecision").iter_errors(value))
        if errors:
            raise ModelSelectionError(f"invalid selection decision: {errors[0].message}")
        if (value["status"] == "SUCCEEDED") != (value["selectedModelRef"] is not None):
            raise ModelSelectionError("selection status and selected Model disagree")
        if value["selectedModelRef"] is not None:
            selected = value["selectedModelRef"]
            snapshot = value["selectedModelSnapshot"]
            if selected not in value["candidates"] or not isinstance(snapshot, dict):
                raise ModelSelectionError("selected Model is not a recorded candidate")
            if snapshot.get("kind") != selected["kind"] or any(
                snapshot.get("metadata", {}).get(key) != selected[key] for key in ("name", "version")
            ):
                raise ModelSelectionError("selected Model snapshot identity mismatch")
        return cls(_freeze(value))

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def as_dict(self) -> dict[str, Any]:
        return _thaw(self._data)


def _format_checker() -> FormatChecker:
    checker = FormatChecker()
    checker.checkers = dict(checker.checkers)
    checker.checkers["date-time"] = (is_rfc3339_timestamp, ())
    return checker


@cache
def _validator(area: str, name: str) -> Draft202012Validator:
    root = Path(__file__).parents[2] / "schemas"
    registry = Registry()
    schemas = {}
    for folder in ("resources", "runtime"):
        for path in (root / folder / "v1").glob("*.schema.json"):
            schema = json.loads(path.read_text(encoding="utf-8"))
            schemas[(folder, path.stem)] = schema
            registry = registry.with_resource(schema["$id"], SchemaResource.from_contents(schema))
    return Draft202012Validator(
        schemas[(area, name + ".schema")], registry=registry, format_checker=_format_checker()
    )


def _ref(resource: Resource | ResourceRef) -> dict[str, str]:
    ref = resource.ref if isinstance(resource, Resource) else resource
    return {"kind": ref.kind, "name": ref.name, "version": ref.version}


def _require(resources: ResourceCollection, value: Mapping[str, Any], kind: str) -> Resource:
    resource = resources.get(ResourceRef.from_mapping(dict(value)))
    if resource is None or resource.kind != kind:
        raise ModelSelectionError(f"missing {kind} selection dependency")
    return resource


def complete_pricing(spec: Mapping[str, Any]) -> bool:
    pricing = spec.get("pricing")
    if not isinstance(pricing, Mapping) or pricing.get("currency") != "USD":
        return False
    if not isinstance(pricing.get("source"), str) or not pricing["source"].strip():
        return False
    effective = pricing.get("effectiveAt")
    if not isinstance(effective, str) or not is_rfc3339_timestamp(effective):
        return False
    return all(
        isinstance(pricing.get(key), (int, float))
        and not isinstance(pricing[key], bool)
        and isfinite(pricing[key]) and pricing[key] >= 0
        for key in ("inputPerMillionTokens", "outputPerMillionTokens")
    )


def intersect_constraints(scopes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Intersect restrictions; a later declaration never widens an earlier one."""
    result: dict[str, Any] = {}
    for scope in scopes:
        value = _thaw(scope)
        errors = list(_validator("resources", "resource-definitions").evolve(
            schema={"$ref": "https://aep.dev/schemas/resources/v1/resource-definitions.schema.json#/$defs/modelSelectionConstraints"}
        ).iter_errors(value))
        if errors:
            raise ModelSelectionError(f"invalid selection constraints: {errors[0].message}")
        if "maxCostUsd" in value and not isfinite(value["maxCostUsd"]):
            raise ModelSelectionError("maxCostUsd must be finite")
        for key, item in value.items():
            if key in {"requiredCapabilities", "deniedProviders"}:
                result[key] = sorted(set(result.get(key, ())) | set(item))
            elif key == "allowedProviders":
                result[key] = sorted(set(item) & set(result[key])) if key in result else sorted(item)
            elif key == "minContextWindow":
                result[key] = max(result.get(key, item), item)
            else:
                result[key] = min(result.get(key, item), item)
    return result


def validate_selection_resources(
    resources: ResourceCollection,
    *,
    validators: Mapping[str, Draft202012Validator] | None = None,
) -> None:
    """Validate cross-Resource invariants without constructing provider clients."""
    for model in resources.by_kind("Model"):
        validator = validators["Model"] if validators is not None else _validator("resources", "model")
        errors = list(validator.evolve(format_checker=_format_checker()).iter_errors(model.data))
        if errors:
            raise ModelSelectionError(f"invalid Model metadata: {errors[0].message}")
        if model.data["spec"]["provider"] == "openrouter":
            from aep.openrouter_model_provider import validate_openrouter_model_spec

            try:
                validate_openrouter_model_spec(model.data["spec"])
            except ValueError as error:
                raise ModelSelectionError(str(error)) from None
        pricing = model.data["spec"].get("pricing")
        if pricing is not None and any(
            not isfinite(pricing[field])
            for field in ("inputPerMillionTokens", "outputPerMillionTokens")
        ):
            raise ModelSelectionError("Model prices must be finite")
        caps = model.data["spec"].get("capabilities", {})
        if caps.get("maxOutputTokens", 0) > caps.get("contextWindow", float("inf")):
            raise ModelSelectionError("Model maxOutputTokens exceeds contextWindow")
        if model.data["spec"].get("tokenLimit", 0) > caps.get("maxOutputTokens", float("inf")):
            raise ModelSelectionError("Model tokenLimit exceeds capability maxOutputTokens")
        if model.data["spec"].get("tokenLimit", 0) > caps.get("contextWindow", float("inf")):
            raise ModelSelectionError("Model tokenLimit exceeds contextWindow")
    for policy in resources.by_kind("ModelSelectionPolicy"):
        validator = (validators["ModelSelectionPolicy"] if validators is not None
                     else _validator("resources", "modelselectionpolicy"))
        errors = list(validator.evolve(format_checker=_format_checker()).iter_errors(policy.data))
        if errors:
            raise ModelSelectionError(f"invalid ModelSelectionPolicy: {errors[0].message}")
        models = [_require(resources, ref, "Model") for ref in policy.data["spec"]["candidates"]]
        constraints = policy.data["spec"].get("constraints", {})
        if "maxCostUsd" in constraints and not any(complete_pricing(m.data["spec"]) for m in models):
            raise ModelSelectionError("monetary policy requires at least one pinned price source")
    for agent in resources.by_kind("Agent"):
        spec = agent.data["spec"]
        if "modelSelectionRef" not in spec:
            continue
        policy = _require(resources, spec["modelSelectionRef"], "ModelSelectionPolicy")
        if spec["modelRef"] not in policy.data["spec"]["candidates"]:
            raise ModelSelectionError("Agent default Model must appear in policy candidates")


def validate_selection_providers(resources: ResourceCollection, providers: Sequence[str]) -> None:
    """Composition checks every reachable candidate, not just today's winner."""
    supported = set(providers)
    for agent in resources.by_kind("Agent"):
        spec = agent.data["spec"]
        if "modelSelectionRef" not in spec:
            continue
        policy = _require(resources, spec["modelSelectionRef"], "ModelSelectionPolicy")
        for ref in policy.data["spec"]["candidates"]:
            if _require(resources, ref, "Model").data["spec"]["provider"] not in supported:
                raise ModelSelectionError("selection candidate has no configured provider adapter")


def _rejection(spec: Mapping[str, Any], constraints: Mapping[str, Any],
               input_tokens: int | None, output_tokens: int | None) -> tuple[str, str] | None:
    provider = spec["provider"]
    if provider in constraints.get("deniedProviders", ()) or (
        "allowedProviders" in constraints and provider not in constraints["allowedProviders"]
    ):
        return "PROVIDER_DISALLOWED", "provider"
    caps = spec.get("capabilities", {})
    for capability in constraints.get("requiredCapabilities", ()):
        if caps.get(capability) is not True:
            return "CAPABILITY_MISSING", capability
    needed_context = constraints.get("minContextWindow", 0)
    if input_tokens is not None and (needed_context or "contextWindow" in caps):
        needed_context = max(needed_context, input_tokens + (output_tokens or 0))
    if needed_context and caps.get("contextWindow", 0) < needed_context:
        return "CONTEXT_WINDOW_TOO_SMALL", "contextWindow"
    if input_tokens is not None and input_tokens > constraints.get("maxInputTokens", float("inf")):
        return "INPUT_TOKEN_LIMIT_EXCEEDED", "maxInputTokens"
    if output_tokens is not None:
        if output_tokens > constraints.get("maxOutputTokens", float("inf")):
            return "OUTPUT_TOKEN_LIMIT_EXCEEDED", "maxOutputTokens"
        if output_tokens > caps.get("maxOutputTokens", float("inf")):
            return "OUTPUT_TOKEN_LIMIT_EXCEEDED", "capabilities.maxOutputTokens"
        if output_tokens > spec.get("tokenLimit", float("inf")):
            return "OUTPUT_TOKEN_LIMIT_EXCEEDED", "tokenLimit"
    if "maxCostUsd" in constraints:
        if not complete_pricing(spec):
            return "PRICE_UNAVAILABLE", "pricing"
        bounded_input = input_tokens if input_tokens is not None else constraints.get("maxInputTokens")
        if bounded_input is None or output_tokens is None:
            return "PRICE_UNAVAILABLE", "boundedTokenRequirements"
        pricing = spec["pricing"]
        cost = (Decimal(bounded_input) * Decimal(str(pricing["inputPerMillionTokens"]))
                + Decimal(output_tokens) * Decimal(str(pricing["outputPerMillionTokens"]))) / Decimal(1_000_000)
        cost *= spec.get("retryPolicy", {}).get("maxAttempts", 1)
        if cost > Decimal(str(constraints["maxCostUsd"])):
            return "COST_LIMIT_EXCEEDED", "maxCostUsd"
    return None


def select_model(
    resources: ResourceCollection, *, task: Resource, agent: Resource,
    correlation: Mapping[str, Any], created_at: str,
    workflow: Resource | None = None, execution_constraints: Mapping[str, Any] | None = None,
    input_tokens: int | None = None, output_tokens: int | None = None,
    budget_snapshot: Mapping[str, Any] | None = None,
    source_decision: Mapping[str, Any] | None = None, override: bool = False,
    store: RuntimeObjectStore | None = None,
    admit_candidate: Callable[[Resource, int | None], Mapping[str, Any] | None] | None = None,
) -> ModelSelectionDecision:
    """Select the first eligible Model and optionally persist terminal evidence.

    Replay copies the recorded result into new evidence without rerunning the
    algorithm. Explicit overrides evaluate again and retain the source link.
    """
    validate_selection_resources(resources)
    for label, value, minimum in (("input_tokens", input_tokens, 0), ("output_tokens", output_tokens, 1)):
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < minimum):
            raise ModelSelectionError(f"{label} is invalid")
    spec = agent.data["spec"]
    policy = _require(resources, spec["modelSelectionRef"], "ModelSelectionPolicy")
    policy_spec = policy.data["spec"]
    scopes = [{"scope": "Policy", "constraints": policy_spec.get("constraints", {})}]
    for name, resource in (("Workflow", workflow), ("Task", task), ("Agent", agent)):
        if resource is not None:
            scopes.append({"scope": name, "constraints": resource.data["spec"].get("modelSelectionConstraints", {})})
    scopes.append({"scope": "Execution", "constraints": dict(execution_constraints or {})})
    constraints = intersect_constraints([item["constraints"] for item in scopes])
    candidates = deepcopy(policy_spec["candidates"])
    identity = {"taskExecutionId": correlation["taskExecutionId"], "policyRef": _ref(policy),
                "taskRef": _ref(task), "agentRef": _ref(agent), "defaultModelRef": spec["modelRef"],
                "candidates": candidates, "constraints": constraints, "inputTokens": input_tokens,
                "outputTokens": output_tokens, "constraintScopes": scopes,
                "sourceDecisionId": source_decision.get("id") if source_decision else None,
                "override": override, "budgetSnapshot": _thaw(budget_snapshot) if budget_snapshot else None}
    digest = sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()[:24]
    decision_id = "modelselectiondecision-" + digest
    if store is not None:
        prior = store.get(decision_id)
        if prior is not None:
            if prior["provenance"].get("workflowExecutionId") != correlation["workflowExecutionId"]:
                raise ModelSelectionError("selection decision belongs to another execution")
            if prior["selectedModelRef"] is not None:
                pinned = _require(resources, prior["selectedModelRef"], "Model")
                if pinned.data != prior["selectedModelSnapshot"]:
                    raise ModelSelectionError("selected Model differs from pinned evidence")
            return ModelSelectionDecision.from_mapping(prior)
    selected = None
    rejected = []
    selected_output = output_tokens
    selected_input = input_tokens if input_tokens is not None else constraints.get("maxInputTokens")
    budget_rejections = []
    if source_decision is not None and not override:
        source = ModelSelectionDecision.from_mapping(source_decision).as_dict()
        for field, expected in (("taskRef", _ref(task)), ("agentRef", _ref(agent)),
                                ("policyRef", _ref(policy)), ("candidates", candidates),
                                ("constraints", constraints), ("defaultModelRef", spec["modelRef"]),
                                ("budgetFallback", policy_spec.get("budgetFallback", "DENY"))):
            if source[field] != expected:
                raise ModelSelectionError("replay selection inputs changed without explicit override")
        selected = source["selectedModelRef"]
        if input_tokens is not None and input_tokens != source["inputTokens"]:
            raise ModelSelectionError("replay input token requirement changed without explicit override")
        if output_tokens is not None and output_tokens != source["outputTokens"]:
            raise ModelSelectionError("replay output token requirement changed without explicit override")
        if selected is not None:
            model = _require(resources, selected, "Model")
            if model.data != source["selectedModelSnapshot"]:
                raise ModelSelectionError("replay selected Model differs from pinned evidence")
            if admit_candidate is not None:
                denial = admit_candidate(model, source["outputTokens"])
                if denial is not None:
                    budget_rejections.append(denial)
                    selected = None
        rejected = source["rejectedCandidates"]
        if budget_rejections:
            denial = budget_rejections[-1]
            rejected.append({"modelRef": source["selectedModelRef"], "reason": "BUDGET_INSUFFICIENT",
                             "constraint": str(denial.get("dimension", "budget")), "details": dict(denial)})
        selected_output = source["outputTokens"]
        selected_input = source["inputTokens"]
    else:
        for candidate in candidates:
            model = _require(resources, candidate, "Model")
            model_spec = model.data["spec"]
            requested_output = output_tokens if output_tokens is not None else model_spec.get(
                "tokenLimit", constraints.get("maxOutputTokens", model_spec.get("capabilities", {}).get("maxOutputTokens"))
            )
            reason = _rejection(model_spec, constraints, selected_input, requested_output)
            if reason is not None:
                rejected.append({"modelRef": candidate, "reason": reason[0], "constraint": reason[1]})
                continue
            if admit_candidate is not None:
                denial = admit_candidate(model, requested_output)
                if denial is not None:
                    budget_rejections.append(denial)
                    rejected.append({"modelRef": candidate, "reason": "BUDGET_INSUFFICIENT",
                                     "constraint": str(denial.get("dimension", "budget")), "details": dict(denial)})
                    if policy_spec.get("budgetFallback", "DENY") == "DENY":
                        break
                    continue
            selected, selected_output = candidate, requested_output
            break
    model = _require(resources, selected, "Model") if selected else None
    pricing = model.data["spec"].get("pricing") if model else None
    refs = [_ref(task), _ref(agent), _ref(policy), *candidates]
    record = {
        "apiVersion": "aep.dev/v1alpha1", "kind": "ModelSelectionDecision", "id": decision_id,
        "traceId": correlation["traceId"], "createdAt": created_at, "updatedAt": created_at,
        "completedAt": created_at, "taskExecutionId": correlation["taskExecutionId"],
        "provenance": {"actor": "model-selector", "workflowExecutionId": correlation["workflowExecutionId"],
                       "taskExecutionId": correlation["taskExecutionId"], "resourceRefs": list({json.dumps(r, sort_keys=True): r for r in refs}.values())},
        "taskRef": _ref(task), "agentRef": _ref(agent), "policyRef": _ref(policy),
        "defaultModelRef": deepcopy(spec["modelRef"]), "candidates": candidates,
        "constraints": constraints, "constraintScopes": scopes, "rejectedCandidates": rejected,
        "selectedModelRef": selected, "selectedModelSnapshot": deepcopy(model.data) if model else None,
        "pricingIdentity": {"modelRef": selected, "pricing": deepcopy(pricing)} if pricing else None,
        "budgetFallback": policy_spec.get("budgetFallback", "DENY"),
        "inputTokens": selected_input,
        "outputTokens": selected_output,
        "selectionReason": ("REPLAY_REUSED" if source_decision is not None and not override else "DECLARED_ORDER") if selected else "MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE",
        "status": "SUCCEEDED" if selected else "FAILED",
    }
    if budget_snapshot is not None:
        record["budgetSnapshot"] = _thaw(budget_snapshot)
    if budget_rejections:
        record["selectionReason"] = "BUDGET_CONSTRAINED" if selected else (
            "BUDGET_INSUFFICIENT_FOR_ALL_CANDIDATES" if policy_spec.get("budgetFallback") == "LOWER_PRIORITY_ONLY"
            else "BUDGET_INSUFFICIENT")
        record["budgetRejections"] = _thaw(budget_rejections)
    if source_decision is not None:
        record["sourceDecisionId"] = source_decision["id"]
    decision = ModelSelectionDecision.from_mapping(record)
    if store is not None:
        decision = ModelSelectionDecision.from_mapping(store.create(decision.as_dict(), deterministic_key=decision_id))
    return decision
