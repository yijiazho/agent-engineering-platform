"""AnalyzeIssue Task handler composed from existing AEP runtime boundaries."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from hashlib import sha256
from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import Any

from aep.agent_invocation import AgentInvocationContractError, invoke_agent
from aep.agent_resolver import AgentResolutionError, AgentToolDeniedError
from aep.model_admission import resolve_agent_with_budget
from aep.context_builder import ContextBuilder, ContextBuilderError
from aep.execution_budgets import (
    ExecutionBudgetExceeded,
)
from aep.generated_artifact_store import GeneratedArtifactStore
from aep.intent_contracts import IntentContractError
from aep.model_invocation import ModelAdapter, ModelConfiguration
from aep.resource_loader import Resource, ResourceCollection, ResourceRef
from aep.runtime_store import RuntimeObject, RuntimeObjectStore
from aep.runtime_validation import is_rfc3339_timestamp
from aep.schema_evaluation import SchemaEvaluationContractError, evaluate_schema
from aep.task_execution import FailureClass
from aep.workflow_scheduler import TaskExecutionResult


JsonMapping = Mapping[str, Any]
EventResolver = Callable[[str], JsonMapping | None]
Clock = Callable[[], str]


class AnalyzeIssueContractError(ValueError):
    """Raised when AnalyzeIssue is wired to conflicting immutable inputs."""


class AnalyzeIssueTaskHandler:
    """Execute one already-running AnalyzeIssue TaskExecution.

    The scheduler remains the owner of terminal lifecycle transitions. This
    handler attaches produced runtime evidence while the attempt is RUNNING and
    returns a classified result for the scheduler to apply.
    """

    task_name = "analyze-issue"
    task_label = "AnalyzeIssue"
    invocation_label = "Issue Analyzer"
    artifact_type = "ISSUE_ANALYSIS"
    artifact_actor = "analyze-issue-task-handler"
    runtime_id_namespace = "analyze-issue"
    execution_contract = None

    def __init__(
        self,
        *,
        resources: ResourceCollection,
        runtime_store: RuntimeObjectStore,
        context_builder: ContextBuilder,
        artifact_store: GeneratedArtifactStore,
        model_adapter: ModelAdapter,
        event_resolver: EventResolver,
        clock: Clock,
    ) -> None:
        if not isinstance(resources, ResourceCollection):
            raise TypeError("resources must be a ResourceCollection")
        if not isinstance(context_builder, ContextBuilder):
            raise TypeError("context_builder must be a ContextBuilder")
        if not isinstance(artifact_store, GeneratedArtifactStore):
            raise TypeError("artifact_store must implement GeneratedArtifactStore")
        if not isinstance(model_adapter, ModelAdapter):
            raise TypeError("model_adapter must implement ModelAdapter")
        if not callable(event_resolver) or not callable(clock):
            raise TypeError("event_resolver and clock must be callable")
        self._resources = resources
        self._runtime_store = runtime_store
        self._context_builder = context_builder
        self._artifact_store = artifact_store
        self._model_adapter = model_adapter
        self._event_resolver = event_resolver
        self._clock = clock

    def execute(
        self, task: Resource, task_execution: RuntimeObject
    ) -> TaskExecutionResult:
        """Coordinate context, reasoning, evaluation, and artifact publication."""

        if (isinstance(task, Resource) and self.execution_contract is None
                and task.data.get("spec", {}).get("proposalRepair", {}).get("contract") == "documentation-scope/v1"
                and not getattr(self, "_ownership_repair", False)):
            from aep.ownership_repair import OwnershipRepairTaskHandler
            return OwnershipRepairTaskHandler(self).execute(task, task_execution)

        if isinstance(task, Resource) and task.data.get("spec", {}).get("executionContract") and self.execution_contract is None:
            if task.data["spec"]["executionContract"] == "intent-grounded/v2":
                from aep.intent_interpretation_runtime import IntentInterpretationTaskHandler
                return IntentInterpretationTaskHandler(self).execute(task, task_execution)
            from aep.intent_planning import IntentPlanningTaskHandler
            return IntentPlanningTaskHandler(self).execute(task, task_execution)

        try:
            workflow, event = self._validate_inputs(task, task_execution)
            task_spec = _spec(task)
            evaluation = self._schema_evaluation(task_spec)
            task_output_schema = self._validate_task_evaluation_contract(
                task_spec, evaluation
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
                **self._context_arguments(task_execution, workflow),
                created_at=self._timestamp(),
            )
            self._attach(task_execution["id"], {"contextPackageId": context_package["id"]})

            task_ref = task.ref
            agent_ref = _required_ref(task_spec.get("agentRef"), "Agent", "Task.spec.agentRef")
            resolved_agent, budget = resolve_agent_with_budget(
                task_ref,
                agent_ref,
                self._resources,
                correlation=_correlation(task_execution),
                resolved_at=self._timestamp(),
                store=self._runtime_store,
                workflow_execution=workflow,
                input_tokens=context_package.get("tokenCount"),
                validate_resolved=lambda agent: self._validate_resolved_contract(agent, task_output_schema),
                invocation_output_schema=self._invocation_schema(task_output_schema, task_execution, context_package),
            )
            resolved_record = resolved_agent.as_dict()
            saved_agent = self._runtime_store.create(
                resolved_record,
                deterministic_key=f"resolved-agent:{task_execution['id']}",
            )
            if dict(saved_agent) != resolved_record:
                raise AnalyzeIssueContractError(
                    "TaskExecution already has a different ResolvedAgent"
                )
            self._attach(task_execution["id"], {"resolvedAgentId": saved_agent["id"]})

            prompt = self._require_resource(
                ResourceRef.from_mapping(dict(saved_agent["promptRef"])), "Prompt"
            )
            model = self._require_resource(
                ResourceRef.from_mapping(dict(saved_agent["modelRef"])), "Model"
            )
            model_configuration = _model_configuration(model, saved_agent)
            invocation_id = self._runtime_id("agentinvocation", str(task_execution["id"]))
            model_invocation_id = self._runtime_id(
                "modelinvocation", str(task_execution["id"])
            )
            started_at = self._timestamp()
            invocation = invoke_agent(
                store=self._runtime_store,
                invocation_id=invocation_id,
                model_invocation_id=model_invocation_id,
                resolved_agent=saved_agent,
                context_package=context_package,
                prompt=prompt.data,
                model_configuration=model_configuration,
                adapter=self._model_adapter,
                started_at=started_at,
                completed_at=self._timestamp(),
                clock=self._timestamp,
                output_validator=lambda output: self._invocation_output_errors(
                    task_execution, context_package, output
                ),
                budget=budget,
            )
            self._attach(
                task_execution["id"],
                {"agentInvocationIds": [invocation_id]},
            )
            if invocation["status"] != "SUCCEEDED":
                failure = invocation.get("failure", {})
                details = None
                if failure.get("class") == FailureClass.EVALUATION.value:
                    self._run_schema_evaluation(
                        task_execution=task_execution,
                        workflow=workflow,
                        evaluation=evaluation,
                        invocation_id=invocation_id,
                        content=invocation.get("output"),
                    )
                    if invocation.get("output") is not None:
                        from aep.rejected_proposal import summarize_rejected_proposal
                        details = {
                            "rejectedProposalSummary": summarize_rejected_proposal(
                                invocation.get("output")
                            )
                        }
                return TaskExecutionResult.failure(
                    _failure_class(failure.get("class")),
                    str(failure.get("message") or f"{self.invocation_label} invocation failed"),
                    retry_not_before=failure.get("retryNotBefore"),
                    details=details,
                )

            authoritative_output = self._authoritative_output(
                invocation["output"], task_execution, workflow, context_package
            )
            normalization_evidence: tuple[dict[str, Any], ...] = ()
            if self.task_name == "analyze-issue" and self.execution_contract is None:
                authoritative_output, normalization_evidence = (
                    _normalize_evaluator_owned_predicates(authoritative_output)
                )
            artifact_id = self._runtime_id("generatedartifact", str(task_execution["id"]))
            evaluation_result = self._run_schema_evaluation(
                task_execution=task_execution,
                workflow=workflow,
                evaluation=evaluation,
                invocation_id=invocation_id,
                content=authoritative_output,
                target=(
                    {"type": "GeneratedArtifact", "id": artifact_id}
                    if normalization_evidence else None
                ),
            )
            evaluation_id = str(evaluation_result["id"])
            if evaluation_result["outcome"] != "PASS":
                details = "; ".join(evaluation_result.get("logs", ()))
                return TaskExecutionResult.failure(
                    FailureClass.EVALUATION,
                    f"{self.task_label} output failed schema Evaluation: {details}",
                )

            artifact = self._publish_output(
                {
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
                            saved_agent, _ref_record(evaluation.ref)
                        ),
                    },
                    "taskExecutionId": task_execution["id"],
                    "artifactType": self.artifact_type,
                    "repositoryRevision": workflow["repositoryRevision"],
                    "mediaType": "application/json",
                    "evaluationResultIds": [evaluation_id],
                    "normalizationEvidence": list(normalization_evidence),
                },
                authoritative_output,
            )
            self._attach(
                task_execution["id"],
                {"generatedArtifactIds": [artifact["id"]]},
            )
            return TaskExecutionResult.success()
        except ExecutionBudgetExceeded as error:
            return TaskExecutionResult.failure(
                FailureClass.POLICY, str(error.decision["message"])
            )
        except AgentToolDeniedError as error:
            return TaskExecutionResult.failure(FailureClass.POLICY, str(error))
        except ContextBuilderError as error:
            return TaskExecutionResult.failure(
                FailureClass.CONFIGURATION, str(error),
                details=getattr(error, "metadata", None),
            )
        except IntentContractError as error:
            return TaskExecutionResult.failure(FailureClass.EVALUATION, str(error))
        except (
            AgentResolutionError,
            AgentInvocationContractError,
            SchemaEvaluationContractError,
            AnalyzeIssueContractError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            return TaskExecutionResult.failure(FailureClass.CONFIGURATION, str(error))

    def _publish_output(self, metadata: JsonMapping, output: Any) -> JsonMapping:
        return self._artifact_store.publish(metadata, output)

    def _authoritative_output(
        self, output: Any, task_execution: JsonMapping, workflow: JsonMapping,
        context_package: JsonMapping,
    ) -> Any:
        """Return deterministic post-model output; subclasses may narrow it."""
        return output

    def _invocation_schema(self, schema, task_execution, context_package):
        """Optional controller-owned reference projection, persisted before dispatch."""
        return schema

    def _invocation_output_errors(
        self, task_execution: JsonMapping, context_package: JsonMapping, output: Any
    ) -> list[str]:
        if self.task_name != "analyze-issue":
            return []
        try:
            _validate_acceptance_criterion_insertions(output)
            _validate_evaluator_owned_requirements(output)
            from aep.criterion_ownership import VERSION, validate_ownership
            if isinstance(output, Mapping) and output.get("ownershipVersion") == VERSION:
                events = [item["content"] for item in context_package.get("elements", ()) if item.get("type") == "event"]
                if len(events) != 1:
                    raise AnalyzeIssueContractError("scope ownership requires one immutable Event")
                validate_ownership(output, event=events[0], revision=context_package["repositoryRevision"])
        except (AnalyzeIssueContractError, ValueError) as error:
            return [str(error)]
        return []

    def _validate_inputs(
        self, task: Resource, task_execution: RuntimeObject
    ) -> tuple[RuntimeObject, JsonMapping | None]:
        if not isinstance(task, Resource) or task.kind != "Task":
            raise AnalyzeIssueContractError("task must be a loaded Task Resource")
        if task.name != self.task_name:
            raise AnalyzeIssueContractError(
                f"{self.task_label} handler requires Task {self.task_name}"
            )
        if dict(task_execution.get("taskRef", {})) != _ref_record(task.ref):
            raise AnalyzeIssueContractError("TaskExecution.taskRef does not match Task")
        if (
            task_execution.get("kind") != "TaskExecution"
            or task_execution.get("status") != "RUNNING"
        ):
            raise AnalyzeIssueContractError("TaskExecution must be RUNNING")
        workflow_id = task_execution.get("workflowExecutionId")
        workflow = self._runtime_store.get(str(workflow_id))
        if workflow is None or workflow.get("kind") != "WorkflowExecution":
            raise AnalyzeIssueContractError(
                f"WorkflowExecution {workflow_id!r} was not found"
            )
        event_id = workflow.get("eventId")
        event = self._event_resolver(str(event_id)) if isinstance(event_id, str) else None
        return workflow, event

    def _context_arguments(
        self, task_execution: JsonMapping, workflow: JsonMapping
    ) -> dict[str, object]:
        """Return handler-specific Context Builder inputs."""

        return {}

    def _resolve_declared(
        self, values: Sequence[JsonMapping], expected_kind: str
    ) -> tuple[Resource, ...]:
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise AnalyzeIssueContractError(
                f"Task.spec {expected_kind} references must be an array"
            )
        return tuple(
            self._require_resource(
                _required_ref(value, expected_kind, f"Task.spec.{expected_kind}[{index}]"),
                expected_kind,
            )
            for index, value in enumerate(values)
        )

    def _require_resource(self, ref: ResourceRef, expected_kind: str) -> Resource:
        if ref.kind != expected_kind or ref.version == "latest":
            raise AnalyzeIssueContractError(
                f"expected explicit {expected_kind} reference, found {_ref_record(ref)!r}"
            )
        resource = self._resources.get(ref)
        if resource is None:
            raise AnalyzeIssueContractError(f"missing Resource {_ref_record(ref)!r}")
        return resource

    def _validate_resolved_contract(self, agent: JsonMapping, output_schema: JsonMapping) -> None:
        schema = agent.get("outputSchema")
        if not isinstance(schema, Mapping) or dict(schema) != dict(output_schema):
            raise AnalyzeIssueContractError(
                f"{self.task_label} Agent outputSchema must match Task.spec.outputs"
            )

    def _schema_evaluation(self, task_spec: JsonMapping) -> Resource:
        evaluations = self._resolve_declared(
            task_spec.get("evaluations", ()), "Evaluation"
        )
        schema_evaluations = tuple(
            item for item in evaluations if _spec(item).get("type") == "schema"
            and _ref_record(item.ref) not in task_spec.get("verification", {}).get("evaluationRefs", ())
        )
        if len(schema_evaluations) != 1:
            raise AnalyzeIssueContractError(
                f"{self.task_label} Task must declare exactly one schema Evaluation"
            )
        return schema_evaluations[0]

    def _validate_task_evaluation_contract(
        self, task_spec: JsonMapping, evaluation: Resource
    ) -> JsonMapping:
        task_schema = task_spec.get("outputs")
        if not isinstance(task_schema, Mapping) or not task_schema:
            raise AnalyzeIssueContractError(
                f"{self.task_label} Task requires spec.outputs"
            )
        evaluation_schema = _evaluation_schema(evaluation)
        if dict(task_schema) != dict(evaluation_schema):
            raise AnalyzeIssueContractError(
                f"{self.task_label} Evaluation inputSchema must match Task.spec.outputs"
            )
        return task_schema

    def _run_schema_evaluation(
        self,
        *,
        task_execution: JsonMapping,
        workflow: JsonMapping,
        evaluation: Resource,
        invocation_id: str,
        content: Any,
        target: JsonMapping | None = None,
    ) -> RuntimeObject:
        evaluation_ref = _ref_record(evaluation.ref)
        evaluation_id = self._runtime_id(
            "evaluationresult", str(task_execution["id"])
        )
        result = evaluate_schema(
            store=self._runtime_store,
            result_id=evaluation_id,
            task_execution_id=str(task_execution["id"]),
            evaluation_ref=evaluation_ref,
            target=target or {"type": "AgentInvocation", "id": invocation_id},
            content=content,
            schema=_evaluation_schema(evaluation),
            correlation=_correlation(task_execution),
            timestamp=self._timestamp(),
            provenance={
                "actor": "schema-evaluator",
                "workflowExecutionId": workflow["id"],
                "taskExecutionId": task_execution["id"],
                "repositoryRevision": workflow["repositoryRevision"],
                "resourceRefs": [evaluation_ref],
            },
        )
        self._attach(
            task_execution["id"],
            {"evaluationResultIds": [evaluation_id]},
        )
        return result

    def _attach(self, task_execution_id: object, changes: JsonMapping) -> None:
        execution_id = str(task_execution_id)
        current = self._runtime_store.get(execution_id)
        if current is None or current.get("status") != "RUNNING":
            raise AnalyzeIssueContractError("TaskExecution is no longer RUNNING")
        merged: dict[str, Any] = {}
        for field, value in changes.items():
            prior = current.get(field)
            if field in {"contextPackageId", "resolvedAgentId"} and prior is not None:
                if prior != value:
                    raise AnalyzeIssueContractError(f"{field} is already bound")
                continue
            if isinstance(value, list):
                merged[field] = list(dict.fromkeys([*(prior or ()), *value]))
            else:
                merged[field] = deepcopy(value)
        if merged:
            self._runtime_store.update_status(
                execution_id,
                "RUNNING",
                expected_status="RUNNING",
                updated_at=self._timestamp(),
                changes=merged,
            )

    def _timestamp(self) -> str:
        value = self._clock()
        if not isinstance(value, str) or not is_rfc3339_timestamp(value):
            raise AnalyzeIssueContractError("clock must return an RFC3339 timestamp")
        return value

    def _runtime_id(self, prefix: str, task_execution_id: str) -> str:
        digest = sha256(
            f"{self.runtime_id_namespace}:{task_execution_id}:{prefix}".encode()
        ).hexdigest()[:24]
        return f"{prefix}-{digest}"


def _validate_acceptance_criterion_insertions(output: Any) -> None:
    if not isinstance(output, Mapping):
        return
    criteria = output.get("acceptanceCriteria", ())
    records = output.get("acceptanceCriterionInsertions", ())
    if (
        isinstance(criteria, (str, bytes))
        or not isinstance(criteria, Sequence)
        or isinstance(records, (str, bytes))
        or not isinstance(records, Sequence)
    ):
        raise AnalyzeIssueContractError(
            "acceptanceCriterionInsertions must map every acceptance criterion exactly once"
        )
    criterion_ids = [
        item.get("id") if isinstance(item, Mapping) else item for item in criteria
    ]
    mapped = [
        record.get("criterionId", record.get("criterion")) for record in records if isinstance(record, Mapping)
    ]
    if (
        len(criterion_ids) != len(criteria)
        or any(not isinstance(value, str) or not value for value in criterion_ids)
        or len(criterion_ids) != len(set(criterion_ids))
        or len(mapped) != len(records)
        or sorted(mapped) != sorted(criterion_ids)
        or len(mapped) != len(set(mapped))
    ):
        raise AnalyzeIssueContractError(
            "acceptanceCriterionInsertions must map every acceptance criterion exactly once"
        )


def _validate_evaluator_owned_requirements(output: Any) -> None:
    """Reject untyped null-scope criteria before planning evidence is built."""
    if not isinstance(output, Mapping):
        return
    from aep.criterion_ownership import VERSION, CriterionOwnershipError, validate_ownership
    if output.get("ownershipVersion") == VERSION:
        try:
            validate_ownership(output)
        except CriterionOwnershipError as error:
            raise AnalyzeIssueContractError(str(error)) from error
        document_ids = {item["criterionId"] for item in output["planningPredicates"]}
        # Preserve the legacy document-predicate checks (e.g. STATUS_EQUALS),
        # without forcing non-document outcomes into fake document regions.
        _validate_evaluator_owned_requirements({
            "acceptanceCriteria": [item for item in output["acceptanceCriteria"] if item["id"] in document_ids],
            "acceptanceCriterionInsertions": [item for item in output["acceptanceCriterionInsertions"] if item["criterionId"] in document_ids],
            "planningPredicates": output["planningPredicates"], "evaluatorRequirements": [],
        })
        return
    declarations = output.get("planningPredicates", ())
    if not isinstance(declarations, Sequence) or isinstance(declarations, (str, bytes)):
        return
    if any(isinstance(item, Mapping) and item.get("region") is None for item in declarations):
        raise AnalyzeIssueContractError(
            "evaluator-owned criteria must use evaluatorRequirements, not null-region document predicates"
        )
    criteria = output.get("acceptanceCriteria", ())
    criterion_by_id = {
        item.get("id"): item.get("text") for item in criteria
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
        and isinstance(item.get("text"), str)
    }
    if not criterion_by_id:
        criterion_by_id = {item: item for item in criteria if isinstance(item, str)}
    if (
        len(criterion_by_id) != len(criteria)
        or len(set(criterion_by_id.values())) != len(criterion_by_id)
    ):
        raise AnalyzeIssueContractError("acceptance criteria require unique stable IDs and text")
    for declaration in declarations:
        if not isinstance(declaration, Mapping):
            continue
        for predicate in (declaration.get("predicate"), declaration.get("postcondition")):
            if isinstance(predicate, Mapping) and predicate.get("kind") == "STATUS_EQUALS":
                value = predicate.get("value")
                region = declaration.get("region")
                if (
                    not isinstance(value, str)
                    or value not in {"Not Started", "In Progress", "Blocked", "Completed"}
                    or not isinstance(region, Mapping)
                    or region.get("kind") != "MARKDOWN_SECTION"
                    or not isinstance(region.get("name"), str)
                    or not region["name"]
                    or not isinstance(declaration.get("criterionId", declaration.get("selectionReason")), str)
                    or declaration.get("criterionId", declaration.get("selectionReason")) not in criterion_by_id
                    or "status" not in criterion_by_id[declaration.get("criterionId", declaration.get("selectionReason"))].casefold()
                ):
                    raise AnalyzeIssueContractError(
                        "STATUS_EQUALS requires a Markdown-section structured Status criterion"
                    )
    requirements = output.get("evaluatorRequirements", ())
    if not isinstance(requirements, Sequence) or isinstance(requirements, (str, bytes)):
        raise AnalyzeIssueContractError("evaluatorRequirements must be an array")
    criteria_seen: set[str] = set()
    evaluator_criteria = {
        item.get("criterionId", item.get("criterion")) for item in requirements if isinstance(item, Mapping)
    }
    insertions_by_criterion = {
        item.get("criterionId", item.get("criterion")): item.get("requiredInsertions")
        for item in output.get("acceptanceCriterionInsertions", ())
        if isinstance(item, Mapping)
    }
    if any(
        isinstance(insertions_by_criterion.get(criterion_id), Sequence)
        and not isinstance(insertions_by_criterion[criterion_id], (str, bytes))
        and insertions_by_criterion[criterion_id]
        for criterion_id in evaluator_criteria
    ):
        raise AnalyzeIssueContractError(
            "evaluator-owned acceptance criteria must not require insertions"
        )
    for declaration in declarations:
        if (
            isinstance(declaration, Mapping)
            and (
                not isinstance(declaration.get("criterionId", declaration.get("selectionReason")), str)
                or declaration.get("criterionId", declaration.get("selectionReason")) not in criterion_by_id
            )
        ):
            raise AnalyzeIssueContractError(
                "planning predicates must bind one non-evaluator acceptance criterion exactly"
            )
    for item in requirements:
        if not isinstance(item, Mapping):
            raise AnalyzeIssueContractError("evaluatorRequirements must contain objects")
        if (
            item.get("owner") != "PATCH_EVALUATION"
            or item.get("requirementId") != "DIFF_CHECK_PASSES"
            or not isinstance(item.get("path"), str)
            or not item["path"]
            or not isinstance(item.get("criterionId", item.get("criterion")), str)
            or item.get("criterionId", item.get("criterion")) not in criterion_by_id
            or not _safe_evaluator_requirement_path(item["path"])
            or re.search(r"(?<![A-Za-z0-9_-])git\s+diff\s+--check(?![A-Za-z0-9_-])", criterion_by_id[item.get("criterionId", item.get("criterion"))], re.IGNORECASE) is None
        ):
            raise AnalyzeIssueContractError(
                "unsupported evaluator-owned requirement; expected PATCH_EVALUATION/DIFF_CHECK_PASSES"
            )
        criterion_id = item.get("criterionId", item.get("criterion"))
        if criterion_id in criteria_seen:
            raise AnalyzeIssueContractError("evaluatorRequirements must contain one requirement per criterion")
        criteria_seen.add(criterion_id)
    predicate_criteria = {
        item.get("criterionId", item.get("selectionReason"))
        for item in declarations if isinstance(item, Mapping)
    }
    if (
        ("planningPredicates" in output or "evaluatorRequirements" in output)
        and predicate_criteria | evaluator_criteria != set(criterion_by_id)
    ):
        raise AnalyzeIssueContractError(
            "every acceptance criterion requires document or evaluator ownership"
        )


def _normalize_evaluator_owned_predicates(
    output: Any,
) -> tuple[Any, tuple[dict[str, Any], ...]]:
    """Remove non-authorizing duplicate predicates after ownership validation."""
    if not isinstance(output, Mapping):
        return output, ()
    _validate_evaluator_owned_requirements(output)
    requirements = output.get("evaluatorRequirements", ())
    declarations = output.get("planningPredicates", ())
    evaluator_criteria = {
        item.get("criterionId", item.get("criterion"))
        for item in requirements if isinstance(item, Mapping)
    }
    retained, normalized = [], []
    for declaration in declarations:
        if not isinstance(declaration, Mapping):
            retained.append(declaration)
            continue
        criterion_id = declaration.get("criterionId", declaration.get("selectionReason"))
        if criterion_id not in evaluator_criteria:
            retained.append(declaration)
            continue
        normalized.append({
            "criterionId": criterion_id,
            "path": declaration.get("path", declaration.get("pathPrefix")),
            "reason": "EVALUATOR_OWNED_PREDICATE_REMOVED",
        })
    if not normalized:
        return output, ()
    result = dict(output)
    result["planningPredicates"] = retained
    return result, tuple(normalized)


def _safe_evaluator_requirement_path(path: str) -> bool:
    if path != path.strip() or "\\" in path:
        return False
    candidate = PurePosixPath(path)
    return (
        bool(path)
        and not path.startswith("/")
        and not PureWindowsPath(path).drive
        and str(candidate) not in ("", ".")
        and path == str(candidate)
        and not candidate.is_absolute()
        and ".." not in candidate.parts
        and candidate.parts[0].casefold() != ".git"
    )


def _required_ref(value: Any, expected_kind: str, field: str) -> ResourceRef:
    if not isinstance(value, Mapping):
        raise AnalyzeIssueContractError(f"{field} must be an explicit Resource reference")
    try:
        ref = ResourceRef.from_mapping(dict(value))
    except KeyError as error:
        raise AnalyzeIssueContractError(
            f"{field} must include kind, name, and version"
        ) from error
    if ref.kind != expected_kind or not ref.name or not ref.version or ref.version == "latest":
        raise AnalyzeIssueContractError(f"{field} must reference versioned {expected_kind}")
    return ref


def _spec(resource: Resource) -> JsonMapping:
    value = resource.data.get("spec")
    if not isinstance(value, Mapping):
        raise AnalyzeIssueContractError(f"{resource.kind}.spec must be an object")
    return value


def _model_configuration(
    model: Resource, resolved_agent: JsonMapping | None = None
) -> ModelConfiguration:
    spec = _spec(model)
    return ModelConfiguration(
        model_ref=_ref_record(model.ref),
        provider=str(spec.get("provider", "")),
        model=str(spec.get("model", "")),
        parameters=dict(spec.get("parameters", {})),
        token_limit=(
            resolved_agent["modelConfiguration"].get("tokenLimit")
            if resolved_agent is not None else spec.get("tokenLimit")
        ),
        timeout_ms=spec.get("timeoutMs"),
        retry_policy=dict(spec.get("retryPolicy", {})),
        rate_limit_policy=dict(spec.get("rateLimitPolicy", {})),
        provider_routing=dict(spec.get("providerRouting", {})),
        capabilities=dict(spec.get("capabilities", {})),
        pricing=dict(spec.get("pricing", {})),
    )


def _evaluation_schema(evaluation: Resource) -> JsonMapping:
    schema = _spec(evaluation).get("inputSchema")
    if not isinstance(schema, Mapping) or not schema:
        raise AnalyzeIssueContractError("schema Evaluation requires spec.inputSchema")
    return schema


def _failure_class(value: object) -> FailureClass:
    try:
        return FailureClass(str(value))
    except ValueError:
        return FailureClass.PERMANENT


def _correlation(task_execution: JsonMapping) -> dict[str, str]:
    return {
        "traceId": str(task_execution["traceId"]),
        "workflowExecutionId": str(task_execution["workflowExecutionId"]),
        "taskExecutionId": str(task_execution["id"]),
    }


def _ref_record(ref: ResourceRef) -> dict[str, str]:
    return {"kind": ref.kind, "name": ref.name, "version": ref.version}


def _artifact_resource_refs(
    resolved_agent: JsonMapping, evaluation_ref: JsonMapping
) -> list[dict[str, str]]:
    values: dict[tuple[str, str, str], dict[str, str]] = {}
    provenance = resolved_agent.get("provenance", {})
    refs = provenance.get("resourceRefs", ()) if isinstance(provenance, Mapping) else ()
    for candidate in (*refs, evaluation_ref):
        if not isinstance(candidate, Mapping):
            continue
        key = tuple(str(candidate.get(field, "")) for field in ("kind", "name", "version"))
        if all(key):
            values[key] = {"kind": key[0], "name": key[1], "version": key[2]}
    return [values[key] for key in sorted(values)]
