"""Safe, deterministic inspection of persisted AEP runtime evidence."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from aep.approval import ApprovalAuthorizationError, ApprovalError, ApprovalGate
from aep.execution_replay import ExecutionReplayService, ReplayError
from aep.execution_budgets import budget_evidence
from aep.context_identity import context_identity
from aep.runtime_store import DurableJsonRuntimeObjectStore, RuntimeStoreError
from aep.evaluation_suites import EvaluationSuiteError, load_suite, run_suite
from aep.experiments import ExperimentError, load_experiment, run_experiment


KIND_COMMANDS = {
    "executions": "WorkflowExecution", "tasks": "TaskExecution",
    "contexts": "ContextPackage", "invocations": None,
    "artifacts": "GeneratedArtifact", "evaluations": "EvaluationResult",
    "policy-decisions": "PolicyDecision", "approvals": "Approval",
}
INVOCATION_KINDS = {"AgentInvocation", "ModelInvocation", "ToolInvocation"}
SENSITIVE_FIELDS = frozenset({"content", "output", "input", "payload", "body", "prompt", "credentials", "token", "secret"})
TASK_REFERENCE_FIELDS = {
    "contextPackageId": "ContextPackage", "resolvedAgentId": "ResolvedAgent",
    "agentInvocationIds": "AgentInvocation", "toolInvocationIds": "ToolInvocation",
    "generatedArtifactIds": "GeneratedArtifact", "evaluationResultIds": "EvaluationResult",
    "policyDecisionIds": "PolicyDecision", "dependencyTaskExecutionIds": "TaskExecution",
}
NESTED_REFERENCE_FIELDS = {
    "AgentInvocation": {
        "modelInvocationIds": ("ModelInvocation", True),
        "toolInvocationIds": ("ToolInvocation", True),
    },
    "ToolInvocation": {"policyDecisionId": ("PolicyDecision", True)},
    "GeneratedArtifact": {
        "evaluationResultIds": ("EvaluationResult", False),
        "policyDecisionIds": ("PolicyDecision", False),
    },
    "PolicyDecision": {
        "generatedArtifactIds": ("GeneratedArtifact", False),
        "evaluationResultIds": ("EvaluationResult", False),
        "priorPolicyDecisionIds": ("PolicyDecision", False),
    },
}


class InspectionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ArgumentParser(argparse.ArgumentParser):
    _json_errors_default = False

    def __init__(self, *args: Any, json_errors: bool | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._json_errors = self._json_errors_default if json_errors is None else json_errors

    def error(self, message: str) -> None:
        if self._json_errors:
            raise InspectionError("INVALID_ARGUMENT", message)
        super().error(message)


class RuntimeEvidenceReader:
    """Read the durable checkpoint directly, without starting a runtime worker."""

    def __init__(self, state_file: Path | str) -> None:
        self._state_file = Path(state_file)

    def objects(self) -> dict[str, dict[str, Any]]:
        if not self._state_file.is_file():
            raise InspectionError("RUNTIME_STORE_NOT_FOUND", "runtime checkpoint was not found")
        try:
            value = json.loads(self._state_file.read_text(encoding="utf-8"))
            objects = value["objects"]
        except (OSError, ValueError, KeyError, TypeError):
            raise InspectionError("RUNTIME_STORE_INVALID", "runtime checkpoint is malformed") from None
        if not isinstance(objects, Mapping) or not all(
            isinstance(key, str) and isinstance(item, Mapping) for key, item in objects.items()
        ):
            raise InspectionError("RUNTIME_STORE_INVALID", "runtime checkpoint is malformed")
        return {key: deepcopy(dict(item)) for key, item in objects.items()}


class ExecutionInspector:
    def __init__(self, objects: Mapping[str, Mapping[str, Any]]) -> None:
        self._objects = {key: deepcopy(dict(value)) for key, value in objects.items()}

    def show(self, object_id: str, expected_kind: str | None, *, unsafe: bool = False) -> dict[str, Any]:
        value = self._get(object_id)
        if expected_kind is not None and value.get("kind") != expected_kind:
            raise InspectionError("RUNTIME_KIND_MISMATCH", "runtime object has an unexpected kind")
        if expected_kind is None and value.get("kind") not in INVOCATION_KINDS:
            raise InspectionError("RUNTIME_KIND_MISMATCH", "runtime object is not an invocation")
        if value.get("kind") == "WorkflowExecution":
            return self.execution(object_id, unsafe=unsafe)
        return self._safe(value, unsafe=unsafe)

    def list_executions(self, *, status: str | None = None) -> dict[str, Any]:
        """Return deterministic, safe execution discovery records."""

        if status is not None and not status.strip():
            raise InspectionError("INVALID_STATUS_FILTER", "status filter must be a non-empty string")
        executions = [
            value for value in self._objects.values()
            if value.get("kind") == "WorkflowExecution"
            and (status is None or value.get("status") == status)
        ]
        return {"workflowExecutions": [self._safe(_summary(value), unsafe=False) for value in _ordered(executions)]}

    def list_approvals(self, *, status: str | None = None) -> dict[str, Any]:
        """Return deterministic, safe approval discovery records."""

        if status is not None and not status.strip():
            raise InspectionError("INVALID_STATUS_FILTER", "status filter must be a non-empty string")
        approvals = [
            value for value in self._objects.values()
            if value.get("kind") == "Approval"
            and (status is None or value.get("status") == status)
        ]
        return {"approvals": [self._safe(_summary(value), unsafe=False) for value in _ordered(approvals)]}

    def execution(self, execution_id: str, *, unsafe: bool = False) -> dict[str, Any]:
        workflow = self._get(execution_id)
        if workflow.get("kind") != "WorkflowExecution":
            raise InspectionError("RUNTIME_KIND_MISMATCH", "runtime object is not a WorkflowExecution")
        task_ids = workflow.get("taskExecutionIds", [])
        if not isinstance(task_ids, list):
            raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "WorkflowExecution task references are malformed")
        tasks = [self._reference(item, "TaskExecution") for item in task_ids]
        for task in tasks:
            task_value = self._get(str(task["id"]))
            self._validate_owner(task_value, workflow, task_id=None)
            self._validate_task_references(task_value, workflow)
            task["budget"] = _task_budget_summary(workflow, task_value)
        tasks.extend(_blocked_plan_nodes(workflow, [self._get(str(task["id"])) for task in tasks]))
        related = [item for item in self._objects.values() if _belongs_to_workflow(item, execution_id)]
        workflow_output = deepcopy(workflow)
        replay_provenance = workflow_output.get("replayProvenance")
        if isinstance(replay_provenance, dict):
            replay_provenance["newRuntimeEvidence"] = sorted(
                (
                    {"kind": str(item["kind"]), "id": str(item["id"])}
                    for item in related
                    if item.get("kind") != "ExecutionEvent"
                    and isinstance(item.get("kind"), str)
                    and isinstance(item.get("id"), str)
                ),
                key=lambda item: (item["kind"], item["id"]),
            )
        return self._safe({
            "workflowExecution": workflow_output,
            "elapsed": _elapsed(workflow),
            "budget": _workflow_budget_summary(workflow),
            "tasks": tasks,
            "relatedObjects": [_summary(item) for item in _ordered(related)],
        }, unsafe=unsafe)

    def explain(self, execution_id: str) -> dict[str, Any]:
        execution = self._get(execution_id)
        if execution.get("kind") != "WorkflowExecution":
            raise InspectionError("RUNTIME_KIND_MISMATCH", "runtime object is not a WorkflowExecution")
        self.execution(execution_id)
        related = _ordered(item for item in self._objects.values() if _belongs_to_workflow(item, execution_id))
        approvals = [item for item in related if item.get("kind") == "Approval"]
        policies = [item for item in related if item.get("kind") == "PolicyDecision"]
        denials = [item for item in policies if item.get("decision") == "DENY"]
        required = [item for item in policies if item.get("decision") == "REQUIRE_APPROVAL"]
        approval_by_policy = {item.get("policyDecisionId"): item for item in approvals}
        unresolved = [item for item in required if approval_by_policy.get(item.get("id"), {}).get("status") in (None, "PENDING")]
        rejected = [approval_by_policy[item.get("id")] for item in required if approval_by_policy.get(item.get("id"), {}).get("status") in ("REJECTED", "EXPIRED")]
        effective_tasks = _effective_tasks(related)
        effective_ids = {item["id"] for item in effective_tasks}
        failed_tasks = [item for item in effective_tasks if item.get("status") == "FAILED"]
        failed_evaluations = [item for item in related if item.get("kind") == "EvaluationResult" and item.get("outcome") == "FAIL" and item.get("taskExecutionId") in effective_ids]
        blocked = [item for item in effective_tasks if item.get("status") in {"PENDING", "QUEUED"} and any(
            self._objects.get(dependency_id, {}).get("status") == "FAILED"
            for dependency_id in item.get("dependencyTaskExecutionIds", ())
        )]
        blocked.extend(_blocked_plan_nodes(execution, effective_tasks))
        budget_blocked = [
            item for item in effective_tasks
            if isinstance(item.get("budgetDecision"), Mapping)
            and item["budgetDecision"].get("allowed") is False
        ]
        if denials:
            decisive, outcome, reason = denials[0], "DENIED", str(denials[0].get("reason", "policy denied action"))
        elif rejected:
            decisive, outcome, reason = rejected[0], "DENIED", f"approval {str(rejected[0].get('status')).lower()}"
        elif unresolved:
            approval = approval_by_policy.get(unresolved[0].get("id"))
            decisive, outcome, reason = approval or unresolved[0], "APPROVAL_PENDING", "policy requires approval"
        elif budget_blocked:
            decision = budget_blocked[0]["budgetDecision"]
            decisive = budget_blocked[0]
            outcome = "BUDGET_BLOCKED"
            reason = str(decision.get("message", "execution budget exhausted"))
        elif execution.get("status") == "SUCCEEDED":
            decisive, outcome, reason = execution, "SUCCEEDED", "all recorded tasks completed successfully"
        elif blocked:
            decisive, outcome, reason = blocked[0], "BLOCKED", "a prerequisite task failed"
        elif failed_evaluations:
            decisive, outcome, reason = failed_evaluations[0], "FAILED", "evaluation failed"
        elif failed_tasks:
            decisive, outcome, reason = failed_tasks[0], "FAILED", "task execution failed"
        else:
            decisive, outcome, reason = execution, str(execution.get("status", "UNKNOWN")), "workflow has no more specific terminal evidence"
        return {"workflowExecutionId": execution_id, "outcome": outcome, "reason": reason,
                "decisiveEvidence": self._safe(_summary(decisive), unsafe=False), "evidence": self._safe(decisive, unsafe=False)}

    def _get(self, object_id: str) -> dict[str, Any]:
        if not isinstance(object_id, str) or not object_id.strip():
            raise InspectionError("INVALID_IDENTIFIER", "identifier must be a non-empty string")
        value = self._objects.get(object_id)
        if value is None:
            raise InspectionError("RUNTIME_OBJECT_NOT_FOUND", "runtime object was not found")
        if value.get("id") != object_id or not isinstance(value.get("kind"), str):
            raise InspectionError("RUNTIME_OBJECT_MALFORMED", "runtime object is malformed")
        return value

    def _reference(self, object_id: Any, kind: str) -> dict[str, Any]:
        if not isinstance(object_id, str):
            raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "runtime reference is malformed")
        try:
            value = self._get(object_id)
        except InspectionError as error:
            if error.code == "RUNTIME_OBJECT_NOT_FOUND":
                raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "task runtime reference was not found") from None
            raise
        if value.get("kind") != kind:
            raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "runtime reference has an unexpected kind")
        return _summary(value)

    def _validate_task_references(self, task: Mapping[str, Any], workflow: Mapping[str, Any]) -> None:
        for field, kind in TASK_REFERENCE_FIELDS.items():
            value = task.get(field)
            if value is None:
                continue
            references = value if field.endswith("Ids") else [value]
            if not isinstance(references, list):
                raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "task runtime reference is malformed")
            for object_id in references:
                self._reference(object_id, kind)
                referenced = self._get(object_id)
                owner_task_id = None if kind == "TaskExecution" else str(task["id"])
                self._validate_owner(referenced, workflow, task_id=owner_task_id)
                if kind == "AgentInvocation":
                    self._validate_agent_invocation_bindings(referenced, task, workflow)
                self._validate_nested_references(referenced, workflow, owner_task_id, visited=set())

    def _validate_agent_invocation_bindings(
        self, invocation: Mapping[str, Any], task: Mapping[str, Any], workflow: Mapping[str, Any]
    ) -> None:
        for field, kind in (("resolvedAgentId", "ResolvedAgent"), ("contextPackageId", "ContextPackage")):
            reference_id = invocation.get(field)
            self._reference(reference_id, kind)
            referenced = self._get(reference_id)
            self._validate_owner(referenced, workflow, task_id=str(task["id"]))
            if task.get(field) != reference_id:
                raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "AgentInvocation binding differs from its task")

    def _validate_nested_references(
        self,
        value: Mapping[str, Any],
        workflow: Mapping[str, Any],
        task_id: str | None,
        *,
        visited: set[str],
    ) -> None:
        object_id = value.get("id")
        if not isinstance(object_id, str) or object_id in visited:
            return
        visited.add(object_id)
        for field, (kind, task_owned) in NESTED_REFERENCE_FIELDS.get(str(value.get("kind")), {}).items():
            references = value.get(field)
            if references is None:
                continue
            if field.endswith("Ids"):
                if not isinstance(references, list):
                    raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "nested runtime reference is malformed")
                reference_ids = references
            else:
                reference_ids = [references]
            for reference_id in reference_ids:
                self._reference(reference_id, kind)
                referenced = self._get(reference_id)
                referenced_task_id = task_id if task_owned else None
                self._validate_owner(referenced, workflow, task_id=referenced_task_id)
                self._validate_nested_references(referenced, workflow, referenced_task_id, visited=visited)

    def _validate_owner(self, value: Mapping[str, Any], workflow: Mapping[str, Any], *, task_id: str | None) -> None:
        provenance = value.get("provenance")
        workflow_id = value.get("workflowExecutionId") or (provenance.get("workflowExecutionId") if isinstance(provenance, Mapping) else None)
        trace_id = value.get("traceId")
        if workflow_id != workflow.get("id") or trace_id != workflow.get("traceId"):
            if self._is_reused_source_context(value, workflow, task_id=task_id):
                return
            raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "runtime reference belongs to another execution")
        if task_id is None:
            return
        owner_task_id = value.get("taskExecutionId") or (provenance.get("taskExecutionId") if isinstance(provenance, Mapping) else None)
        if owner_task_id != task_id:
            raise InspectionError("RUNTIME_REFERENCE_MALFORMED", "runtime reference belongs to another task")

    def _is_reused_source_context(
        self,
        value: Mapping[str, Any],
        workflow: Mapping[str, Any],
        *,
        task_id: str | None,
    ) -> bool:
        source_id = workflow.get("sourceExecutionId")
        replay = workflow.get("replayProvenance")
        replay_contexts = replay.get("contextIdentities") if isinstance(replay, Mapping) else None
        context_provenance = value.get("provenance")
        context_workflow_id = value.get("workflowExecutionId") or (
            context_provenance.get("workflowExecutionId")
            if isinstance(context_provenance, Mapping) else None
        )
        if (
            value.get("kind") != "ContextPackage"
            or not isinstance(source_id, str)
            or not isinstance(replay, Mapping)
            or replay.get("contextPackages") != "reuse"
            or not isinstance(replay_contexts, list)
            or context_workflow_id != source_id
        ):
            return False
        identities = [
            item.get("identity") for item in replay_contexts
            if isinstance(item, Mapping)
            and item.get("sourceContextPackageId") == value.get("id")
        ]
        try:
            if not identities or context_identity(value) not in identities:
                return False
        except (TypeError, ValueError):
            return False
        source = self._objects.get(source_id)
        source_task_ids = source.get("taskExecutionIds") if isinstance(source, Mapping) else None
        if (
            not isinstance(source, Mapping)
            or source.get("kind") != "WorkflowExecution"
            or value.get("traceId") != source.get("traceId")
            or not isinstance(source_task_ids, list)
        ):
            return False
        source_task_id = value.get("taskExecutionId") or context_provenance.get("taskExecutionId")
        source_task = self._objects.get(source_task_id) if isinstance(source_task_id, str) else None
        if (
            not isinstance(source_task, Mapping)
            or source_task.get("kind") != "TaskExecution"
            or source_task.get("workflowExecutionId") != source_id
            or source_task_id not in source_task_ids
            or source_task.get("contextPackageId") != value.get("id")
            or value.get("taskRef") != source_task.get("taskRef")
        ):
            return False
        if task_id is None:
            return True
        replay_task = self._objects.get(task_id)
        return (
            isinstance(replay_task, Mapping)
            and replay_task.get("workflowExecutionId") == workflow.get("id")
            and replay_task.get("contextPackageId") == value.get("id")
            and replay_task.get("taskRef") == value.get("taskRef")
        )

    def _safe(self, value: Any, *, unsafe: bool) -> Any:
        if isinstance(value, Mapping):
            if unsafe:
                return {str(key): self._safe(item, unsafe=True) for key, item in value.items()}
            safe = {}
            for key, item in value.items():
                key = str(key)
                if key == "comparisons" and isinstance(item, Mapping):
                    # These keys are operator-authored arm labels, not evidence fields.
                    safe[key] = {str(label): self._safe(comparison, unsafe=False) for label, comparison in item.items()}
                elif key == "definitionRetrieval" and isinstance(item, Mapping) and item.get("mode") == "ISSUE":
                    # Issue identifiers are event content, including copies in
                    # ambiguity and per-candidate selection provenance.
                    report = dict(item)
                    for field in ("identifiers", "ambiguousIdentifiers"):
                        if field in report:
                            report[field] = "[REDACTED]"
                    if "outcomes" in report:
                        outcomes = report["outcomes"]
                        report["outcomes"] = [
                            {**outcome, "selectionReasons": "[REDACTED]"}
                            if isinstance(outcome, Mapping) else "[REDACTED]"
                            for outcome in outcomes
                        ] if isinstance(outcomes, (list, tuple)) else "[REDACTED]"
                    safe[key] = self._safe(report, unsafe=False)
                else:
                    safe[key] = "[REDACTED]" if _is_sensitive_key(key) else self._safe(item, unsafe=False)
            reasons = _context_selection_reasons(value)
            if reasons is not None:
                safe["selectionReasons"] = reasons
            return safe
        if isinstance(value, list):
            return [self._safe(item, unsafe=unsafe) for item in value]
        return deepcopy(value)

    def safe_output(self, value: Any, *, unsafe: bool = False) -> Any:
        """Apply the same redaction policy used by inspection commands."""
        return self._safe(value, unsafe=unsafe)


def _summary(value: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("id", "kind", "status", "attempt", "outcome", "decision", "eventId", "eventRef", "taskRef", "workflowRef", "sourceExecutionId", "replayProvenance", "agentRef", "promptRef", "modelRef", "toolRef", "toolRefs", "policyRefs", "evaluationRef", "repositoryRevision", "createdAt", "completedAt", "failure", "reason", "mediaType", "contentAddress", "artifactType", "resolvedAgentId", "contextPackageId", "dependencyTaskExecutionIds", "agentInvocationIds", "toolInvocationIds", "generatedArtifactIds", "evaluationResultIds", "policyDecisionIds", "provenance", "policyDecisionId", "requester", "approver", "requestedAt", "decidedAt", "expiresAt", "targetAction", "artifactRequestDigest", "governingPolicyRefs", "target", "artifactDigests", "publicationTarget", "budgetOverrides", "executionBudget", "budgetConsumption", "budgetDecision", "budgetCharge", "effectiveOutputTokenLimit")
    return {field: deepcopy(value[field]) for field in fields if field in value}


def _workflow_budget_summary(workflow: Mapping[str, Any]) -> dict[str, Any] | None:
    execution_budget = workflow.get("executionBudget")
    if not isinstance(execution_budget, Mapping):
        return None
    limits = execution_budget.get("limits")
    consumption = workflow.get("budgetConsumption")
    workflow_consumption = consumption.get("workflow") if isinstance(consumption, Mapping) else None
    summary = budget_evidence(limits, workflow_consumption)
    summary["resolvedAt"] = execution_budget.get("resolvedAt")
    return summary


def _task_budget_summary(workflow: Mapping[str, Any], task: Mapping[str, Any]) -> dict[str, Any] | None:
    execution_budget = task.get("executionBudget")
    if not isinstance(execution_budget, Mapping):
        return None
    scopes = execution_budget.get("scopes")
    if not isinstance(scopes, Mapping):
        return None
    consumption = task.get("budgetConsumption")
    if not isinstance(consumption, Mapping):
        workflow_consumption = workflow.get("budgetConsumption")
        task_key = _budget_key(task.get("taskRef"))
        if isinstance(workflow_consumption, Mapping) and isinstance(workflow_consumption.get("tasks"), Mapping):
            consumption = {
                "task": (workflow_consumption.get("tasks") or {}).get(task_key)
            }
    result = {
        scope: budget_evidence(scopes.get(scope), consumption.get(scope) if isinstance(consumption, Mapping) else None)
        for scope in ("workflow", "task", "agent")
        if isinstance(scopes.get(scope), Mapping)
    }
    result["blockedDecision"] = deepcopy(task.get("budgetDecision")) if isinstance(task.get("budgetDecision"), Mapping) else None
    result["modelOutputTokenLimit"] = execution_budget.get("modelOutputTokenLimit")
    return result


def _budget_key(ref: Any) -> str:
    if not isinstance(ref, Mapping):
        return ""
    return "|".join(str(ref.get(field, "")) for field in ("kind", "name", "version"))


def _belongs_to_workflow(value: Mapping[str, Any], workflow_execution_id: str) -> bool:
    if value.get("workflowExecutionId") == workflow_execution_id:
        return True
    provenance = value.get("provenance")
    return isinstance(provenance, Mapping) and provenance.get("workflowExecutionId") == workflow_execution_id


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("_", "").replace("-", "")
    if normalized in {
        "contentaddress", "inputaddress", "outputaddress", "logsaddress",
        "evidenceaddress", "tokencount", "tokenbudget", "tokenestimate",
        "tokenusage", "tokenlimit", "inputtokens", "outputtokens",
        "totaltokens", "tokenusageinputtokens", "tokenusageoutputtokens",
        "tokenusagetotaltokens", "tokenusage.inputtokens",
        "tokenusage.outputtokens", "tokenusage.totaltokens", "promptref",
        "executionbudget", "budgetconsumption", "budgetdecision",
        "budgetcharge", "budgetoverrides", "maxmodelinvocations",
        "maxinputtokens", "maxoutputtokens", "maxelapsedms", "maxcostusd",
        "modelinvocations", "reservedmodelinvocations", "reservedinputtokens",
        "reservedoutputtokens", "reservedelapsedms", "reservedcostusd",
        "elapsedms", "costusd", "coststatus", "coststatuscounts",
        "effectiveoutputtokenlimit", "modeloutputtokenlimit",
        "configuredlimits", "remaining", "reserved", "consumed",
        "blockeddecision", "blockedreason", "lastprovider", "lastmodel",
        "estimatedinputtokens", "invocationcount",
    }:
        return False
    return normalized in SENSITIVE_FIELDS or normalized in {"logs", "message"} or any(
        term in normalized for term in ("content", "body", "prompt", "credential", "secret", "token", "authorization", "password")
    )


def _context_selection_reasons(value: Mapping[str, Any]) -> list[str] | None:
    if value.get("type") not in {"repository", "knowledge"}:
        return None
    content = value.get("content")
    reasons = content.get("selectionReasons") if isinstance(content, Mapping) else None
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        return None
    return deepcopy(reasons)


def _ordered(values: Sequence[Mapping[str, Any]] | Any) -> list[dict[str, Any]]:
    return [dict(item) for item in sorted(values, key=lambda item: (_timestamp_order(item.get("createdAt")), str(item.get("id", ""))))]


def _timestamp_order(value: Any) -> float:
    if not isinstance(value, str):
        return float("inf")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return float("inf")


def _effective_tasks(values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    latest: dict[str, Mapping[str, Any]] = {}
    for value in values:
        if value.get("kind") != "TaskExecution":
            continue
        ref = value.get("taskRef")
        key = json.dumps(ref, sort_keys=True, separators=(",", ":")) if isinstance(ref, Mapping) else str(value.get("id"))
        prior = latest.get(key)
        if prior is None or (int(value.get("attempt", 0)), str(value.get("id", ""))) > (int(prior.get("attempt", 0)), str(prior.get("id", ""))):
            latest[key] = value
    return _ordered(latest.values())


def _blocked_plan_nodes(execution: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    plan = execution.get("resolvedTaskPlan")
    if not isinstance(plan, list):
        return []
    by_ref = {json.dumps(item.get("taskRef"), sort_keys=True): item for item in tasks}
    unresolved = [node for node in plan if isinstance(node, Mapping) and isinstance(node.get("taskRef"), Mapping)]
    blocked: list[dict[str, Any]] = []
    while unresolved:
        progressed = False
        for node in tuple(unresolved):
            key = json.dumps(node["taskRef"], sort_keys=True)
            if key in by_ref:
                unresolved.remove(node)
                progressed = True
                continue
            dependencies = node.get("dependencies", ())
            if not isinstance(dependencies, list):
                unresolved.remove(node)
                progressed = True
                continue
            if any(
                by_ref.get(json.dumps(dependency, sort_keys=True), {}).get("status") in {"FAILED", "BLOCKED"}
                for dependency in dependencies if isinstance(dependency, Mapping)
            ):
                synthetic = {
                    "id": f"blocked:{key}", "kind": "TaskExecution",
                    "taskRef": dict(node["taskRef"]), "status": "BLOCKED",
                    "dependencyTaskRefs": [dict(dependency) for dependency in dependencies],
                }
                blocked.append(synthetic)
                by_ref[key] = synthetic
                unresolved.remove(node)
                progressed = True
        if not progressed:
            break
    return blocked


def _elapsed(value: Mapping[str, Any]) -> dict[str, Any]:
    started, completed = value.get("startedAt", value.get("createdAt")), value.get("completedAt")
    result: dict[str, Any] = {"startedAt": started, "completedAt": completed}
    try:
        if isinstance(started, str) and isinstance(completed, str):
            result["milliseconds"] = int((datetime.fromisoformat(completed.replace("Z", "+00:00")) - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds() * 1000)
    except ValueError:
        pass
    return result


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    json_errors = any(arguments[index:index + 2] == ["--output", "json"] or arguments[index] == "--output=json" for index in range(len(arguments)))
    _ArgumentParser._json_errors_default = json_errors
    parser = _ArgumentParser(prog="aep", json_errors=json_errors)
    parser.add_argument("--state-file", type=Path, default=_default_state_file())
    parser.add_argument("--output", choices=("human", "json"), default="human")
    parser.add_argument("--unsafe-debug", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    explain = sub.add_parser("explain"); explain.add_argument("id")
    replay = sub.add_parser("replay", help="create a replay derived from a prior execution")
    replay.add_argument("id"); replay.add_argument("--mode", choices=("exact",), default="exact")
    replay.add_argument("--override", action="append", default=[], metavar="KIND:NAME:VERSION")
    replay.add_argument("--context", choices=("reuse", "rebuild"), default="reuse")
    replay.add_argument("--publication", action="store_true")
    replay.add_argument("--plan-only", action="store_true", help="record a pending replay without dispatching Tasks")
    evaluate = sub.add_parser("eval", help="run or inspect a versioned evaluation suite")
    evaluate.add_argument("suite", type=Path, help="suite definition, or persisted EvaluationSuiteRun id")
    experiment = sub.add_parser("experiment", help="run or inspect a versioned configuration experiment")
    experiment.add_argument("definition", type=Path)
    experiment.add_argument("--suite", required=True, type=Path, help="pinned EvaluationSuite definition")
    for command in KIND_COMMANDS:
        group = sub.add_parser(command).add_subparsers(dest="action", required=True)
        show = group.add_parser("show"); show.add_argument("id")
        if command in {"executions", "approvals"}:
            listing = group.add_parser("list")
            listing.add_argument("--status")
        if command == "approvals":
            decide = group.add_parser(
                "decide",
                help="record an authorized approval or rejection",
            )
            decide.add_argument("id")
            decide.add_argument("--actor", required=True)
            decide.add_argument(
                "--decision",
                required=True,
                choices=("APPROVED", "REJECTED"),
            )
            decide.add_argument("--reason", required=True)
            decide.add_argument(
                "--digest",
                help="expected current action digest; defaults to the persisted binding",
            )
    try:
        args = parser.parse_args(arguments)
        if args.command == "replay":
            if args.plan_only:
                replayed = ExecutionReplayService(
                    DurableJsonRuntimeObjectStore(args.state_file)
                ).replay(
                    args.id,
                    overrides=args.override,
                    context_mode=args.context,
                    publication=args.publication,
                )
                replay_id = replayed["id"]
            else:
                from aep.dogfood_runtime import DogfoodWorkflowRunner

                runner = DogfoodWorkflowRunner(os.environ, state_file=args.state_file)
                replay_id = runner.replay(
                    args.id,
                    overrides=tuple(args.override),
                    context_mode=args.context,
                    publication=args.publication,
                )
            inspector = ExecutionInspector(RuntimeEvidenceReader(args.state_file).objects())
            result = inspector.execution(replay_id, unsafe=args.unsafe_debug)
            if args.output == "json": print(json.dumps(result, indent=2, sort_keys=True, default=str))
            else: print(_human(result))
            return 0
        if args.command == "eval":
            store = DurableJsonRuntimeObjectStore(args.state_file)
            suite_argument = str(args.suite)
            if re.fullmatch(r"evaluationsuite-[0-9a-f]{24}", suite_argument) and not args.suite.is_file():
                result = store.get(str(args.suite))
                if result is None:
                    raise InspectionError("SUITE_NOT_FOUND", "evaluation suite run was not found")
            else:
                suite = load_suite(args.suite)
                runtime = None
                if any(case.get("kind") == "historical" for case in suite["spec"]["cases"]):
                    from aep.dogfood_runtime import DogfoodWorkflowRunner
                    runtime = DogfoodWorkflowRunner(os.environ, state_file=args.state_file)
                result = run_suite(suite, store, historical_runner=(
                    lambda source, overrides: runtime.replay(
                        source, overrides=tuple(overrides), publication=False
                    )  # type: ignore[union-attr]
                ) if runtime is not None else None)
            result = ExecutionInspector(RuntimeEvidenceReader(args.state_file).objects()).safe_output(
                result, unsafe=args.unsafe_debug
            )
            if args.output == "json": print(json.dumps(result, indent=2, sort_keys=True, default=str))
            else: print(_human(result))
            return 0 if result.get("status") == "SUCCEEDED" else 1
        if args.command == "experiment":
            definition, suite = load_experiment(args.definition), load_suite(args.suite)
            runtime = None
            if any(case.get("kind") == "historical" for case in suite["spec"]["cases"]):
                from aep.dogfood_runtime import DogfoodWorkflowRunner
                runtime = DogfoodWorkflowRunner(os.environ, state_file=args.state_file)
            result = run_experiment(definition, suite, DurableJsonRuntimeObjectStore(args.state_file), historical_runner=(
                lambda source, overrides: runtime.replay(
                    source, overrides=tuple(overrides), publication=False,
                    context_mode="rebuild" if overrides else "reuse",
                    allow_context_change=bool(overrides),
                )
            ) if runtime is not None else None)
            result = ExecutionInspector(RuntimeEvidenceReader(args.state_file).objects()).safe_output(result, unsafe=args.unsafe_debug)
            if args.output == "json": print(json.dumps(result, indent=2, sort_keys=True, default=str))
            else: print(_human(result))
            return 0 if result.get("status") == "SUCCEEDED" else 1
        if args.command == "approvals" and args.action == "decide":
            store = DurableJsonRuntimeObjectStore(args.state_file)
            approval = store.get(args.id)
            if approval is None or approval.get("kind") != "Approval":
                raise ApprovalError(
                    "APPROVAL_NOT_FOUND", "approval request was not found"
                )
            digest = args.digest or approval.get("artifactRequestDigest")
            if not isinstance(digest, str) or not digest:
                raise ApprovalError(
                    "APPROVAL_DIGEST_MISSING",
                    "approval request has no bound action digest",
                )
            ApprovalGate(store).decide(
                args.id,
                actor=args.actor,
                decision=args.decision,
                timestamp=_current_timestamp(),
                reason=args.reason,
                current_digest=digest,
            )
            result = ExecutionInspector(
                RuntimeEvidenceReader(args.state_file).objects()
            ).show(args.id, "Approval")
            if args.output == "json": print(json.dumps(result, indent=2, sort_keys=True, default=str))
            else: print(_human(result))
            return 0
        inspector = ExecutionInspector(RuntimeEvidenceReader(args.state_file).objects())
        if args.command == "explain": result = inspector.explain(args.id)
        elif args.command == "executions" and args.action == "list": result = inspector.list_executions(status=args.status)
        elif args.command == "approvals" and args.action == "list": result = inspector.list_approvals(status=args.status)
        else: result = inspector.show(args.id, KIND_COMMANDS[args.command], unsafe=args.unsafe_debug)
    except InspectionError as error:
        print(json.dumps({"error": {"code": error.code, "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except ReplayError as error:
        print(json.dumps({"error": {"code": "REPLAY_FAILED", "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except EvaluationSuiteError as error:
        print(json.dumps({"error": {"code": "EVALUATION_SUITE_FAILED", "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except ExperimentError as error:
        print(json.dumps({"error": {"code": "EXPERIMENT_FAILED", "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except ApprovalAuthorizationError as error:
        print(json.dumps({"error": {"code": error.code, "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except ApprovalError as error:
        print(json.dumps({"error": {"code": error.code, "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except RuntimeError as error:
        print(json.dumps({"error": {"code": "REPLAY_RUNTIME_ERROR", "message": str(error)}}, sort_keys=True), file=sys.stderr)
        return 2
    except RuntimeStoreError as error:
        print(json.dumps({"error": {"code": "RUNTIME_STORE_ERROR", "message": "runtime store operation failed", "diagnostic": dict(error.diagnostic)}}, sort_keys=True), file=sys.stderr)
        return 2
    if args.output == "json": print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else: print(_human(result))
    return 0


def _current_timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _default_state_file() -> Path:
    return Path(os.environ.get("AEP_STATE_ROOT", ".")) / "runtime" / "objects.json"


def _human(value: Any) -> str:
    if isinstance(value, Mapping) and "workflowExecutions" in value:
        records = value["workflowExecutions"]
        return "Workflow executions:\n" + ("\n".join(
            f"- {item['id']}  {item.get('status', 'UNKNOWN')}  {item.get('createdAt', '')}" for item in records
        ) if records else "- none")
    if isinstance(value, Mapping) and "approvals" in value:
        records = value["approvals"]
        return "Approvals:\n" + ("\n".join(
            f"- {item['id']}  {item.get('status', 'UNKNOWN')}  "
            f"{item.get('targetAction', '')}  {item.get('requestedAt', '')}"
            for item in records
        ) if records else "- none")
    if isinstance(value, Mapping) and "workflowExecution" in value:
        workflow = value["workflowExecution"]
        workflow_ref = workflow.get("workflowRef", {})
        elapsed = value.get("elapsed", {})
        duration = elapsed.get("milliseconds")
        status = workflow.get("status")
        elapsed_text = f"{duration} ms" if duration is not None else (
            "not started" if status == "PENDING" else "in progress" if status == "RUNNING" else "unknown"
        )
        lines = [f"Workflow execution: {workflow['id']}", f"Status: {workflow.get('status', 'UNKNOWN')}", f"Workflow: {workflow_ref.get('name', '')}:{workflow_ref.get('version', '')}", f"Repository revision: {workflow.get('repositoryRevision', '')}", f"Elapsed: {elapsed_text}"]
        lines.extend(_human_budget(value.get("budget")))
        lines.append("Tasks:")
        for item in value.get("tasks", ()):
            dependencies = item.get("dependencyTaskExecutionIds") or _human_refs(item.get("dependencyTaskRefs"))
            evidence = _human_task_evidence(item)
            task_ref = _human_ref(item.get("taskRef")) or "unknown task"
            attempt = f" attempt {item['attempt']}" if "attempt" in item else ""
            line = f"- {item['id']}  {task_ref}{attempt}  {item.get('status', 'UNKNOWN')}  depends on {', '.join(dependencies) or 'none'}"
            lines.append(f"{line}\n  evidence: {evidence}" if evidence else line)
            for budget_line in _human_budget(item.get("budget"), prefix="  "):
                lines.append(budget_line)
            decision = item.get("budgetDecision")
            if isinstance(decision, Mapping) and decision.get("allowed") is False:
                lines.append(
                    f"  budget blocked: {decision.get('reason')} "
                    f"({decision.get('scope')} {decision.get('dimension')})"
                )
        if not value.get("tasks"):
            lines.append("- none")
        return "\n".join(lines)
    if isinstance(value, Mapping) and "decisiveEvidence" in value:
        evidence = value["decisiveEvidence"]
        return f"Outcome: {value['outcome']}\nReason: {value['reason']}\nDecisive evidence: {evidence.get('kind')} {evidence.get('id')}"
    if isinstance(value, Mapping) and value.get("kind") == "Approval":
        lines = [
            f"Approval: {value.get('id', 'UNKNOWN')}",
            f"Status: {value.get('status', 'UNKNOWN')}",
            f"Action: {value.get('targetAction', '')}",
            f"Repository revision: {value.get('repositoryRevision', '')}",
            f"Digest: {value.get('artifactRequestDigest', '')}",
            f"Workflow execution: {value.get('workflowExecutionId', '')}",
            f"Task execution: {value.get('taskExecutionId', '')}",
            f"Policy decision: {value.get('policyDecisionId', '')}",
            f"Requested by: {value.get('requester', '')} at {value.get('requestedAt', '')}",
        ]
        if value.get("target"):
            lines.append(
                "Target: " + json.dumps(value["target"], sort_keys=True)
            )
        if value.get("artifactDigests"):
            lines.append(
                "Artifact digests: "
                + json.dumps(value["artifactDigests"], sort_keys=True)
            )
        if value.get("governingPolicyRefs"):
            refs = [
                f"{ref.get('kind', '')}:{ref.get('name', '')}:{ref.get('version', '')}"
                for ref in value["governingPolicyRefs"]
                if isinstance(ref, Mapping)
            ]
            if refs:
                lines.append("Governing policies: " + ", ".join(refs))
        if value.get("expiresAt"):
            lines.append(f"Expires at: {value['expiresAt']}")
        if value.get("approver"):
            lines.append(
                f"Decided by: {value['approver']} at {value.get('decidedAt', '')}"
            )
        if value.get("reason"):
            lines.append(f"Reason: {value['reason']}")
        if value.get("authorizedReviewers"):
            lines.append(
                "Authorized reviewers: " + ", ".join(value["authorizedReviewers"])
            )
        return "\n".join(lines)
    if isinstance(value, Mapping):
        return "\n".join(f"{key}: {item}" for key, item in value.items())
    return str(value)


def _human_budget(value: Any, *, prefix: str = "") -> list[str]:
    if not isinstance(value, Mapping):
        return []
    lines: list[str] = []
    for scope in ("workflow", "task", "agent"):
        nested = value.get(scope)
        if isinstance(nested, Mapping) and isinstance(nested.get("configuredLimits"), Mapping):
            lines.append(f"{prefix}{scope} scope:")
            lines.extend(_human_budget(nested, prefix=prefix + "  "))
    configured = value.get("configuredLimits")
    consumed = value.get("consumed")
    remaining = value.get("remaining")
    if isinstance(configured, Mapping) and configured:
        for field in sorted(configured):
            rule = configured[field] if isinstance(configured[field], Mapping) else {}
            lines.append(
                f"{prefix}budget {field}: configured={rule.get('value')} "
                f"consumed={consumed.get(field) if isinstance(consumed, Mapping) else '?'} "
                f"remaining={remaining.get(field) if isinstance(remaining, Mapping) else '?'} "
                f"rule={rule.get('scope')}"
            )
    if value.get("costStatus"):
        lines.append(f"{prefix}budget cost status: {value['costStatus']}")
    if value.get("blockedReason"):
        lines.append(f"{prefix}budget blocked: {value['blockedReason']}")
    return lines


def _human_refs(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        _human_ref(item)
        for item in value if isinstance(item, Mapping)
    ]


def _human_ref(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    return f"{value.get('kind', '')}/{value.get('name', '')}:{value.get('version', '')}"


def _human_task_evidence(task: Mapping[str, Any]) -> str:
    fields = (
        "contextPackageId", "resolvedAgentId", "agentInvocationIds", "toolInvocationIds",
        "generatedArtifactIds", "evaluationResultIds", "policyDecisionIds",
    )
    values: list[str] = []
    for field in fields:
        value = task.get(field)
        if isinstance(value, str):
            values.append(f"{field}={value}")
        elif isinstance(value, list) and value:
            values.append(f"{field}={','.join(str(item) for item in value)}")
    return " ".join(values)


if __name__ == "__main__":
    raise SystemExit(main())
