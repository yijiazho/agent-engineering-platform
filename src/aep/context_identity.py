"""Stable identity for a ContextPackage's reproducible input payload."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from typing import Any


_IDENTITY_FIELDS = (
    "taskRef", "repositoryRevision", "elements", "tokenBudget", "selection",
    "tokenCount", "tokenEstimate", "truncation",
)


def context_identity(context: Mapping[str, Any]) -> str:
    """Hash context inputs while excluding execution-specific ownership fields."""
    identity = {
        field: _stable_context_value(context[field], (field,))
        for field in _IDENTITY_FIELDS if field in context
    }
    _normalize_intent_artifacts(identity, context)
    encoded = json.dumps(
        identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalize_intent_artifacts(identity: dict[str, Any], context: Mapping[str, Any]) -> None:
    """Compare intent evidence by payload and reference edges, not runtime IDs.

    Only known v1/v2 payloads are eligible. References outside the included bundle
    stay exact, as do malformed digest bindings and unknown contract versions.
    This projection never changes the persisted ContextPackage or artifacts.
    """
    contracts = {"INTENT_CONTRACT", "PLANNING_ASSESSMENT", "FOLLOWUP_PROPOSAL",
                 "GROUNDED_CONTEXT", "OUTCOME_PLAN", "INTERPRETATION_ASSESSMENT"}
    artifacts = {}
    for index, element in enumerate(context.get("elements", [])):
        if element.get("type") != "artifact":
            continue
        content = element.get("content", {})
        if not isinstance(content, Mapping):
            continue
        metadata, payload = content.get("metadata", {}), content.get("content")
        if not isinstance(metadata, Mapping) or not isinstance(payload, Mapping):
            continue
        kind = payload.get("contractType")
        if not (payload.get("schemaVersion") == "1.0.0" and kind != "INTERPRETATION_ASSESSMENT" or
                payload.get("schemaVersion") == "2.0.0" and kind in {"INTENT_CONTRACT", "GROUNDED_CONTEXT", "OUTCOME_PLAN", "INTERPRETATION_ASSESSMENT"}):
            continue
        if kind not in contracts or metadata.get("artifactType") != (
                "EVALUATION_REPORT" if kind in {"PLANNING_ASSESSMENT", "INTERPRETATION_ASSESSMENT"} else kind):
            continue
        encoded = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode("utf-8")
        address = "sha256:" + hashlib.sha256(encoded).hexdigest()
        if metadata.get("contentAddress") != address:
            continue
        artifacts[metadata["id"]] = (index, address, f"intent-artifact-{index}")
    intent_route = any(isinstance(element.get("content"), Mapping) and
                       isinstance(element["content"].get("spec"), Mapping) and
                       element["content"]["spec"].get("executionContract") in {"intent-grounded/v1", "intent-grounded/v2"}
                       for element in context.get("elements", []))
    from aep.proposal_repair import contract
    repair_route = any(element.get("type") == "task" and
        contract(element.get("content", {}).get("spec", {})) is not None and
        "proposalRepair" in element.get("content", {}).get("spec", {}) for element in context.get("elements", []))
    if not artifacts and not intent_route and not repair_route:
        return
    for element in identity.get("elements", []) if repair_route else []:
        feedback = element.get("content", {}).get("proposalRepair")
        if isinstance(feedback, dict) and feedback.get("phase") in {"ANALYSIS", "PLANNING"}:
            # Handler ownership/digest checks authenticate the original report.
            # Context identity retains its proposal/findings/configuration, not
            # IDs and addresses containing the source execution's ownership.
            for field in ("parentTaskExecutionId", "feedbackTaskExecutionId", "assessmentId", "assessmentDigest"):
                feedback.pop(field, None)

    def reference(value):
        if isinstance(value, dict):
            binding = artifacts.get(value.get("artifactId"))
            if binding and value.get("contentDigest") == binding[1]:
                value["artifactId"] = binding[2]
                value["contentDigest"] = binding[2]
            for item in value.values():
                reference(item)
        elif isinstance(value, list):
            for item in value:
                reference(item)

    for index, address, alias in artifacts.values():
        element = identity["elements"][index]
        metadata = element["content"]["metadata"]
        payload = element["content"]["content"]
        for field in ("traceId", "taskExecutionId"):
            metadata.pop(field, None)
        if "evaluationResultIds" in metadata:
            metadata["evaluationResultIds"] = ["evaluation" for _ in metadata["evaluationResultIds"]]
        metadata["contentAddress"] = alias
        workflow_id = payload.pop("workflowExecutionId", None)
        payload.pop("taskExecutionId", None)
        if payload.get("schemaVersion") == "2.0.0" and payload.get("contractType") == "INTERPRETATION_ASSESSMENT":
            payload.pop("invocationId", None)
        reference(payload)
        if "proposalIds" in payload:
            payload["proposalIds"] = [artifacts[p][2] if p in artifacts else p for p in payload["proposalIds"]]
        limits = payload.get("limits", {})
        if limits.get("budgetLedgerId") == "budget-" + str(workflow_id):
            limits["budgetLedgerId"] = "workflow-budget"
        original_refs = context["elements"][index].get("provenance", {}).get("inputArtifactRefs", [])
        projected_refs = element.get("provenance", {}).get("inputArtifactRefs", [])
        for original, ref in zip(original_refs, projected_refs, strict=True):
            binding = artifacts.get(original.get("generatedArtifactId"))
            if binding and original.get("contentAddress") == binding[1]:
                ref["generatedArtifactId"] = binding[2]
                ref["contentAddress"] = binding[2]
            elif "generatedArtifactId" in original:
                ref["generatedArtifactId"] = original["generatedArtifactId"]
    # Runtime ownership changes the encoded sizes of request/grounding elements
    # too. Estimates are derived from the already-compared content; selection,
    # budgets, truncation, and the estimator algorithm remain part of identity.
    for element in identity.get("elements", []):
        element.pop("tokenCount", None)
    identity.pop("tokenCount", None)
    estimate = identity.get("tokenEstimate", {})
    estimate.pop("count", None)
    for category in estimate.get("breakdown", {}).values():
        category.pop("tokenCount", None)


def _stable_context_value(value: Any, path: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if path[-1:] == ("retrieval",) and key == "snapshotCreatedAt":
                continue
            if path[-1:] == ("provenance",) and key in {
                "traceId", "workflowExecutionId", "taskExecutionId",
            }:
                continue
            if path[-2:] == ("content", "metadata") and key in {
                "id", "createdAt", "updatedAt",
            }:
                continue
            if path[-1:] == ("inputArtifactRefs",) and key == "generatedArtifactId":
                continue
            result[key] = _stable_context_value(item, (*path, key))
        return result
    if isinstance(value, (list, tuple)):
        return [_stable_context_value(item, path) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"context identity contains non-JSON value {type(value).__name__}")
