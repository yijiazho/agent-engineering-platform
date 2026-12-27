"""Create provenance-bound WorkflowExecution replays without touching source evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
import re
from typing import Any
from typing import Callable
from uuid import NAMESPACE_URL, uuid4, uuid5

from aep.context_identity import context_identity
from aep.runtime_store import RuntimeObject, RuntimeObjectStore
from aep.runtime_validation import is_rfc3339_timestamp


class ReplayError(ValueError):
    """Replay could not be constructed from complete historical evidence."""


_RESOURCE_KINDS = frozenset({
    "Workspace", "Workflow", "Task", "Agent", "Prompt", "Model", "Tool",
    "KnowledgeBase", "Policy", "Evaluation", "Event", "ModelSelectionPolicy",
})
_OVERRIDE_KINDS = frozenset({"Agent", "Prompt", "Model", "KnowledgeBase", "Evaluation", "Policy", "ModelSelectionPolicy"})
_SEMVER = re.compile(
    r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
_RESOURCE_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


class ExecutionReplayService:
    def __init__(
        self,
        store: RuntimeObjectStore,
        *,
        context_rebuilder: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> None:
        self._store = store
        self._context_rebuilder = context_rebuilder

    def replay(
        self,
        source_id: str,
        *,
        overrides: Sequence[str] = (),
        context_mode: str = "reuse",
        publication: bool = False,
        timestamp: str | None = None,
    ) -> RuntimeObject:
        source = self._store.get(source_id)
        if source is None or source.get("kind") != "WorkflowExecution":
            raise ReplayError("source WorkflowExecution was not found")
        if source.get("status") not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            raise ReplayError("only terminal WorkflowExecutions can be replayed")
        if context_mode not in {"reuse", "rebuild"}:
            raise ReplayError("context mode must be reuse or rebuild")

        revision = source.get("repositoryRevision")
        if not isinstance(revision, str) or not revision:
            raise ReplayError("exact replay is missing its historical repository revision")
        source_provenance = source.get("provenance")
        if not isinstance(source_provenance, Mapping):
            raise ReplayError("source WorkflowExecution provenance is malformed")

        related = self._store.list_by_workflow_execution(source_id)
        contexts = _validate_context_evidence(source, related)
        context_identities = []
        for task, context in contexts:
            expected_identity = context_identity(context)
            if context_mode == "rebuild":
                rebuilt = (
                    self._context_rebuilder(task, context)
                    if self._context_rebuilder is not None
                    else context
                )
                if context_identity(rebuilt) != expected_identity:
                    raise ReplayError(
                        f"rebuilt ContextPackage identity mismatch for TaskExecution {task['id']}"
                    )
                context_identities.append({
                    "sourceContextPackageId": context["id"],
                    "identity": expected_identity,
                    "mode": "rebuild",
                    "reason": "requested_rebuild",
                })
            elif context_reuse_eligible(context):
                context_identities.append({
                    "sourceContextPackageId": context["id"],
                    "identity": expected_identity,
                    "mode": "reuse",
                    "reason": "no_upstream_agent_output",
                })
            else:
                # Reusing a ContextPackage that embeds upstream Agent output
                # would pair historical inputs with the replay's new upstream
                # output. Rebuild it from the replay's own artifacts instead.
                context_identities.append({
                    "sourceContextPackageId": context["id"],
                    "sourceIdentity": expected_identity,
                    "mode": "rebuild",
                    "reason": "upstream_agent_output",
                })
        resource_refs = _collect_resource_refs(source, related)
        if not resource_refs:
            raise ReplayError("exact replay is missing historical Resource provenance")
        parsed_overrides = [_parse_override(value) for value in overrides]
        resource_refs = _apply_overrides(resource_refs, parsed_overrides)

        now = timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        if not isinstance(now, str) or not is_rfc3339_timestamp(now):
            raise ReplayError("replay timestamp must be RFC3339")
        replay_id = f"workflowexecution-replay-{uuid4()}"
        trace_id = f"trace-replay-{uuid4()}"
        provenance = deepcopy(dict(source_provenance))
        provenance.update({
            "actor": "execution-replay",
            "repositoryRevision": revision,
            "resourceRefs": resource_refs,
        })
        record = {
            key: deepcopy(value)
            for key, value in source.items()
            if key not in {
                "id", "traceId", "createdAt", "updatedAt", "startedAt",
                "completedAt", "status", "taskExecutionIds", "failure",
                "resolvedTaskPlan", "sourceExecutionId", "replayProvenance",
                "executionBudget", "budgetConsumption",
                "activeResumeId", "resumeIds",
            }
        }
        record.update({
            "id": replay_id,
            "traceId": trace_id,
            "createdAt": now,
            "updatedAt": now,
            # Creation does not dispatch the replay's first Task. Keep the
            # execution queued until a replay runner claims it.
            "status": "PENDING",
            "taskExecutionIds": [],
            "provenance": provenance,
            "sourceExecutionId": source_id,
            "replayProvenance": {
                "mode": "exact",
                "sourceExecutionId": source_id,
                "repositoryRevision": revision,
                "contextPackages": context_mode,
                "contextPolicy": (
                    "reuse-frontier-rebuild-downstream"
                    if context_mode == "reuse"
                    else "rebuild-all"
                ),
                "inheritedResourceRefs": _collect_resource_refs(source, related),
                "resourceRefs": resource_refs,
                "overrides": parsed_overrides,
                "publicationMode": "enabled" if publication else "disabled",
                "newRuntimeEvidence": [],
                "contextIdentities": context_identities,
                "modelSelectionDecisions": _selection_decision_links(related),
            },
        })
        if "resolvedTaskPlan" in source:
            record["resolvedTaskPlan"] = deepcopy(source["resolvedTaskPlan"])

        event = _replay_created_event(record, source_id)
        created = self._store.create_with_event(
            record, event, deterministic_key=f"execution-replay:{replay_id}"
        )
        return self._store.get(replay_id) or created


def context_reuse_eligible(context: Mapping[str, Any]) -> bool:
    """Return whether a historical ContextPackage embeds no upstream Agent output.

    Only a context whose inputs are the Task, Event, repositories, knowledge and
    policies can be reused verbatim by a replay. A context that embeds a prior
    Task artifact depends on the replay's own (newly generated) upstream output
    and must be rebuilt.
    """

    provenance = context.get("provenance")
    if isinstance(provenance, Mapping) and provenance.get("inputArtifactRefs"):
        return False
    elements = context.get("elements", ())
    if not isinstance(elements, (list, tuple)):
        return False
    for element in elements:
        if not isinstance(element, Mapping):
            continue
        if element.get("type") in {"artifact", "artifacts", "prior-artifact", "prior-artifacts"}:
            return False
        element_provenance = element.get("provenance")
        if isinstance(element_provenance, Mapping) and element_provenance.get("inputArtifactRefs"):
            return False
        content = element.get("content")
        if isinstance(content, Mapping) and (
            "artifactType" in content or "proposalRepair" in content
        ):
            # Proposal-repair feedback embeds the rejected proposal and the
            # upstream assessment; reusing it would pair historical feedback
            # with the replay's new upstream output.
            return False
    return True


def _selection_decision_links(related: Sequence[RuntimeObject]) -> list[dict[str, Any]]:
    from aep.model_selection import ModelSelectionDecision, ModelSelectionError

    # The latest Task attempt for a Resource is the source for replay of that
    # Task. Store ordering is stable; terminal historical evidence is immutable.
    links: dict[str, dict[str, Any]] = {}
    by_id = {item["id"]: item for item in related}
    for item in related:
        if item.get("kind") != "ResolvedAgent" or not item.get("modelSelectionDecisionId"):
            continue
        recorded = by_id.get(item["modelSelectionDecisionId"])
        if (
            recorded is None
            or recorded.get("kind") != "ModelSelectionDecision"
            or recorded.get("taskExecutionId") != item.get("taskExecutionId")
            or recorded.get("selectedModelRef") != item.get("modelRef")
        ):
            raise ReplayError("historical model selection decision is missing or mismatched")
    for item in related:
        if item.get("kind") != "ModelSelectionDecision":
            continue
        try:
            decision = ModelSelectionDecision.from_mapping(item)
        except ModelSelectionError as error:
            raise ReplayError("historical model selection evidence is malformed") from error
        task_ref = dict(decision["taskRef"])
        key = str(sorted(task_ref.items()))
        links[key] = {"taskRef": task_ref, "sourceDecisionId": decision["id"]}
    return [links[key] for key in sorted(links)]


def _validate_context_evidence(
    source: Mapping[str, Any], related: Sequence[RuntimeObject]
) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    task_ids = source.get("taskExecutionIds")
    if not isinstance(task_ids, list) or not all(isinstance(value, str) and value for value in task_ids):
        raise ReplayError("source WorkflowExecution task references are malformed")
    if len(task_ids) != len(set(task_ids)):
        raise ReplayError("source WorkflowExecution contains duplicate TaskExecution references")
    by_id = {str(item.get("id")): item for item in related if isinstance(item.get("id"), str)}
    contexts: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for task_id in task_ids:
        task = by_id.get(task_id)
        if task is None or task.get("kind") != "TaskExecution" or task.get("workflowExecutionId") != source.get("id"):
            raise ReplayError("source WorkflowExecution references a missing or foreign TaskExecution")
        context_id = task.get("contextPackageId")
        context_required = bool(context_id or task.get("resolvedAgentId") or task.get("agentInvocationIds"))
        if not context_required:
            continue
        if not isinstance(context_id, str) or not context_id:
            raise ReplayError("historical ContextPackage is required but not recorded on a TaskExecution")
        context = by_id.get(context_id)
        context_provenance = context.get("provenance") if isinstance(context, Mapping) else None
        context_workflow_id = (
            context.get("workflowExecutionId")
            if isinstance(context, Mapping)
            else None
        ) or (context_provenance.get("workflowExecutionId") if isinstance(context_provenance, Mapping) else None)
        context_task_id = (
            context.get("taskExecutionId")
            if isinstance(context, Mapping)
            else None
        ) or (context_provenance.get("taskExecutionId") if isinstance(context_provenance, Mapping) else None)
        if (
            context is None
            or context.get("kind") != "ContextPackage"
            or context_workflow_id != source.get("id")
            or context_task_id != task_id
            or context.get("taskRef") != task.get("taskRef")
            or context.get("repositoryRevision") != source.get("repositoryRevision")
        ):
            raise ReplayError("historical ContextPackage is missing or has mismatched ownership")
        contexts.append((task, context))
    return contexts


def _collect_resource_refs(
    source: Mapping[str, Any], related: Sequence[RuntimeObject]
) -> list[dict[str, str]]:
    candidates: list[Any] = [source.get("workflowRef"), source.get("eventRef")]
    task_plan = source.get("resolvedTaskPlan")
    if task_plan is not None:
        if not isinstance(task_plan, (list, tuple)):
            raise ReplayError("historical resolved Task plan is malformed")
        for node in task_plan:
            if not isinstance(node, Mapping):
                raise ReplayError("historical resolved Task plan node is malformed")
            if node.get("taskRef") is not None:
                candidates.append(node["taskRef"])
            dependencies = node.get("dependencies", ())
            if not isinstance(dependencies, (list, tuple)):
                raise ReplayError("historical Task dependencies are malformed")
            candidates.extend(dependencies)
    root_provenance = source.get("provenance")
    if isinstance(root_provenance, Mapping):
        root_refs = root_provenance.get("resourceRefs", ())
        if not isinstance(root_refs, (list, tuple)):
            raise ReplayError("historical root Resource references are malformed")
        candidates.extend(root_refs)
    for item in related:
        provenance = item.get("provenance")
        if isinstance(provenance, Mapping):
            item_refs = provenance.get("resourceRefs", ())
            if not isinstance(item_refs, (list, tuple)):
                raise ReplayError("historical runtime Resource references are malformed")
            candidates.extend(item_refs)
        for field in ("taskRef", "agentRef", "promptRef", "modelRef", "toolRef", "evaluationRef", "policyRef", "modelSelectionRef", "defaultModelRef", "selectedModelRef"):
            if item.get(field) is not None:
                candidates.append(item[field])
        for field in ("toolRefs", "policyRefs", "evaluationRefs"):
            refs = item.get(field)
            if isinstance(refs, list):
                candidates.extend(refs)
        if item.get("kind") == "ContextPackage":
            elements = item.get("elements", ())
            if not isinstance(elements, (list, tuple)):
                raise ReplayError("historical ContextPackage elements are malformed")
            for element in elements:
                if not isinstance(element, Mapping):
                    raise ReplayError("historical ContextPackage element is malformed")
                element_provenance = element.get("provenance")
                if not isinstance(element_provenance, Mapping):
                    continue
                element_refs = element_provenance.get("resourceRefs", ())
                if not isinstance(element_refs, (list, tuple)):
                    raise ReplayError("historical ContextPackage Resource references are malformed")
                candidates.extend(element_refs)
    unique: dict[tuple[str, str, str], dict[str, str]] = {}
    for candidate in candidates:
        if candidate is None:
            continue
        if not _versioned_ref(candidate):
            raise ReplayError("historical execution contains a malformed or floating Resource reference")
        key = (candidate["kind"], candidate["name"], candidate["version"])
        unique[key] = {"kind": key[0], "name": key[1], "version": key[2]}
    return [unique[key] for key in sorted(unique)]


def _apply_overrides(
    refs: list[dict[str, str]], overrides: Sequence[dict[str, str]]
) -> list[dict[str, str]]:
    result = deepcopy(refs)
    seen: set[tuple[str, str]] = set()
    for override in overrides:
        identity = (override["kind"], override["name"])
        if identity in seen:
            raise ReplayError("only one override per Resource kind and name is allowed")
        seen.add(identity)
        matches = [index for index, ref in enumerate(result) if (ref["kind"], ref["name"]) == identity]
        if not matches:
            raise ReplayError(f"override does not match a historical {override['kind']} resource")
        result = [
            ref for ref in result
            if (ref["kind"], ref["name"]) != identity
        ]
        result.append(dict(override))
    return sorted(result, key=lambda ref: (ref["kind"], ref["name"], ref["version"]))


def _versioned_ref(value: object) -> bool:
    return (
        isinstance(value, Mapping)
        and value.get("kind") in _RESOURCE_KINDS
        and isinstance(value.get("name"), str)
        and bool(_RESOURCE_NAME.fullmatch(value["name"]))
        and isinstance(value.get("version"), str)
        and bool(_SEMVER.fullmatch(value["version"]))
    )


def _parse_override(value: str) -> dict[str, str]:
    parts = value.split(":")
    if len(parts) != 3:
        raise ReplayError("override must use Kind:name:version with an explicit immutable version")
    kind, name, version = parts
    result = {"kind": kind, "name": name, "version": version}
    if kind not in _OVERRIDE_KINDS or not _versioned_ref(result):
        raise ReplayError("override must use a supported Resource kind, valid name, and semantic version")
    return result


def _replay_created_event(execution: Mapping[str, Any], source_id: str) -> dict[str, Any]:
    execution_id = str(execution["id"])
    event_id = uuid5(NAMESPACE_URL, f"execution-event:{execution_id}:WorkflowExecutionReplayCreated")
    return {
        "apiVersion": "aep.dev/v1alpha1",
        "kind": "ExecutionEvent",
        "id": f"executionevent-{event_id}",
        "traceId": execution["traceId"],
        "createdAt": execution["createdAt"],
        "updatedAt": execution["createdAt"],
        "provenance": {
            "actor": "execution-replay",
            "workflowExecutionId": execution_id,
            "repositoryRevision": execution["repositoryRevision"],
            "knowledgeGraphVersion": execution.get("knowledgeGraphVersion", "unknown"),
            "resourceRefs": deepcopy(execution["provenance"]["resourceRefs"]),
        },
        "eventType": "WorkflowExecutionReplayCreated",
        "subject": {"kind": "WorkflowExecution", "id": execution_id},
        "sequence": 1,
        "emittedAt": execution["createdAt"],
        "payload": {
            "status": execution["status"],
            "sourceExecutionId": source_id,
            "replayMode": "exact",
        },
    }
