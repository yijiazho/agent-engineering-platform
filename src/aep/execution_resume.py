"""Audited continuation of one workflow identity and its existing budget ledger."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from aep.context_builder import ContextBuilderError, _validate_context_package
from aep.context_identity import context_identity
from aep.execution_replay import _collect_resource_refs
from aep.generated_artifact_store import GeneratedArtifactStoreError
from aep.resource_loader import ResourceRef
from aep.runtime_validation import is_rfc3339_timestamp
from aep.task_execution import TaskExecutionLifecycle, _validate_task_execution
from aep.tool_side_effects import failed_invocation_allows_resume
from aep.workflow_scheduler import _resolved_task_plan, _task_execution_id
from jsonschema.exceptions import ValidationError


class ResumeError(ValueError):
    """An operator request cannot safely continue its pinned execution."""

def _digest(value):
    return "sha256:" + sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                        allow_nan=False, default=lambda v: dict(v) if isinstance(v, Mapping) else list(v)).encode()).hexdigest()


def resolve_resume_context(view, workflow, task):
    """Resolve local context or an exact, recorded reuse from the replay source."""
    context_id = task.get("contextPackageId")
    if not context_id:
        return None
    context = view.get(context_id)
    if context is None or context.get("kind") != "ContextPackage":
        raise ResumeError("historical ContextPackage is missing")
    _validate_context_package(dict(context))
    owner, owner_task = workflow, task
    if context.get("provenance", {}).get("workflowExecutionId") != workflow["id"]:
        replay = workflow.get("replayProvenance", {})
        source_id = workflow.get("sourceExecutionId")
        bindings = [binding for binding in replay.get("contextIdentities", ())
                    if binding.get("sourceContextPackageId") == context_id]
        if (not source_id or replay.get("sourceExecutionId") != source_id
                or replay.get("contextPackages") != "reuse" or len(bindings) != 1
                or bindings[0].get("mode") != "reuse"
                or bindings[0].get("identity") != context_identity(context)):
            raise ResumeError("ContextPackage is not an authorized recorded replay input")
        owner = view.get(source_id)
        owner_task = view.get(context.get("taskExecutionId"))
        if (owner is None or owner.get("kind") != "WorkflowExecution"
                or owner_task is None or owner_task.get("kind") != "TaskExecution"
                or owner_task.get("id") not in owner.get("taskExecutionIds", ())
                or owner_task.get("workflowExecutionId") != source_id
                or owner_task.get("traceId") != owner.get("traceId")
                or owner_task.get("contextPackageId") != context_id
                or owner_task.get("taskRef") != task["taskRef"]
                or owner.get("repositoryRevision") != workflow["repositoryRevision"]
                or owner.get("eventId") != workflow.get("eventId")
                or owner.get("knowledgeGraphVersion") != workflow.get("knowledgeGraphVersion")):
            raise ResumeError("ContextPackage source lineage is missing or inconsistent")
    if (context.get("taskExecutionId") != owner_task["id"] or context.get("taskRef") != task["taskRef"]
            or context.get("repositoryRevision") != workflow["repositoryRevision"]
            or context.get("traceId") != owner["traceId"]
            or context.get("provenance", {}).get("workflowExecutionId") != owner["id"]
            or context.get("provenance", {}).get("knowledgeGraphVersion") != workflow.get("knowledgeGraphVersion")):
        raise ResumeError("ContextPackage identity or revision is inconsistent")
    return context


class ExecutionResumeService:
    def __init__(self, store, *, resources, artifact_store, verify_workspace: Callable):
        self.store, self.resources, self.artifacts = store, resources, artifact_store
        self.verify_workspace = verify_workspace

    def resume(self, execution_id: str, *, from_task: str | None = None, timestamp: str | None = None):
        now = timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        if not is_rfc3339_timestamp(now):
            raise ResumeError("resume timestamp must be RFC3339")
        def operation(view):
            return self._prepare(view, execution_id, from_task, now)
        try:
            return self.store.execution_resume(operation)
        except ResumeError:
            raise
        except (KeyError, TypeError, ValueError, ContextBuilderError, GeneratedArtifactStoreError, ValidationError) as error:
            raise ResumeError("resume inputs are malformed, unavailable or inconsistent") from error

    def _prepare(self, view, execution_id, boundary, now):
        from aep.task_dag import resolve_task_dag
        source = view.get(execution_id)
        if source is None or source.get("kind") != "WorkflowExecution":
            raise ResumeError("WorkflowExecution was not found")
        active = view.get(source["activeResumeId"]) if source.get("activeResumeId") else None
        history = source.get("resumeIds", ())
        if bool(history) != bool(active) or history and history[-1] != source.get("activeResumeId"):
            raise ResumeError("workflow resume lineage is missing or inconsistent")
        for resume_id in history:
            prior = view.get(resume_id)
            if (prior is None or prior.get("kind") != "WorkflowResume" or prior.get("workflowExecutionId") != execution_id
                    or prior.get("traceId") != source["traceId"]):
                raise ResumeError("workflow resume lineage has inconsistent ownership")
        repeated = bool(active and source["status"] in {"RUNNING", "SUCCEEDED"})
        if repeated:
            if active.get("fromTask") != boundary:
                raise ResumeError("another resume boundary is already active")
        if source["status"] not in {"FAILED", "PENDING", "RUNNING", "SUCCEEDED"}:
            raise ResumeError("cancelled workflows cannot be resumed")
        if source["status"] == "FAILED" and source.get("failure", {}).get("class") != "RECOVERABLE":
            raise ResumeError("non-recoverable Workflow failure requires correction and replay")
        if source["status"] == "SUCCEEDED" and boundary is None and not repeated:
            raise ResumeError("successful workflows have no incomplete work")
        workflow = self.resources.get(ResourceRef.from_mapping(source["workflowRef"]))
        if workflow is None:
            raise ResumeError("pinned Workflow Resource is unavailable")
        plan = resolve_task_dag(workflow, self.resources)
        if source.get("resolvedTaskPlan") != _resolved_task_plan(plan):
            raise ResumeError("pinned resolved Task DAG is missing or mismatched")
        related = view.list_by_workflow_execution(execution_id)
        if set(source.get("taskExecutionIds", ())) != {o["id"] for o in related if o["kind"] == "TaskExecution"}:
            raise ResumeError("workflow Task attachment evidence is inconsistent")
        # A durable handler result is sufficient to finish its interrupted Task
        # transition. Never re-enter a claimed handler merely because the process
        # died after writing this marker and before the terminal status/event.
        for task in related:
            marker = task.get("terminalEvidence")
            if task["kind"] != "TaskExecution" or task.get("status") != "RUNNING" or not isinstance(marker, Mapping):
                continue
            if marker.get("status") not in {"SUCCEEDED", "FAILED"}:
                raise ResumeError("invalid terminal dispatch evidence")
            changes = {"failure": marker["failure"]} if marker.get("status") == "FAILED" else {}
            terminal_at = task.get("updatedAt", now)
            view.update_status(task["id"], marker["status"], expected_status="RUNNING", updated_at=terminal_at, changes=changes)
        related = view.list_by_workflow_execution(execution_id)
        try:
            for ref in _collect_resource_refs(source, related):
                if self.resources.get(ResourceRef.from_mapping(ref)) is None:
                    raise ResumeError("a pinned Resource version is unavailable")
        except (KeyError, ValueError) as error:
            raise ResumeError(str(error)) from error
        latest = {}
        identities = set()
        for task in related:
            if task["kind"] == "TaskExecution":
                try:
                    _validate_task_execution(task)
                except ValueError as error:
                    raise ResumeError("historical Task execution is malformed") from error
                ref = ResourceRef.from_mapping(task["taskRef"])
                if plan.get_node(ref) is None:
                    raise ResumeError("historical Task is outside the resolved DAG")
                identity = (ref, task["attempt"])
                if identity in identities:
                    raise ResumeError("duplicate Task attempt identities are ambiguous")
                identities.add(identity)
                if ref not in latest or task["attempt"] > latest[ref]["attempt"]:
                    latest[ref] = task
        invalidated = set()
        if boundary is not None and not repeated:
            node = next((n for n in plan.nodes if n.task_ref.name == boundary), None)
            if node is None:
                raise ResumeError("resume boundary does not identify a Workflow Task")
            invalidated.add(node.task_ref)
            for n in plan.nodes:
                if any(d in invalidated for d in n.dependencies):
                    invalidated.add(n.task_ref)
        for ref, task in latest.items():
            status = task["status"]
            if status == "FAILED":
                failure = task.get("failure", {})
                if failure.get("class") != "RECOVERABLE" or failure.get("retryable") is not True:
                    raise ResumeError("non-recoverable Task failure requires correction and replay")
                when = failure.get("retryNotBefore")
                if when and datetime.fromisoformat(when.replace("Z", "+00:00")) > datetime.fromisoformat(now.replace("Z", "+00:00")):
                    raise ResumeError("recoverable Task is not yet eligible for retry")
                invalidated.add(ref)
            elif status == "CANCELLED":
                raise ResumeError("cancelled Tasks cannot be resumed")
            elif status == "RUNNING" and task.get("dispatchState") != "PENDING":
                raise ResumeError("Task dispatch outcome is unknown; reconcile terminal evidence before resume")
            elif status == "AWAITING_APPROVAL" and ref in invalidated:
                raise ResumeError("resume cannot supersede a pending approval gate")
        # An invalidated predecessor invalidates every descendant, even if its
        # earlier result happened to succeed.
        for node in plan.nodes:
            task = latest.get(node.task_ref)
            if task and task["status"] == "SUCCEEDED" and tuple(task.get("dependencyTaskExecutionIds", ())) != tuple(
                    latest.get(ref, {}).get("id") for ref in node.dependencies):
                invalidated.add(node.task_ref)
            if any(d in invalidated for d in node.dependencies):
                invalidated.add(node.task_ref)
        reused, context_ids = [], {}
        for node in plan.nodes:
            task = latest.get(node.task_ref)
            if not task:
                continue
            self._verify_task(view, source, node.task, task, node.dependencies, now)
            if node.task_ref not in invalidated and task["status"] == "SUCCEEDED":
                reused.append(task["id"])
                if task.get("contextPackageId"):
                    context_ids[task["id"]] = context_identity(view.get(task["contextPackageId"]))
            if node.task_ref in invalidated:
                for obj in view.list_by_task_execution(task["id"]):
                    if obj["kind"] == "GeneratedArtifact" and obj.get("artifactType") == "PULL_REQUEST_DESCRIPTION":
                        raise ResumeError("resume cannot redispatch a completed or uncertain external Tool action")
                    if obj["kind"] == "ToolInvocation" and obj.get("status") != "PENDING":
                        # Only side-effect-free failed invocations (or local,
                        # network-disabled, idempotent Tools) may be retried.
                        # Historical invocations without mutationState fail
                        # closed, as do CONFIRMED/UNKNOWN external mutations.
                        if failed_invocation_allows_resume(obj):
                            continue
                        raise ResumeError("resume cannot redispatch a completed or uncertain external Tool action")
        workspace = self.verify_workspace(source, tuple(latest.values()))
        if not isinstance(workspace, Mapping) or workspace.get("repositoryRevision") != source["repositoryRevision"]:
            raise ResumeError("original execution workspace/revision cannot be verified")
        if repeated:
            return active
        resume_id = "workflowresume-" + uuid5(NAMESPACE_URL, _digest({"root": source, "boundary": boundary,
            "frontier": [(str(n.task_ref), latest.get(n.task_ref, {}).get("id")) for n in plan.nodes]})).hex[:24]
        replacements = {}
        for node in plan.nodes:
            prior = latest.get(node.task_ref)
            if prior and node.task_ref in invalidated:
                replacements[node.task_ref] = _task_execution_id(execution_id, node.task_ref, prior["attempt"] + 1)
        record = {"apiVersion": "aep.dev/v1alpha1", "kind": "WorkflowResume", "id": resume_id,
            "traceId": source["traceId"], "workflowExecutionId": execution_id,
            "createdAt": now, "updatedAt": now, "status": "SUCCEEDED", "fromTask": boundary,
            "provenance": {"actor": "execution-resume", "workflowExecutionId": execution_id,
                "repositoryRevision": source["repositoryRevision"], "resourceRefs": [source["workflowRef"]]},
            "priorWorkflow": deepcopy(dict(source)), "workspace": dict(workspace),
            "reusedTaskExecutionIds": reused, "supersededTaskExecutionIds": [latest[n.task_ref]["id"] for n in plan.nodes if n.task_ref in replacements],
            "retainedTaskExecutionIds": [task["id"] for ref, task in latest.items() if ref not in invalidated
                                         and task["status"] in {"PENDING", "RUNNING", "AWAITING_APPROVAL"}],
            "newTaskExecutionIds": list(replacements.values()), "contextIdentities": context_ids}
        from aep.workflow_execution import _runtime_validator
        _runtime_validator("workflowresume.schema.json").validate(record)
        view.create(record, deterministic_key="workflow-resume:" + resume_id)
        view.reopen(execution_id, record)
        lifecycle = TaskExecutionLifecycle(view)
        for node in plan.nodes:
            if node.task_ref not in replacements:
                continue
            prior = latest[node.task_ref]
            if prior["status"] in {"RUNNING", "PENDING"}:
                lifecycle.cancel(prior["id"], timestamp=now)
            dependencies = tuple(replacements.get(ref, latest.get(ref, {}).get("id")) for ref in node.dependencies)
            if any(d is None for d in dependencies):
                raise ResumeError("resume boundary has missing upstream Task evidence")
            created = lifecycle.create(execution_id=replacements[node.task_ref], workflow_execution_id=execution_id,
                task_ref=prior["taskRef"], attempt=prior["attempt"]+1,
                correlation={"traceId": source["traceId"], "workflowExecutionId": execution_id,
                             "taskExecutionId": replacements[node.task_ref]},
                timestamp=now, provenance={"actor": "execution-resume", "workflowExecutionId": execution_id,
                    "repositoryRevision": source["repositoryRevision"], "parentId": prior["id"],
                    "resourceRefs": [prior["taskRef"]]}, dependency_task_execution_ids=dependencies)
            view.append_task_execution_id(execution_id, created["id"], updated_at=now)
        event = {"apiVersion": "aep.dev/v1alpha1", "kind": "ExecutionEvent",
            "id": "executionevent-" + uuid5(NAMESPACE_URL, resume_id).hex, "traceId": source["traceId"],
            "createdAt": now, "updatedAt": now, "emittedAt": now,
            "provenance": record["provenance"], "subject": {"kind": "WorkflowExecution", "id": execution_id},
            "sequence": 100 + len(source.get("resumeIds", ())) * 2,
            "eventType": "WorkflowExecutionStarted", "payload": {"status": "RUNNING", "resumeId": resume_id}}
        view.append_event(event)
        return view.get(resume_id)

    def _verify_task(self, view, workflow, resource, task, dependencies, now):
        if (task.get("workflowExecutionId") != workflow["id"] or task.get("traceId") != workflow["traceId"]
                or task.get("provenance", {}).get("repositoryRevision") != workflow["repositoryRevision"]):
            raise ResumeError("Task ownership/revision is inconsistent")
        context = resolve_resume_context(view, workflow, task)
        for field, kind in (("generatedArtifactIds", "GeneratedArtifact"), ("agentInvocationIds", "AgentInvocation"),
                            ("toolInvocationIds", "ToolInvocation"), ("evaluationResultIds", "EvaluationResult"),
                            ("policyDecisionIds", "PolicyDecision")):
            for linked in task.get(field, ()):
                obj = view.get(linked)
                if (obj is None or obj.get("kind") != kind or
                        obj.get("workflowExecutionId", obj.get("provenance", {}).get("workflowExecutionId")) != workflow["id"]):
                    raise ResumeError("referenced Task evidence is missing or has inconsistent ownership")
        if resource.data["spec"].get("agentRef") and context is None and task["status"] == "SUCCEEDED":
            raise ResumeError("successful cognitive Task has no ContextPackage")
        if context:
            provenance_items = [context.get("provenance", {})]
            for element in context["elements"]:
                if element["type"] == "task" and element["content"] != resource.data:
                    raise ResumeError("pinned Task Resource content differs from its ContextPackage")
                provenance_items.append(element.get("provenance", {}))
                content = element.get("content")
                if isinstance(content, Mapping) and content.get("kind") and content.get("metadata", {}).get("version"):
                    pinned = self.resources.get(ResourceRef(content["kind"], content["metadata"]["name"], content["metadata"]["version"]))
                    if pinned is None or content != pinned.data:
                        raise ResumeError("context Resource snapshot differs from the pinned graph")
            for provenance in provenance_items:
                for ref in provenance.get("inputArtifactRefs", ()):
                    obj = view.get(ref["generatedArtifactId"])
                    if obj is None or obj.get("contentAddress") != ref.get("contentAddress"):
                        raise ResumeError("upstream artifact digest binding is inconsistent")
        for dep_id in task.get("dependencyTaskExecutionIds", ()):
            dep = view.get(dep_id)
            if (dep is None or dep.get("workflowExecutionId") != workflow["id"]
                    or task["status"] != "PENDING" and dep.get("status") != "SUCCEEDED"):
                raise ResumeError("upstream Task evidence is missing or not successful")
        actual_dependencies = {ResourceRef.from_mapping(view.get(d)["taskRef"])
                               for d in task.get("dependencyTaskExecutionIds", ())}
        if actual_dependencies != set(dependencies):
            raise ResumeError("Task dependency identities differ from the pinned DAG")
        for obj in view.list_by_task_execution(task["id"]):
            if obj.get("kind") == "PolicyDecision" and obj.get("decision") == "DENY":
                raise ResumeError("resume cannot bypass a persisted Policy denial")
            if obj.get("kind") == "GeneratedArtifact":
                if obj.get("repositoryRevision") != workflow["repositoryRevision"]:
                    raise ResumeError("artifact revision mismatch")
                raw = self.artifacts.get_content(obj["id"])
                if "sha256:" + sha256(raw).hexdigest() != obj.get("contentAddress"):
                    raise ResumeError("artifact content digest mismatch")
            if obj.get("kind") == "Approval":
                if obj.get("status") in {"REJECTED", "EXPIRED"}:
                    raise ResumeError("resume cannot bypass a rejected or expired approval")
                if obj.get("status") == "PENDING" and obj.get("expiresAt") and datetime.fromisoformat(obj["expiresAt"].replace("Z", "+00:00")) <= datetime.fromisoformat(now.replace("Z", "+00:00")):
                    raise ResumeError("resume approval has expired")
