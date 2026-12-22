"""GeneratePatch Task handler composed from governed AEP runtime boundaries."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import PurePosixPath
from typing import Any

from aep.agent_invocation import AgentInvocationContractError, invoke_agent
from aep.agent_resolver import AgentResolutionError, AgentToolDeniedError
from aep.model_admission import resolve_agent_with_budget
from aep.analyze_issue import (
    AnalyzeIssueContractError,
    AnalyzeIssueTaskHandler,
    _artifact_resource_refs,
    _correlation,
    _failure_class,
    _model_configuration,
    _ref_record,
    _required_ref,
    _spec,
)
from aep.context_builder import ContextBuilderError
from aep.execution_budgets import ExecutionBudgetExceeded
from aep.filesystem_tool import FilesystemTool
from aep.generated_artifact_store import GeneratedArtifactStoreError
from aep.git_tool import GitTool
from aep.localized_patch import LocalizedPatchError, apply_localized_operations
from aep.patch_evaluation import PatchEvaluationContractError, evaluate_patch
from aep.planning_evidence import (
    CandidateReconciliationError,
    PlanningEvidenceError,
    PlanningEvidenceInspectionError,
    evaluate_path_predicates,
    reconcile_dispositions,
    scope_disposition,
    _region_span,
)
from aep.resource_loader import Resource, ResourceRef
from aep.runtime_store import RuntimeObject, RuntimeStoreError
from aep.task_execution import FailureClass
from aep.tool_runtime import (
    AuthorizationHook,
    ToolCaller,
    ToolFailureClass,
    ToolRequest,
    ToolResult,
    ToolResultStatus,
)
from aep.workflow_scheduler import TaskExecutionResult


JsonMapping = Mapping[str, Any]


class GeneratePatchContractError(AnalyzeIssueContractError):
    """Raised when GeneratePatch inputs cannot be bound safely."""


class DisallowedPatchPathError(GeneratePatchContractError):
    """Raised before mutation when model output exceeds the plan boundary."""


class RejectedPatchCandidateError(GeneratePatchContractError):
    """A syntactically formed model candidate failed deterministic safety proof."""


class GeneratePatchTaskHandler(AnalyzeIssueTaskHandler):
    """Author scoped workspace changes and publish an evaluated patch."""

    task_name = "generate-patch"
    task_label = "GeneratePatch"
    invocation_label = "Code Generator"
    artifact_type = "PATCH"
    artifact_actor = "generate-patch-task-handler"
    runtime_id_namespace = "generate-patch"

    def __init__(
        self,
        *,
        filesystem_tool: FilesystemTool,
        workspace_git_tool: GitTool,
        evaluation_git_tool: GitTool,
        authorize_filesystem: AuthorizationHook,
        authorize_git: AuthorizationHook,
        working_branch: str,
        tool_timeout_ms: int | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if not isinstance(filesystem_tool, FilesystemTool):
            raise TypeError("filesystem_tool must be a FilesystemTool")
        if not isinstance(workspace_git_tool, GitTool):
            raise TypeError("workspace_git_tool must be a GitTool")
        if not isinstance(evaluation_git_tool, GitTool):
            raise TypeError("evaluation_git_tool must be a GitTool")
        if not callable(authorize_filesystem) or not callable(authorize_git):
            raise TypeError("Tool authorization hooks must be callable")
        if not isinstance(working_branch, str) or not working_branch:
            raise ValueError("working_branch must be a non-empty string")
        if tool_timeout_ms is not None and (
            not isinstance(tool_timeout_ms, int)
            or isinstance(tool_timeout_ms, bool)
            or tool_timeout_ms < 1
        ):
            raise ValueError("tool_timeout_ms must be a positive integer")
        self._filesystem_tool = filesystem_tool
        self._workspace_git_tool = workspace_git_tool
        self._evaluation_git_tool = evaluation_git_tool
        self._authorize_filesystem = authorize_filesystem
        self._authorize_git = authorize_git
        self._working_branch = working_branch
        self._tool_timeout_ms = 5_000 if tool_timeout_ms is None else tool_timeout_ms
        self._tool_timeout_override = tool_timeout_ms

    def execute(
        self, task: Resource, task_execution: RuntimeObject
    ) -> TaskExecutionResult:
        """Run one already-running GeneratePatch attempt."""

        applied: list[dict[str, str]] = []
        targets_by_path: dict[str, JsonMapping] = {}
        filesystem_write_ref: JsonMapping | None = None
        active_invocation_id: str | None = None
        try:
            workflow, event = self._validate_inputs(task, task_execution)
            plan, producer_id = self._implementation_plan(task_execution, workflow)
            allowed_paths = _allowed_paths(plan)
            unsupported_paths = _unsupported_paths(plan, allowed_paths)
            if unsupported_paths:
                raise GeneratePatchContractError(
                    f"IMPLEMENTATION_PLAN contains unsupported path decisions: {list(unsupported_paths)!r}"
                )
            required_change_paths = _required_change_paths(plan, allowed_paths)
            deletion_authorized_paths = _deletion_authorized_paths(plan, allowed_paths)
            no_change_paths = _no_change_paths(plan, allowed_paths)
            required_insertions = _required_insertions(plan, allowed_paths)
            unsupported_criteria = _unsupported_acceptance_criteria(
                plan, required_change_paths
            )
            task_spec = _spec(task)
            patch_evaluation = self._patch_evaluation(task_spec)
            reconciliation_evaluation = (
                self._reconciliation_evaluation(task_spec)
                if "authorizedPaths" in plan else None
            )
            output_schema = task_spec.get("outputs")
            if not isinstance(output_schema, Mapping) or not output_schema:
                raise GeneratePatchContractError("GeneratePatch Task requires spec.outputs")

            filesystem_read_ref = self._context_filesystem_ref(task_spec)
            git_read_ref = self._context_git_ref(task_spec)
            clean_result, clean_evidence = self._invoke_git_diff(
                invocation_id=self._runtime_id("toolinvocation", f"{task_execution['id']}:git:preflight"),
                task_execution=task_execution,
                tool_ref=git_read_ref,
                paths=allowed_paths,
                include_ignored=True,
            )
            self._attach(task_execution["id"], {"toolInvocationIds": [clean_evidence["id"]]})
            if clean_result.status is not ToolResultStatus.SUCCEEDED:
                return _tool_failure(clean_result, "Git preflight")
            clean_output = clean_result.output_record() if clean_result.output is not None else {}
            clean_diff = clean_output.get("diff")
            if (
                clean_output.get("revision") != workflow["repositoryRevision"]
                or clean_output.get("changedFiles")
                or (isinstance(clean_diff, Mapping) and clean_diff.get("byteLength") != 0)
            ):
                raise GeneratePatchContractError(
                    "GeneratePatch requires a clean checkout at the recorded repository revision"
                )
            editable_target_max_bytes = max(
                1, int(task_spec["inputContextTokenBudget"]) * 4
            )
            editable_targets = self._read_editable_targets(
                task_execution=task_execution,
                repository_revision=str(workflow["repositoryRevision"]),
                paths=allowed_paths,
                tool_ref=filesystem_read_ref,
                max_bytes=editable_target_max_bytes,
            )
            self._verify_targets_at_revision(
                task_execution=task_execution,
                repository_revision=str(workflow["repositoryRevision"]),
                paths=allowed_paths,
                targets=editable_targets,
                tool_ref=git_read_ref,
                max_bytes=editable_target_max_bytes,
            )
            if "authorizedPaths" in plan:
                _verify_plan_evidence_targets(
                    plan, str(workflow["repositoryRevision"]), editable_targets
                )
                insertion_no_change_paths = tuple(
                    path for path in no_change_paths
                    if any(item["path"] == path for item in required_insertions)
                )
                if insertion_no_change_paths:
                    _verify_no_change_targets(
                        insertion_no_change_paths, required_insertions, editable_targets,
                        regions_by_path=_single_regions_by_path(plan),
                        max_bytes=editable_target_max_bytes,
                    )
            else:
                _verify_no_change_targets(
                    no_change_paths, required_insertions, editable_targets,
                    max_bytes=editable_target_max_bytes,
                )
            context_package = self._context_builder.build(
                task=task,
                task_execution=task_execution,
                workflow_execution=workflow,
                event=event,
                knowledge_bases=self._resolve_declared(
                    task_spec.get("knowledgeBases", ()), "KnowledgeBase"
                ),
                policies=self._resolve_declared(task_spec.get("policies", ()), "Policy"),
                prior_task_execution_ids=(producer_id,),
                editable_targets=editable_targets,
                created_at=self._timestamp(),
            )
            self._attach(task_execution["id"], {"contextPackageId": context_package["id"]})

            agent_ref = _required_ref(
                task_spec.get("agentRef"), "Agent", "Task.spec.agentRef"
            )
            resolved_agent, budget = resolve_agent_with_budget(
                task.ref,
                agent_ref,
                self._resources,
                correlation=_correlation(task_execution),
                resolved_at=self._timestamp(),
                store=self._runtime_store,
                workflow_execution=workflow,
                input_tokens=context_package.get("tokenCount"),
                validate_resolved=lambda agent: self._validate_resolved_contract(agent, output_schema),
            )
            resolved = resolved_agent.as_dict()
            saved_agent = self._runtime_store.create(
                resolved,
                deterministic_key=f"resolved-agent:{task_execution['id']}",
            )
            if dict(saved_agent) != resolved:
                raise GeneratePatchContractError(
                    "TaskExecution already has a different ResolvedAgent"
                )
            self._attach(task_execution["id"], {"resolvedAgentId": saved_agent["id"]})
            tools = self._authorized_tools(saved_agent)

            prompt = self._require_resource(
                ResourceRef.from_mapping(dict(saved_agent["promptRef"])), "Prompt"
            )
            model = self._require_resource(
                ResourceRef.from_mapping(dict(saved_agent["modelRef"])), "Model"
            )
            invocation_id = self._runtime_id(
                "agentinvocation", str(task_execution["id"])
            )
            active_invocation_id = invocation_id
            invocation = invoke_agent(
                store=self._runtime_store,
                invocation_id=invocation_id,
                model_invocation_id=self._runtime_id(
                    "modelinvocation", str(task_execution["id"])
                ),
                resolved_agent=saved_agent,
                context_package=context_package,
                prompt=prompt.data,
                model_configuration=_model_configuration(model, saved_agent),
                adapter=self._model_adapter,
                started_at=self._timestamp(),
                completed_at=self._timestamp(),
                budget=budget,
                clock=self._timestamp,
            )
            self._attach(task_execution["id"], {"agentInvocationIds": [invocation_id]})
            if invocation["status"] != "SUCCEEDED":
                failure = invocation.get("failure", {})
                return TaskExecutionResult.failure(
                    _failure_class(failure.get("class")),
                    str(failure.get("message") or "Code Generator invocation failed"),
                )

            changes = _validated_changes(
                invocation.get("output"), allowed_paths, editable_targets,
                repository_revision=str(workflow["repositoryRevision"]),
                regions_by_path=_regions_by_path(plan),
                rewrite_authorized_paths=_rewrite_authorized_paths(plan, allowed_paths),
                required_insertions=required_insertions,
            )
            reconciliation = None
            reconciliation_id = None
            if "authorizedPaths" in plan:
                dispositions = _validated_dispositions(invocation.get("output"), allowed_paths, changes)
                disposition_by_path = {item["path"]: item["disposition"] for item in dispositions}
                if any(disposition_by_path[path] != "NO_CHANGE" for path in no_change_paths):
                    raise GeneratePatchContractError("planning-time no-change paths must retain NO_CHANGE")
                assert reconciliation_evaluation is not None
                reconciliation_ref = _ref_record(reconciliation_evaluation.ref)
                reconciliation_id = self._runtime_id(
                    "evaluationresult", f"{task_execution['id']}:plan-reconciliation"
                )
                timestamp = self._timestamp()
                try:
                    reconciliation = reconcile_dispositions(
                        plan_id=str(plan["_artifactId"]), repository_revision=str(workflow["repositoryRevision"]),
                        original_required_paths=required_change_paths,
                        targets=[item for item in editable_targets if item["path"] in required_change_paths],
                        dispositions=[item for item in dispositions if item["path"] in required_change_paths],
                        postconditions_by_path=_postconditions_by_path(plan),
                        regions_by_path=_single_regions_by_path(plan),
                        evaluator_ref=_ref_record(reconciliation_evaluation.ref),
                        proposed_contents_by_path={
                            item["path"]: item["content"] for item in changes
                            if item["operation"] == "write"
                        },
                        deleted_paths=tuple(
                            item["path"] for item in changes
                            if item["operation"] == "delete"
                        ),
                        required_insertions_by_path={
                            path: tuple(
                                item["value"] for item in required_insertions
                                if item["path"] == path
                            )
                            for path in required_change_paths
                        },
                        max_bytes=editable_target_max_bytes,
                    )
                except (
                    CandidateReconciliationError,
                    PlanningEvidenceInspectionError,
                ) as error:
                    self._runtime_store.create({
                        "apiVersion": "aep.dev/v1alpha1", "kind": "EvaluationResult",
                        "id": reconciliation_id, "traceId": task_execution["traceId"],
                        "createdAt": timestamp, "updatedAt": timestamp,
                        "provenance": {"actor": "plan-reconciliation-evaluator",
                            "workflowExecutionId": workflow["id"], "taskExecutionId": task_execution["id"],
                            "repositoryRevision": workflow["repositoryRevision"],
                            "resourceRefs": [reconciliation_ref]},
                        "taskExecutionId": task_execution["id"],
                        "evaluationRef": reconciliation_ref,
                        "target": {"type": "AgentInvocation", "id": invocation_id},
                        "status": "SUCCEEDED", "outcome": "FAIL",
                        "evidence": {
                            "planArtifactId": str(plan["_artifactId"]),
                            "repositoryRevision": str(workflow["repositoryRevision"]),
                            "reason": "CANDIDATE_POSTIMAGE_REJECTED",
                        },
                        "logs": [str(error)],
                        "startedAt": timestamp, "completedAt": timestamp,
                    }, deterministic_key=f"plan-reconciliation:{task_execution['id']}")
                    self._attach(
                        task_execution["id"],
                        {"evaluationResultIds": [reconciliation_id]},
                    )
                    raise RejectedPatchCandidateError(str(error)) from error
                except PlanningEvidenceError as error:
                    raise GeneratePatchContractError(str(error)) from error
                self._runtime_store.create({
                    "apiVersion": "aep.dev/v1alpha1", "kind": "EvaluationResult",
                    "id": reconciliation_id, "traceId": task_execution["traceId"],
                    "createdAt": timestamp, "updatedAt": timestamp,
                    "provenance": {"actor": "plan-reconciliation-evaluator",
                        "workflowExecutionId": workflow["id"], "taskExecutionId": task_execution["id"],
                        "repositoryRevision": workflow["repositoryRevision"],
                        "resourceRefs": [reconciliation_ref]},
                    "taskExecutionId": task_execution["id"],
                    "evaluationRef": reconciliation_ref,
                    "target": {"type": "AgentInvocation", "id": invocation_id},
                    "status": "SUCCEEDED", "outcome": "PASS", "evidence": reconciliation,
                    "startedAt": timestamp, "completedAt": timestamp,
                }, deterministic_key=f"plan-reconciliation:{task_execution['id']}")
                self._attach(task_execution["id"], {"evaluationResultIds": [reconciliation_id]})
                effective_required = tuple(reconciliation["effectiveRequiredPaths"])
                effective_no_change = tuple(sorted(set(no_change_paths) | set(reconciliation["verifiedNoChangePaths"])))
            else:
                effective_required = required_change_paths
                effective_no_change = no_change_paths
            missing = sorted(set(effective_required) - {item["path"] for item in changes})
            if missing:
                raise GeneratePatchContractError(
                    f"Code Generator omitted required planned files: {missing!r}"
                )
            verified_targets = self._read_editable_targets(
                task_execution=task_execution,
                repository_revision=str(workflow["repositoryRevision"]),
                paths=allowed_paths,
                tool_ref=filesystem_read_ref,
                purpose="preimage-verification",
                max_bytes=max(1, int(task_spec["inputContextTokenBudget"]) * 4),
            )
            if any(
                current["exists"] != original["exists"]
                or current["preimageSha256"] != original["preimageSha256"]
                or current["mode"] != original["mode"]
                for current, original in zip(verified_targets, editable_targets, strict=True)
            ):
                raise GeneratePatchContractError(
                    "editable target preimage changed after ContextPackage construction"
                )
            targets_by_path = {item["path"]: item for item in editable_targets}
            filesystem_write_ref = tools["filesystem"]["ref"]
            for index, change in enumerate(changes):
                target = targets_by_path[change["path"]]
                if change["operation"] == "delete" and (
                    not target["exists"]
                    or change["path"] not in deletion_authorized_paths
                ):
                    raise GeneratePatchContractError(
                        f"Code Generator delete for {change['path']!r} is not deletion-authorized"
                    )
                operation = "compare_delete" if change["operation"] == "delete" else "compare_write"
                payload: dict[str, Any] = {
                    "operation": operation, "path": change["path"],
                    "expectedExists": target["exists"], "expectedSha256": target["preimageSha256"],
                    "expectedMode": target["mode"],
                }
                if operation == "compare_write":
                    payload["content"] = change["content"]
                request = ToolRequest(
                    tool_ref=tools["filesystem"]["ref"],
                    input=payload,
                    caller=ToolCaller(kind="AgentInvocation", id=invocation_id),
                    capabilities=("filesystem.write",),
                    timeout_ms=self._tool_timeout_ms,
                    correlation=_correlation(task_execution),
                )
                tool_id = self._runtime_id(
                    "toolinvocation", f"{task_execution['id']}:filesystem:{index}"
                )
                result, evidence = self._filesystem_tool.invoke(
                    invocation_id=tool_id,
                    task_execution_id=str(task_execution["id"]),
                    request=request,
                    authorize=self._authorize_filesystem,
                )
                if result.status is not ToolResultStatus.SUCCEEDED:
                    self._rollback_applied_changes(
                        task_execution=task_execution,
                        invocation_id=invocation_id,
                        tool_ref=tools["filesystem"]["ref"],
                        targets=targets_by_path,
                        applied=applied,
                    )
                    return _tool_failure(result, f"Filesystem write for {change['path']!r}")
                applied.append(change)
                self._attach(task_execution["id"], {"toolInvocationIds": [evidence["id"]]})

            diff_id = self._runtime_id(
                "toolinvocation", f"{task_execution['id']}:git:diff"
            )
            diff_result, diff_evidence = self._invoke_git_diff(
                invocation_id=diff_id,
                task_execution=task_execution,
                tool_ref=tools["git"]["ref"],
                paths=allowed_paths,
            )
            self._attach(task_execution["id"], {"toolInvocationIds": [diff_evidence["id"]]})
            if diff_result.status is not ToolResultStatus.SUCCEEDED:
                self._rollback_applied_changes(task_execution=task_execution, invocation_id=invocation_id, tool_ref=tools["filesystem"]["ref"], targets=targets_by_path, applied=applied)
                return _tool_failure(diff_result, "Git diff")
            diff_output = diff_result.output_record()
            patch = diff_output.get("diff") if isinstance(diff_output, Mapping) else None
            patch_text = patch.get("text") if isinstance(patch, Mapping) else None
            all_no_change = not changes and set(effective_no_change) == set(allowed_paths)
            if not isinstance(patch_text, str) or (not patch_text and not all_no_change):
                self._rollback_applied_changes(task_execution=task_execution, invocation_id=invocation_id, tool_ref=tools["filesystem"]["ref"], targets=targets_by_path, applied=applied)
                return TaskExecutionResult.failure(
                    FailureClass.EVALUATION, "GeneratePatch produced an empty patch"
                )
            changed_files = (
                [] if all_no_change else _changed_paths(diff_output.get("changedFiles"))
            )

            artifact_id = self._runtime_id(
                "generatedartifact", str(task_execution["id"])
            )
            evaluation_id = self._runtime_id(
                "evaluationresult", str(task_execution["id"])
            )
            evaluation_ref = _ref_record(patch_evaluation.ref)
            metadata = {
                "apiVersion": "aep.dev/v1alpha1",
                "kind": "GeneratedArtifact",
                "id": artifact_id,
                "traceId": task_execution["traceId"],
                "createdAt": self._timestamp(),
                "updatedAt": self._timestamp(),
                "provenance": {
                    "actor": self.artifact_actor,
                    "workflowExecutionId": workflow["id"],
                    "taskExecutionId": task_execution["id"],
                    "repositoryRevision": workflow["repositoryRevision"],
                    "resourceRefs": _artifact_resource_refs(
                        saved_agent, evaluation_ref
                    ),
                },
                "taskExecutionId": task_execution["id"],
                "artifactType": "PATCH",
                "repositoryRevision": workflow["repositoryRevision"],
                "mediaType": "text/x-diff; charset=utf-8",
                "contentAddress": "sha256:"
                + sha256(patch_text.encode("utf-8")).hexdigest(),
                "evaluationResultIds": ([reconciliation_id] if reconciliation_id else []) + [evaluation_id],
                "changedFiles": changed_files,
                "localizedPreservation": [
                    json.loads(item["localizedPreservation"])
                    for item in changes if "localizedPreservation" in item
                ],
                "localizedOperations": [
                    operation
                    for item in changes if "localizedOperations" in item
                    for operation in json.loads(item["localizedOperations"])
                ],
            }
            evaluation_result = evaluate_patch(
                store=self._runtime_store,
                git_adapter=self._evaluation_git_tool.adapter,
                authorize_git=self._authorize_git,
                result_id=evaluation_id,
                task_execution_id=str(task_execution["id"]),
                evaluation_ref=evaluation_ref,
                patch_artifact=metadata,
                patch_content=patch_text,
                expected_revision=str(workflow["repositoryRevision"]),
                allowed_paths=allowed_paths,
                required_paths=effective_required,
                no_change_paths=effective_no_change,
                deletion_authorized_paths=deletion_authorized_paths,
                required_insertions=tuple(
                    item for item in required_insertions
                    if item["path"] not in effective_no_change
                ),
                postimage_contents_by_path={
                    item["path"]: item["content"] for item in changes
                    if item["operation"] == "write"
                },
                unsupported_acceptance_criteria=unsupported_criteria,
                evaluator_requirements=tuple({
                    "selectionId": item["selectionId"], "criterion": item["criterion"],
                    "owner": item["owningEvaluator"], "requirementId": item["requirementId"],
                    **({"criterionId": item["criterionId"]} if "criterionId" in item else {}),
                    **({"scopeBinding": item["scopeBinding"]} if "scopeBinding" in item else {}),
                } for item in plan.get("_trustedEvaluatorEvidence", ())),
                working_branch=self._working_branch,
                correlation=_correlation(task_execution),
                timestamp=self._timestamp(),
                provenance={
                    "actor": "patch-evaluator",
                    "workflowExecutionId": workflow["id"],
                    "taskExecutionId": task_execution["id"],
                    "repositoryRevision": workflow["repositoryRevision"],
                    "resourceRefs": [evaluation_ref, tools["git"]["ref"]],
                },
                git_tool_ref=tools["git"]["ref"],
                git_tool=self._evaluation_git_tool,
                tool_invocation_id=self._runtime_id(
                    "toolinvocation", f"{task_execution['id']}:git:check-patch"
                ),
                timeout_ms=self._git_timeout_ms(tools["git"]["ref"]),
            )
            evaluation_tool_id = evaluation_result["evidence"]["git"].get(
                "toolInvocationId"
            )
            if isinstance(evaluation_tool_id, str):
                self._attach(
                    task_execution["id"],
                    {"toolInvocationIds": [evaluation_tool_id]},
                )
            self._attach(task_execution["id"], {"evaluationResultIds": [evaluation_id]})
            if evaluation_result["outcome"] != "PASS":
                details = "; ".join(evaluation_result.get("logs", ()))
                rejected_metadata = dict(metadata)
                rejected_metadata["retentionState"] = "REJECTED_NON_PUBLISHABLE"
                rejected_metadata["publicationEligibility"] = "REJECT"
                rejected = self._artifact_store.publish(rejected_metadata, patch_text)
                self._attach(task_execution["id"], {"generatedArtifactIds": [rejected["id"]]})
                self._rollback_applied_changes(task_execution=task_execution, invocation_id=invocation_id, tool_ref=tools["filesystem"]["ref"], targets=targets_by_path, applied=applied)
                return TaskExecutionResult.failure(
                    FailureClass.RECOVERABLE if evaluation_result.get("failure", {}).get("class") == "RECOVERABLE"
                    else FailureClass.EVALUATION,
                    f"GeneratePatch failed Patch Evaluation: {details}",
                )
            if changed_files != evaluation_result["evidence"]["changedFiles"]:
                self._rollback_applied_changes(task_execution=task_execution, invocation_id=invocation_id, tool_ref=tools["filesystem"]["ref"], targets=targets_by_path, applied=applied)
                applied.clear()
                raise GeneratePatchContractError(
                    "Git diff and Patch Evaluation changed-file evidence disagree"
                )

            artifact = self._artifact_store.publish(metadata, patch_text)
            self._attach(task_execution["id"], {"generatedArtifactIds": [artifact["id"]]})
            return TaskExecutionResult.success()
        except ExecutionBudgetExceeded as error:
            self._rollback_if_needed(task_execution, active_invocation_id, filesystem_write_ref, targets_by_path, applied)
            return TaskExecutionResult.failure(
                FailureClass.POLICY, str(error.decision["message"])
            )
        except AgentToolDeniedError as error:
            self._rollback_if_needed(task_execution, active_invocation_id, filesystem_write_ref, targets_by_path, applied)
            return TaskExecutionResult.failure(FailureClass.POLICY, str(error))
        except DisallowedPatchPathError as error:
            self._rollback_if_needed(task_execution, active_invocation_id, filesystem_write_ref, targets_by_path, applied)
            return TaskExecutionResult.failure(FailureClass.POLICY, str(error))
        except RejectedPatchCandidateError as error:
            self._rollback_if_needed(task_execution, active_invocation_id, filesystem_write_ref, targets_by_path, applied)
            current = self._runtime_store.get(str(task_execution["id"]))
            if not current or not current.get("evaluationResultIds"):
                candidate_evaluation = reconciliation_evaluation or patch_evaluation
                candidate_ref = _ref_record(candidate_evaluation.ref)
                candidate_id = self._runtime_id(
                    "evaluationresult", f"{task_execution['id']}:candidate-rejection"
                )
                timestamp = self._timestamp()
                self._runtime_store.create({
                    "apiVersion": "aep.dev/v1alpha1", "kind": "EvaluationResult",
                    "id": candidate_id, "traceId": task_execution["traceId"],
                    "createdAt": timestamp, "updatedAt": timestamp,
                    "provenance": {"actor": "localized-candidate-evaluator",
                        "workflowExecutionId": workflow["id"],
                        "taskExecutionId": task_execution["id"],
                        "repositoryRevision": workflow["repositoryRevision"],
                        "resourceRefs": [candidate_ref]},
                    "taskExecutionId": task_execution["id"],
                    "evaluationRef": candidate_ref,
                    "target": {"type": "AgentInvocation", "id": active_invocation_id},
                    "status": "SUCCEEDED", "outcome": "FAIL",
                    "evidence": {
                        "repositoryRevision": str(workflow["repositoryRevision"]),
                        "reason": "LOCALIZED_CANDIDATE_REJECTED",
                        "diagnostic": str(error).split(":", 1)[0],
                    },
                    "startedAt": timestamp, "completedAt": timestamp,
                }, deterministic_key=f"candidate-rejection:{task_execution['id']}")
                self._attach(
                    task_execution["id"], {"evaluationResultIds": [candidate_id]}
                )
            return TaskExecutionResult.failure(FailureClass.EVALUATION, str(error))
        except (
            AgentResolutionError,
            AgentInvocationContractError,
            AnalyzeIssueContractError,
            ContextBuilderError,
            GeneratedArtifactStoreError,
            PatchEvaluationContractError,
            RuntimeStoreError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            self._rollback_if_needed(task_execution, active_invocation_id, filesystem_write_ref, targets_by_path, applied)
            return TaskExecutionResult.failure(FailureClass.CONFIGURATION, str(error))

    def _rollback_if_needed(
        self, task_execution: JsonMapping, invocation_id: str | None,
        tool_ref: JsonMapping | None, targets: Mapping[str, JsonMapping],
        applied: Sequence[Mapping[str, str]],
    ) -> None:
        if applied and invocation_id is not None and tool_ref is not None:
            self._rollback_applied_changes(
                task_execution=task_execution, invocation_id=invocation_id,
                tool_ref=tool_ref, targets=targets, applied=applied,
            )
            if isinstance(applied, list):
                applied.clear()

    def _rollback_applied_changes(
        self,
        *,
        task_execution: JsonMapping,
        invocation_id: str,
        tool_ref: JsonMapping,
        targets: Mapping[str, JsonMapping],
        applied: Sequence[Mapping[str, str]],
    ) -> None:
        """Restore already-mutated files when a later compare-write fails."""

        for index, change in enumerate(reversed(applied)):
            target = targets[change["path"]]
            if change["operation"] == "delete":
                payload = {
                    "operation": "compare_write", "path": change["path"],
                    "content": target["content"], "expectedExists": False,
                    "expectedSha256": sha256(b"").hexdigest(),
                    "expectedMode": None,
                    "mode": target["mode"],
                }
            elif target["exists"]:
                payload = {
                    "operation": "compare_write",
                    "path": change["path"],
                    "content": target["content"],
                    "expectedExists": True,
                    "expectedSha256": sha256(change["content"].encode()).hexdigest(),
                    "expectedMode": target["mode"],
                }
            else:
                payload = {
                    "operation": "compare_delete",
                    "path": change["path"],
                    "expectedExists": True,
                    "expectedSha256": sha256(change["content"].encode()).hexdigest(),
                    "expectedMode": 0o600,
                }
            request = ToolRequest(
                tool_ref=tool_ref,
                input=payload,
                caller=ToolCaller(kind="TaskExecution", id=str(task_execution["id"])),
                capabilities=("filesystem.write",),
                timeout_ms=self._tool_timeout_ms,
                correlation=_correlation(task_execution),
            )
            result, evidence = self._filesystem_tool.invoke(
                invocation_id=self._runtime_id(
                    "toolinvocation", f"{task_execution['id']}:filesystem:rollback:{index}"
                ),
                task_execution_id=str(task_execution["id"]),
                request=request,
                authorize=self._authorize_filesystem,
            )
            self._attach(task_execution["id"], {"toolInvocationIds": [evidence["id"]]})
            if result.status is not ToolResultStatus.SUCCEEDED:
                raise GeneratePatchContractError(
                    f"failed to roll back {change['path']!r} after a write failure"
                )

    def _read_editable_targets(
        self, *, task_execution: JsonMapping, repository_revision: str, paths: Sequence[str],
        tool_ref: JsonMapping,
        max_bytes: int = 4 * 1024 * 1024,
        purpose: str = "editable-target",
    ) -> tuple[dict[str, Any], ...]:
        targets: list[dict[str, Any]] = []
        for index, path in enumerate(paths):
            request = ToolRequest(
                tool_ref=tool_ref,
                input={"operation": "read", "path": path, "maxBytes": max_bytes},
                caller=ToolCaller(kind="ContextBuilder", id=str(task_execution["id"])),
                capabilities=("filesystem.read",),
                timeout_ms=self._tool_timeout_ms,
                correlation=_correlation(task_execution),
            )
            invocation_id = self._runtime_id(
                "toolinvocation", f"{task_execution['id']}:{purpose}:{index}"
            )
            result, evidence = self._filesystem_tool.invoke(
                invocation_id=invocation_id,
                task_execution_id=str(task_execution["id"]),
                request=request,
                authorize=self._authorize_filesystem,
            )
            self._attach(task_execution["id"], {"toolInvocationIds": [evidence["id"]]})
            if (
                result.status is not ToolResultStatus.SUCCEEDED
                and result.failure_class is not ToolFailureClass.NOT_FOUND
            ):
                if result.failure_class is ToolFailureClass.POLICY:
                    raise AgentToolDeniedError(
                        f"editable target read for {path!r} was denied by policy"
                    )
                raise GeneratePatchContractError(
                    f"editable target {path!r} could not be materialized: "
                    f"{result.failure_class.value if result.failure_class else result.status.value}"
                )
            exists = result.status is ToolResultStatus.SUCCEEDED
            output = result.output_record() if exists else {}
            content = output.get("content", "")
            if "\x00" in content:
                raise GeneratePatchContractError(
                    f"editable target {path!r} contains binary NUL bytes"
                )
            digest = output.get("sha256", sha256(b"").hexdigest())
            targets.append({
                "path": path,
                "exists": exists,
                "content": content,
                "preimageSha256": digest,
                "mode": output.get("mode"),
                "repositoryRevision": repository_revision,
                "provenance": {
                    "actor": "context-builder",
                    "taskExecutionId": task_execution["id"],
                    "repositoryRevision": repository_revision,
                    "resourceRefs": [],
                },
            })
        return tuple(targets)

    def _verify_targets_at_revision(
        self, *, task_execution: JsonMapping, repository_revision: str,
        paths: Sequence[str], targets: Sequence[JsonMapping], tool_ref: JsonMapping,
        max_bytes: int,
    ) -> None:
        for index, (path, target) in enumerate(zip(paths, targets, strict=True)):
            request = ToolRequest(
                tool_ref=tool_ref,
                input={"operation": "read_blob", "expectedRevision": repository_revision,
                       "branch": self._working_branch, "paths": [path], "maxBytes": max_bytes},
                caller=ToolCaller(kind="TaskExecution", id=str(task_execution["id"])),
                capabilities=("git.read",), timeout_ms=self._git_timeout_ms(tool_ref),
                correlation=_correlation(task_execution),
            )
            result, evidence = self._workspace_git_tool.invoke(
                invocation_id=self._runtime_id(
                    "toolinvocation", f"{task_execution['id']}:git:editable-blob:{index}"
                ),
                task_execution_id=str(task_execution["id"]), request=request,
                authorize=self._authorize_git,
            )
            self._attach(task_execution["id"], {"toolInvocationIds": [evidence["id"]]})
            output = result.output_record() if result.output is not None else {}
            blob = output.get("blob")
            if result.status is not ToolResultStatus.SUCCEEDED or not isinstance(blob, Mapping):
                raise GeneratePatchContractError(
                    f"editable target {path!r} could not be bound to the recorded Git revision"
                )
            blob_mode = blob.get("mode")
            target_mode = target.get("mode")
            if (
                blob.get("exists") != target.get("exists")
                or blob.get("sha256") != target.get("preimageSha256")
                or (
                    blob.get("exists")
                    and (not isinstance(blob_mode, int) or not isinstance(target_mode, int)
                         or (blob_mode & 0o111) != (target_mode & 0o111))
                )
            ):
                raise GeneratePatchContractError(
                    f"editable target {path!r} does not match the recorded Git revision"
                )

    def _context_filesystem_ref(self, task_spec: JsonMapping) -> dict[str, str]:
        agent_ref = _required_ref(task_spec.get("agentRef"), "Agent", "Task.spec.agentRef")
        agent = self._require_resource(agent_ref, "Agent")
        matches = []
        for value in _spec(agent).get("toolRefs", ()):
            if isinstance(value, Mapping):
                ref = ResourceRef.from_mapping(dict(value))
                if ref.name == "filesystem":
                    matches.append(ref)
        if len(matches) != 1:
            raise GeneratePatchContractError(
                "GeneratePatch Agent must reference exactly one versioned filesystem Tool"
            )
        self._require_resource(matches[0], "Tool")
        return _ref_record(matches[0])

    def _context_git_ref(self, task_spec: JsonMapping) -> dict[str, str]:
        agent_ref = _required_ref(task_spec.get("agentRef"), "Agent", "Task.spec.agentRef")
        agent = self._require_resource(agent_ref, "Agent")
        matches = []
        for value in _spec(agent).get("toolRefs", ()):
            if isinstance(value, Mapping):
                ref = ResourceRef.from_mapping(dict(value))
                if ref.name == "git":
                    matches.append(ref)
        if len(matches) != 1:
            raise GeneratePatchContractError(
                "GeneratePatch Agent must reference exactly one versioned git Tool"
            )
        self._require_resource(matches[0], "Tool")
        return _ref_record(matches[0])

    def _implementation_plan(
        self, task_execution: JsonMapping, workflow: JsonMapping
    ) -> tuple[dict[str, Any], str]:
        dependencies = task_execution.get("dependencyTaskExecutionIds")
        if (
            isinstance(dependencies, (str, bytes))
            or not isinstance(dependencies, Sequence)
            or len(dependencies) != 1
            or not isinstance(dependencies[0], str)
        ):
            raise GeneratePatchContractError(
                "GeneratePatch requires exactly one dependency TaskExecution"
            )
        producer_id = dependencies[0]
        producer = self._runtime_store.get(producer_id)
        if producer is None or producer.get("status") != "SUCCEEDED":
            raise GeneratePatchContractError(
                "GeneratePatch dependency TaskExecution must be SUCCEEDED"
            )
        producer_ref = producer.get("taskRef")
        if (
            not isinstance(producer_ref, Mapping)
            or producer_ref.get("kind") != "Task"
            or producer_ref.get("name") != "build-implementation-plan"
            or producer_ref.get("version") in {None, "", "latest"}
        ):
            raise GeneratePatchContractError(
                "GeneratePatch dependency must be a versioned build-implementation-plan Task"
            )
        artifacts = self._artifact_store.list_by_task_execution(producer_id)
        plans = [item for item in artifacts if item.get("artifactType") == "IMPLEMENTATION_PLAN"]
        if len(artifacts) != 1 or len(plans) != 1:
            raise GeneratePatchContractError(
                "GeneratePatch requires exactly one prior IMPLEMENTATION_PLAN GeneratedArtifact"
            )
        artifact = plans[0]
        if list(producer.get("generatedArtifactIds", ())) != [artifact.get("id")]:
            raise GeneratePatchContractError(
                "prior IMPLEMENTATION_PLAN is not attached to its producer TaskExecution"
            )
        if artifact.get("repositoryRevision") != workflow.get("repositoryRevision"):
            raise GeneratePatchContractError(
                "prior IMPLEMENTATION_PLAN repository revision does not match WorkflowExecution"
            )
        evaluation_ids = artifact.get("evaluationResultIds")
        if (
            isinstance(evaluation_ids, (str, bytes))
            or not isinstance(evaluation_ids, Sequence)
            or len(evaluation_ids) != 1
            or evaluation_ids[0] not in producer.get("evaluationResultIds", ())
        ):
            raise GeneratePatchContractError(
                "prior IMPLEMENTATION_PLAN must reference its producer EvaluationResult"
            )
        evaluation = self._runtime_store.get(str(evaluation_ids[0]))
        target = evaluation.get("target") if isinstance(evaluation, Mapping) else None
        provenance = evaluation.get("provenance") if isinstance(evaluation, Mapping) else None
        if not (
            isinstance(evaluation, Mapping)
            and evaluation.get("kind") == "EvaluationResult"
            and evaluation.get("status") == "SUCCEEDED"
            and evaluation.get("outcome") == "PASS"
            and evaluation.get("taskExecutionId") == producer_id
            and evaluation.get("traceId") == producer.get("traceId")
            and isinstance(target, Mapping)
            and target.get("type") == "AgentInvocation"
            and target.get("id") in producer.get("agentInvocationIds", ())
            and isinstance(provenance, Mapping)
            and provenance.get("workflowExecutionId") == workflow.get("id")
            and provenance.get("taskExecutionId") == producer_id
            and provenance.get("repositoryRevision") == workflow.get("repositoryRevision")
        ):
            raise GeneratePatchContractError(
                "prior IMPLEMENTATION_PLAN does not have a correlated PASS EvaluationResult"
            )
        raw_content = self._artifact_store.get_content(str(artifact["id"]))
        try:
            content = json.loads(raw_content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise GeneratePatchContractError(
                "IMPLEMENTATION_PLAN content must be valid JSON"
            ) from error
        if not isinstance(content, Mapping):
            raise GeneratePatchContractError(
                "IMPLEMENTATION_PLAN content must be a JSON object"
            )
        result = deepcopy(dict(content))
        result["_artifactId"] = str(artifact["id"])
        context_id = producer.get("contextPackageId")
        context = self._runtime_store.get(str(context_id)) if isinstance(context_id, str) else None
        evidence_ids = result.get("pathEvidence", ())
        evaluator_evidence_ids = result.get("evaluatorEvidence", ())
        if "authorizedPaths" in result:
            trusted = [item.get("content") for item in (context or {}).get("elements", ())
                if isinstance(item, Mapping) and item.get("type") == "planning-evidence"
                and isinstance(item.get("content"), Mapping)]
            selected = [item for item in trusted if item.get("selectionId") in evidence_ids]
            if len(selected) != len(evidence_ids):
                raise GeneratePatchContractError("IMPLEMENTATION_PLAN planning evidence is missing or stale")
            evaluator_selected = [
                item for item in trusted if item.get("selectionId") in evaluator_evidence_ids
            ]
            if len(evaluator_selected) != len(evaluator_evidence_ids) or any(
                item.get("authorizationRole") != "EVALUATOR_ONLY" for item in evaluator_selected
            ):
                raise GeneratePatchContractError(
                    "IMPLEMENTATION_PLAN evaluator evidence is missing, stale, or authorizing"
                )
            result["_trustedPathEvidence"] = selected
            result["_trustedEvaluatorEvidence"] = evaluator_selected
        return result, producer_id

    def _patch_evaluation(self, task_spec: JsonMapping) -> Resource:
        evaluations = self._resolve_declared(task_spec.get("evaluations", ()), "Evaluation")
        patch_evaluations = [item for item in evaluations if _spec(item).get("type") == "patch"]
        if len(patch_evaluations) != 1:
            raise GeneratePatchContractError(
                "GeneratePatch Task must declare exactly one patch Evaluation"
            )
        return patch_evaluations[0]

    def _reconciliation_evaluation(self, task_spec: JsonMapping) -> Resource:
        evaluations = self._resolve_declared(task_spec.get("evaluations", ()), "Evaluation")
        matches = [item for item in evaluations if _spec(item).get("type") == "reconciliation"]
        if len(matches) != 1:
            raise GeneratePatchContractError(
                "evidence-bound GeneratePatch Task must declare exactly one reconciliation Evaluation"
            )
        return matches[0]

    def _validate_resolved_contract(self, agent: JsonMapping, output_schema: JsonMapping) -> None:
        super()._validate_resolved_contract(agent, output_schema)
        self._authorized_tools(agent)

    def _authorized_tools(self, resolved_agent: JsonMapping) -> dict[str, dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        for value in resolved_agent.get("toolRefs", ()):
            if not isinstance(value, Mapping):
                raise GeneratePatchContractError("ResolvedAgent.toolRefs must contain references")
            ref = ResourceRef.from_mapping(dict(value))
            if ref.name not in {"filesystem", "git"}:
                raise GeneratePatchContractError(
                    f"GeneratePatch ResolvedAgent may not use Tool {ref.name!r}"
                )
            tool = self._require_resource(ref, "Tool")
            capabilities = _spec(tool).get("capabilities")
            if isinstance(capabilities, (str, bytes)) or not isinstance(capabilities, Sequence):
                raise GeneratePatchContractError(
                    f"Tool {ref.name!r} must declare capabilities"
                )
            records[ref.name] = {"ref": _ref_record(ref), "capabilities": tuple(capabilities)}
        required = {"filesystem": "filesystem.write", "git": "git.read"}
        for name, capability in required.items():
            if name not in records or capability not in records[name]["capabilities"]:
                raise GeneratePatchContractError(
                    f"GeneratePatch ResolvedAgent must allow {capability}"
                )
        return records

    def _git_timeout_ms(self, tool_ref: JsonMapping) -> int:
        if self._tool_timeout_override is not None:
            return self._tool_timeout_override
        resource = self._require_resource(ResourceRef.from_mapping(dict(tool_ref)), "Tool")
        timeout = _spec(resource).get("timeoutMs", 5_000)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
            raise GeneratePatchContractError("Git Tool.spec.timeoutMs must be a positive integer")
        return timeout

    def _invoke_git_diff(
        self,
        *,
        invocation_id: str,
        task_execution: JsonMapping,
        tool_ref: JsonMapping,
        paths: Sequence[str] = (),
        include_ignored: bool = False,
    ) -> tuple[ToolResult, RuntimeObject]:
        request = ToolRequest(
            tool_ref=tool_ref,
            input={
                "operation": "diff",
                "expectedRevision": task_execution["provenance"]["repositoryRevision"],
                "branch": self._working_branch,
                "paths": list(paths),
                "includeIgnored": include_ignored,
            },
            caller=ToolCaller(kind="TaskExecution", id=str(task_execution["id"])),
            capabilities=("git.read",),
            timeout_ms=self._git_timeout_ms(tool_ref),
            correlation=_correlation(task_execution),
        )
        return self._workspace_git_tool.invoke(
            invocation_id=invocation_id,
            task_execution_id=str(task_execution["id"]),
            request=request,
            authorize=self._authorize_git,
        )


def _allowed_paths(plan: JsonMapping) -> tuple[str, ...]:
    values = plan.get("authorizedPaths", plan.get("intendedFiles"))
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or not values:
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.intendedFiles must contain allowed paths"
        )
    paths = tuple(str(value) for value in values)
    if len(set(paths)) != len(paths) or any(not _safe_path(path) for path in paths):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.intendedFiles must contain unique normalized repository-relative paths"
        )
    return tuple(sorted(paths, key=lambda value: (value.casefold(), value)))


def _required_change_paths(plan: JsonMapping, allowed_paths: Sequence[str]) -> tuple[str, ...]:
    values = plan.get("requiredChangePaths")
    if values is None:
        return tuple(path for path in allowed_paths if path not in _no_change_paths(plan, allowed_paths))
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.requiredChangePaths must be an array")
    paths = tuple(str(value) for value in values)
    if len(set(paths)) != len(paths) or not set(paths).issubset(allowed_paths):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.requiredChangePaths must be unique authorized paths")
    return tuple(sorted(paths))


def _unsupported_paths(plan: JsonMapping, allowed_paths: Sequence[str]) -> tuple[str, ...]:
    values = plan.get("unsupportedPaths", ())
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.unsupportedPaths must be an array")
    paths = tuple(str(value) for value in values)
    if len(set(paths)) != len(paths) or not set(paths).issubset(allowed_paths):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.unsupportedPaths must be unique authorized paths"
        )
    return tuple(sorted(paths))


def _deletion_authorized_paths(
    plan: JsonMapping, allowed_paths: Sequence[str]
) -> tuple[str, ...]:
    values = plan.get("deletionAuthorizedFiles", ())
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.deletionAuthorizedFiles must be an array"
        )
    paths = tuple(str(value) for value in values)
    if len(set(paths)) != len(paths) or any(not _safe_path(path) for path in paths):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.deletionAuthorizedFiles must contain unique normalized paths"
        )
    if not set(paths).issubset(allowed_paths):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.deletionAuthorizedFiles must be a subset of intendedFiles"
        )
    return tuple(sorted(paths, key=lambda value: (value.casefold(), value)))


def _rewrite_authorized_paths(
    plan: JsonMapping, allowed_paths: Sequence[str]
) -> tuple[str, ...]:
    """Full-file replacement is a plan permission, never a size heuristic."""
    values = plan.get("rewriteAuthorizedPaths", ())
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.rewriteAuthorizedPaths must be an array"
        )
    paths = tuple(values)
    if len(set(paths)) != len(paths) or any(
        not isinstance(path, str) or path not in allowed_paths for path in paths
    ):
        raise GeneratePatchContractError(
            "IMPLEMENTATION_PLAN.rewriteAuthorizedPaths must be unique allowed paths"
        )
    return paths


def _required_insertions(
    plan: JsonMapping, allowed_paths: Sequence[str]
) -> tuple[dict[str, str], ...]:
    values = plan.get("requiredInsertions", ())
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.requiredInsertions must be an array")
    records: list[dict[str, str]] = []
    for value in values:
        if not isinstance(value, Mapping):
            raise GeneratePatchContractError(
                "IMPLEMENTATION_PLAN.requiredInsertions must contain path/value objects"
            )
        path, token = value.get("path"), value.get("value")
        if (
            not isinstance(path, str) or path not in allowed_paths
            or not isinstance(token, str) or not token
        ):
            raise GeneratePatchContractError(
                "IMPLEMENTATION_PLAN.requiredInsertions must bind values to intendedFiles"
            )
        records.append({"path": path, "value": token})
    if len({(item["path"], item["value"]) for item in records}) != len(records):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.requiredInsertions must be unique")
    return tuple(records)


def _no_change_paths(plan: JsonMapping, allowed_paths: Sequence[str]) -> tuple[str, ...]:
    values = plan.get("verifiedNoChangePaths", plan.get("noChangeFiles", ()))
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.noChangeFiles must be an array")
    paths = tuple(str(value) for value in values)
    if len(set(paths)) != len(paths) or any(not _safe_path(path) for path in paths) or not set(paths).issubset(allowed_paths):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.noChangeFiles must be unique intendedFiles")
    return tuple(sorted(paths, key=lambda value: (value.casefold(), value)))


def _validated_dispositions(output: object, allowed_paths: Sequence[str], changes: Sequence[JsonMapping]) -> tuple[dict[str, str], ...]:
    if not isinstance(output, Mapping):
        raise GeneratePatchContractError("Code Generator output must be an object")
    values = output.get("dispositions")
    if values is None:  # compatibility for prior immutable Task generations
        changed = {item["path"] for item in changes}
        return tuple({"path": path, "disposition": "CHANGE" if path in changed else "NO_CHANGE"} for path in allowed_paths)
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("Code Generator dispositions must be an array")
    records = []
    for item in values:
        if not isinstance(item, Mapping) or item.get("disposition") not in {"CHANGE", "NO_CHANGE"}:
            raise GeneratePatchContractError("each Code Generator disposition must be CHANGE or NO_CHANGE")
        records.append({"path": item.get("path"), "disposition": item["disposition"]})
    paths = [item["path"] for item in records]
    if any(not isinstance(path, str) for path in paths) or len(set(paths)) != len(paths) or set(paths) != set(allowed_paths):
        raise GeneratePatchContractError("Code Generator dispositions must cover every authorized path exactly once")
    changed = {item["path"] for item in changes}
    if {item["path"] for item in records if item["disposition"] == "CHANGE"} != changed:
        raise GeneratePatchContractError("CHANGE dispositions must correspond exactly to generated changes")
    return tuple(records)


def _postconditions_by_path(plan: JsonMapping) -> dict[str, tuple[Mapping[str, Any], ...]]:
    """Retain every postcondition with its own trusted selector."""
    insertion_values_by_criterion = {
        classification.get("criterionId"): tuple(
            item.get("value") for item in classification.get("requiredInsertions", ())
            if isinstance(item, Mapping) and isinstance(item.get("value"), str)
        )
        for classification in plan.get("acceptanceCriteriaClassifications", ())
        if isinstance(classification, Mapping)
        and isinstance(classification.get("criterionId"), str)
    }
    result: dict[str, list[Mapping[str, Any]]] = {}
    for item in plan.get("_trustedPathEvidence", ()):
        if (isinstance(item, Mapping) and isinstance(item.get("path"), str)
                and item.get("authorizationRole") != "EVALUATOR_ONLY"):
            bindings = item.get("criterionBindings")
            if isinstance(bindings, Sequence) and not isinstance(bindings, (str, bytes)):
                values = [
                    binding.get("postcondition") for binding in bindings
                    if isinstance(binding, Mapping)
                    and (
                        binding.get("predicateResult") == "MATCH"
                        or binding.get("postconditionResult") == "MATCH"
                    )
                    and isinstance(binding.get("postcondition"), Mapping)
                ]
            else:
                values = item.get("postconditions", ())
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                predicates = tuple(value for value in values if isinstance(value, Mapping))
                if not predicates:
                    continue
                criterion_ids = tuple(
                    binding.get("criterionId") for binding in bindings
                    if isinstance(binding, Mapping)
                    and (
                        binding.get("predicateResult") == "MATCH"
                        or binding.get("postconditionResult") == "MATCH"
                    )
                    and isinstance(binding.get("criterionId"), str)
                ) if isinstance(bindings, Sequence) and not isinstance(bindings, (str, bytes)) else ()
                inspection = item.get("inspection", {})
                region = inspection.get("region") if isinstance(inspection, Mapping) else None
                result.setdefault(item["path"], []).append({
                    "predicates": predicates,
                    "region": region,
                    "selectionId": item.get("selectionId"),
                    "criterionIds": criterion_ids,
                    "requiredInsertionValues": tuple(
                        value for criterion_id in criterion_ids
                        for value in insertion_values_by_criterion.get(criterion_id, ())
                    ),
                })
    return {path: tuple(values) for path, values in result.items()}


def _regions_by_path(plan: JsonMapping) -> dict[str, tuple[Mapping[str, Any], ...]]:
    """Return every editable trusted scope, never a null-scope fallback."""
    result: dict[str, list[Mapping[str, Any]]] = {}
    for item in plan.get("_trustedPathEvidence", ()):
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
            continue
        inspection = item.get("inspection")
        if not isinstance(inspection, Mapping) or "region" not in inspection:
            raise GeneratePatchContractError(
                "trusted planning evidence has no region selector field"
            )
        region = inspection.get("region")
        if isinstance(region, Mapping):
            kind, name = region.get("kind"), region.get("name")
            if isinstance(kind, str) and isinstance(name, str):
                selection_id = item.get("selectionId")
                if not isinstance(selection_id, str) or not selection_id:
                    raise GeneratePatchContractError("trusted planning evidence has no selection identity")
                if item.get("authorizationRole") == "EVALUATOR_ONLY" or scope_disposition(item) != "CHANGE":
                    continue
                result.setdefault(item["path"], []).append({
                    "kind": kind, "name": name, "selectionId": selection_id,
                    "planArtifactId": plan.get("_artifactId"),
                })
            else:
                raise GeneratePatchContractError(
                    "trusted planning evidence region selector is malformed"
                )
        elif region is None:
            # Null scopes are evaluator-owned by contract. Explicit
            # WHOLE_FILE selectors above retain ordinary-file authorization.
            continue
        else:
            raise GeneratePatchContractError(
                "trusted planning evidence region selector is malformed"
            )
    return {path: tuple(regions) for path, regions in result.items()}


def _single_regions_by_path(plan: JsonMapping) -> dict[str, Mapping[str, Any]]:
    """Compatibility view for deterministic postimage checks.

    Localized application receives all scopes and chooses only a uniquely
    matching server-derived span.  Existing one-scope reconciliation callers
    retain their narrow contract.
    """
    return {path: regions[0] for path, regions in _regions_by_path(plan).items()
            if len(regions) == 1}


def _unsupported_acceptance_criteria(
    plan: JsonMapping, required_change_paths: Sequence[str] = (),
) -> tuple[str, ...]:
    values = plan.get("unsupportedAcceptanceCriteria", ())
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or any(not isinstance(value, str) or not value for value in values):
        raise GeneratePatchContractError("IMPLEMENTATION_PLAN.unsupportedAcceptanceCriteria must contain non-empty strings")
    # A criterion unsupported in one scope of a path must not invalidate a
    # supported mutation owned by a different criterion in another scope.
    # The path's scoped reconciliation is authoritative for that criterion;
    # passing it to the path-wide patch evaluator would otherwise roll back a
    # valid candidate solely because its sibling is unsupported.
    required = set(required_change_paths)
    supported_sibling_ids = {
        binding.get("criterionId")
        for evidence in plan.get("_trustedPathEvidence", ())
        if isinstance(evidence, Mapping) and evidence.get("path") in required
        for binding in evidence.get("criterionBindings", ())
        if isinstance(binding, Mapping) and binding.get("predicateResult") == "MATCH"
        and isinstance(binding.get("criterionId"), str)
    }
    scoped_unsupported_ids = {
        binding.get("criterionId")
        for evidence in plan.get("_trustedPathEvidence", ())
        if isinstance(evidence, Mapping) and evidence.get("path") in required
        for binding in evidence.get("criterionBindings", ())
        if isinstance(binding, Mapping)
        and binding.get("criterionId") in values
        and binding.get("predicateResult") != "MATCH"
        and binding.get("postconditionResult") != "MATCH"
    }
    return tuple(dict.fromkeys(
        value for value in values
        if value not in scoped_unsupported_ids or value in supported_sibling_ids
    ))


def _validated_changes(
    output: object,
    allowed_paths: Sequence[str],
    editable_targets: Sequence[JsonMapping],
    *, repository_revision: str | None = None,
    regions_by_path: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    rewrite_authorized_paths: Sequence[str] = (),
    required_insertions: Sequence[Mapping[str, str]] = (),
) -> tuple[dict[str, str], ...]:
    if not isinstance(output, Mapping):
        raise GeneratePatchContractError("Code Generator output must be an object")
    values = output.get("changes")
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("Code Generator output must contain changes")
    # Current Resources only permit the localized form.  Keep the historic
    # write/delete decoder for persisted pre-AEP-066 invocation evidence and
    # direct regression fixtures; it is not reachable through the new schema.
    localized = any(
        isinstance(value, Mapping) and (
            value.get("operation") in {"insert", "replace", "rewrite"}
            or (value.get("operation") == "delete" and "anchor" in value)
        )
        for value in values
    )
    if localized:
        by_path: dict[str, list[Mapping[str, Any]]] = {}
        for value in values:
            if not isinstance(value, Mapping):
                raise GeneratePatchContractError("each Code Generator change must be an object")
            path = value.get("path")
            if not isinstance(path, str) or not _safe_path(path):
                raise GeneratePatchContractError("Code Generator change path is unsafe")
            if not any(path == rule or path.startswith(f"{rule}/") for rule in allowed_paths):
                raise DisallowedPatchPathError(
                    f"Code Generator path {path!r} is outside IMPLEMENTATION_PLAN.intendedFiles"
                )
            by_path.setdefault(path, []).append(value)
        changes: list[dict[str, str]] = []
        targets = {str(item.get("path")): item for item in editable_targets}
        for path, operations in by_path.items():
            target = targets.get(path)
            content = target.get("content") if isinstance(target, Mapping) else None
            if target is None or not isinstance(content, str):
                raise GeneratePatchContractError(f"localized operation target {path!r} is unavailable or non-UTF-8")
            raw_regions = (regions_by_path or {}).get(path, ())
            # Direct callers from the pre-multi-scope contract may still pass
            # one mapping; normalize it at this boundary.
            regions = (raw_regions,) if isinstance(raw_regions, Mapping) else tuple(raw_regions)
            # The current plan format binds postconditions, not per-operation
            # replace/delete identities.  Do not let an otherwise valid
            # insertion smuggle an unrelated mutation into the same region.
            whole_file_delete_request = (
                len(operations) == 1 and operations[0].get("operation") == "delete"
                and operations[0].get("anchor") == content
            )
            # Required insertions authorize and verify the aggregate postimage,
            # not a model-selected partition of operations.  Reconciliation
            # below proves every value in its trusted region after deterministic
            # application, allowing one safe subtree insertion to satisfy many
            # literal values (or several operations to satisfy one value).
            if any(item.get("operation") == "replace" for item in operations) or (
                any(item.get("operation") == "delete" for item in operations)
                and not whole_file_delete_request
            ):
                raise GeneratePatchContractError(
                    "localized replace/delete requires immutable plan-operation evidence"
                )
            if not regions:
                raise RejectedPatchCandidateError(
                    "TRUSTED_REGION_MISSING: localized operation requires a server-derived region selector"
                )
            resolved: list[tuple[Mapping[str, Any], Any]] = []
            for operation in operations:
                matches = []
                failures: list[LocalizedPatchError] = []
                for region in regions:
                    try:
                        matches.append(apply_localized_operations(
                            path=path, preimage=content,
                            preimage_sha256=str(target.get("preimageSha256", "")),
                            repository_revision=repository_revision or str(target.get("repositoryRevision", "")),
                            operations=[operation], region=region, allow_rewrite=False,
                            target_exists=bool(target.get("exists", True)),
                        ))
                    except LocalizedPatchError as error:
                        failures.append(error)
                if len(matches) != 1:
                    if len(matches) > 1:
                        raise RejectedPatchCandidateError(
                            "AMBIGUOUS_TRUSTED_REGION: operation resolves in multiple trusted regions"
                        )
                    error = failures[-1]
                    if error.code in {
                        "TRUSTED_REGION_MISSING", "TRUSTED_REGION_UNRESOLVED",
                    }:
                        raise GeneratePatchContractError(str(error)) from error
                    raise RejectedPatchCandidateError(str(error)) from error
                resolved.append((operation, matches[0]))
            # Every operation was checked against exactly one immutable span.
            # Reassemble them from the common preimage so anchors retain their
            # original-preimage semantics across separately authorized scopes.
            spans = [(patch.operations[0]["span"], patch.replacements[0], patch.operations[0])
                     for _operation, patch in resolved]
            if [span for span, _replacement, _record in spans] != sorted(span for span, _replacement, _record in spans):
                raise RejectedPatchCandidateError("OUT_OF_ORDER_EDITS: operation spans are not source ordered")
            cursor = 0
            output: list[str] = []
            unchanged: list[str] = []
            operation_records = []
            for (start, end), replacement, record in spans:
                if start < cursor:
                    raise RejectedPatchCandidateError("OVERLAPPING_EDITS: operation spans overlap")
                unchanged.append(content[cursor:start])
                output.extend((content[cursor:start], replacement))
                cursor = end
                operation_records.append(record)
            unchanged.append(content[cursor:])
            output.append(content[cursor:])
            postimage = "".join(output)
            # Per-operation checks are insufficient when adjacent insertions
            # jointly alter Markdown structure. Re-resolve every immutable
            # trusted selector against the assembled postimage.
            try:
                for region in regions:
                    start, end, _identity, _matches = _region_span(content, region)
                    post_start, post_end, _post_identity, _post_matches = _region_span(postimage, region)
                    selection_id = region.get("selectionId")
                    expected_start = start + sum(
                        len(replacement) - (span_end - span_start)
                        for (span_start, span_end), replacement, record in spans
                        # A zero-width insertion at a region boundary belongs
                        # to the selection that authorized it.  An adjacent
                        # selection's boundary therefore still shifts.
                        if span_end < start or (
                            span_end == start
                            and record.get("trustedRegion", {}).get("selectionId") != selection_id
                        )
                    )
                    expected_end = end + sum(
                        len(replacement) - (span_end - span_start)
                        for (span_start, span_end), replacement, record in spans
                        if span_end <= end
                    )
                    if (post_start, post_end) != (expected_start, expected_end):
                        raise PlanningEvidenceError("trusted region boundary changed")
            except PlanningEvidenceError as error:
                raise RejectedPatchCandidateError(
                    "OUT_OF_REGION: assembled postimage invalidates a trusted region"
                ) from error
            assembled_digest = sha256(postimage.encode()).hexdigest()
            operation_records = [
                {**record, "ordinal": ordinal, "postimageSha256": assembled_digest}
                for ordinal, record in enumerate(operation_records)
            ]
            applied_content = postimage
            preservation = {
                "preimageSha256": sha256(content.encode()).hexdigest(),
                "postimageSha256": assembled_digest,
                "unchangedRegionCount": len(unchanged),
                "unchangedBytes": len("".join(unchanged).encode("utf-8")),
                "unchangedSha256": sha256("".join(unchanged).encode("utf-8")).hexdigest(),
                "authorizedSpans": [record["span"] for record in operation_records],
            }
            if not resolved:
                error = LocalizedPatchError("MISSING_OPERATION", "localized operations are required")
                if error.code in {
                    "TRUSTED_REGION_MISSING",
                    "TRUSTED_REGION_UNRESOLVED",
                }:
                    raise GeneratePatchContractError(str(error)) from error
                raise RejectedPatchCandidateError(str(error)) from error
            whole_file_delete = whole_file_delete_request
            changes.append({"path": path, "content": applied_content,
                            "operation": "delete" if whole_file_delete else "write",
                            "localizedPreservation": json.dumps(preservation, sort_keys=True),
                            "localizedOperations": json.dumps(operation_records, sort_keys=True)})
        return tuple(changes)
    changes: list[dict[str, str]] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, Mapping):
            raise GeneratePatchContractError("each Code Generator change must be an object")
        path, content = value.get("path"), value.get("content")
        operation = value.get("operation", "write")
        if not isinstance(path, str) or not _safe_path(path):
            raise GeneratePatchContractError("Code Generator change path is unsafe")
        if operation not in {"write", "delete"}:
            raise GeneratePatchContractError(f"Code Generator operation for {path!r} is invalid")
        if operation == "write" and not isinstance(content, str):
            raise GeneratePatchContractError(f"Code Generator content for {path!r} must be text")
        if operation == "write" and "\x00" in content:
            raise GeneratePatchContractError(
                f"Code Generator content for {path!r} contains binary NUL bytes"
            )
        if operation == "delete" and content not in {None, ""}:
            raise GeneratePatchContractError(f"Code Generator delete for {path!r} must not include content")
        if path in seen:
            raise GeneratePatchContractError(f"Code Generator repeats path {path!r}")
        if not any(path == rule or path.startswith(f"{rule}/") for rule in allowed_paths):
            raise DisallowedPatchPathError(
                f"Code Generator path {path!r} is outside IMPLEMENTATION_PLAN.intendedFiles"
            )
        target = next((item for item in editable_targets if item.get("path") == path), None)
        if target is None or value.get("preimageSha256") != target.get("preimageSha256"):
            raise GeneratePatchContractError(
                f"Code Generator change for {path!r} is not bound to the supplied preimage"
            )
        seen.add(path)
        changes.append({"path": path, "content": content or "", "operation": operation})
    return tuple(changes)


def _verify_no_change_targets(
    no_change_paths: Sequence[str],
    required_insertions: Sequence[Mapping[str, str]],
    editable_targets: Sequence[JsonMapping],
    *,
    regions_by_path: Mapping[str, Mapping[str, Any]] | None = None,
    max_bytes: int = 64 * 1024,
) -> None:
    for path in no_change_paths:
        criteria = [item["value"] for item in required_insertions if item["path"] == path]
        target = next((item for item in editable_targets if item.get("path") == path), None)
        content = target.get("content") if isinstance(target, Mapping) else None
        if not criteria or not isinstance(content, str):
            raise GeneratePatchContractError(
                f"no-change target {path!r} is not deterministically satisfied by its exact editable content"
            )
        try:
            evidence = evaluate_path_predicates(
                path=path,
                content=content,
                repository_revision=str(target.get("repositoryRevision", "")),
                predicates=[{"kind": "LINE_PRESENT" if "\n" in value or "\r" in value else "TEXT_PRESENT", "value": value}
                            for value in criteria],
                source_id="editable-target-no-change",
                region=(regions_by_path or {}).get(path),
                max_bytes=max_bytes,
                distinct_text_matches=True,
            )
        except PlanningEvidenceError as error:
            raise GeneratePatchContractError(str(error)) from error
        if any(item.get("result") != "MATCH" for item in evidence["predicateResults"]):
            raise GeneratePatchContractError(
                f"no-change target {path!r} is not deterministically satisfied by its exact editable content"
            )


def _verify_plan_evidence_targets(
    plan: JsonMapping,
    repository_revision: str,
    editable_targets: Sequence[JsonMapping],
) -> None:
    evidence = {
        item.get("path"): item
        for item in plan.get("_trustedPathEvidence", ())
        if isinstance(item, Mapping) and isinstance(item.get("path"), str)
    }
    targets = {item.get("path"): item for item in editable_targets}
    allowed = set(_allowed_paths(plan))
    if set(evidence) != allowed or set(targets) != allowed:
        raise GeneratePatchContractError(
            "planning evidence and editable targets must exactly cover authorized paths"
        )
    for path in sorted(allowed):
        record, target = evidence[path], targets[path]
        if (
            record.get("repositoryRevision") != repository_revision
            or target.get("repositoryRevision") != repository_revision
            or record.get("preimageSha256") != target.get("preimageSha256")
        ):
            raise GeneratePatchContractError(
                f"planning evidence for {path!r} does not bind the exact editable target"
            )


def _changed_paths(values: object) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise GeneratePatchContractError("Git diff returned malformed changed-file evidence")
    paths = {
        path
        for value in values
        if isinstance(value, Mapping)
        for path in (value.get("previousPath"), value.get("path"))
        if isinstance(path, str)
    }
    if not paths:
        raise GeneratePatchContractError("Git diff returned no changed-file evidence")
    return sorted(paths, key=lambda path: (path.casefold(), path))


def _safe_path(value: str) -> bool:
    if not value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return (
        value == path.as_posix()
        and not path.is_absolute()
        and all(part not in {"", ".", ".."} for part in path.parts)
        and (not path.parts or path.parts[0].casefold() != ".git")
    )


def _tool_failure(result: ToolResult, operation: str) -> TaskExecutionResult:
    failure = result.failure_class or ToolFailureClass.ADAPTER
    return TaskExecutionResult.failure(
        _runtime_tool_failure(failure),
        f"{operation} failed: {result.failure_message or result.status.value}",
    )


def _runtime_tool_failure(value: ToolFailureClass) -> FailureClass:
    return {
        ToolFailureClass.VALIDATION: FailureClass.CONFIGURATION,
        ToolFailureClass.POLICY: FailureClass.POLICY,
        ToolFailureClass.TIMEOUT: FailureClass.RECOVERABLE,
        ToolFailureClass.IO: FailureClass.RECOVERABLE,
        ToolFailureClass.BOUNDARY: FailureClass.POLICY,
        ToolFailureClass.NOT_FOUND: FailureClass.PERMANENT,
        ToolFailureClass.STARTUP: FailureClass.RECOVERABLE,
        ToolFailureClass.NONZERO_EXIT: FailureClass.PERMANENT,
        ToolFailureClass.ADAPTER: FailureClass.PERMANENT,
    }[value]
