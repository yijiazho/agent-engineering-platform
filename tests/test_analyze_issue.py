from datetime import datetime, timedelta
import json
from copy import deepcopy
from pathlib import Path

import pytest

from aep.analyze_issue import (
    AnalyzeIssueContractError, AnalyzeIssueTaskHandler,
    _normalize_evaluator_owned_predicates,
    _validate_acceptance_criterion_insertions,
    _validate_evaluator_owned_requirements,
)
from aep.context_builder import ContextBuilder
from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
from aep.model_invocation import (
    FakeModelAdapter,
    ModelErrorClass,
    ModelInvocationError,
    ModelResponse,
    ModelUsage,
)
from aep.repository_knowledge import (
    InMemoryRepositoryKnowledgeProvider,
    RepositoryKnowledgeSnapshot,
)
from aep.resource_loader import Resource, ResourceCollection, ResourceRef
from aep.runtime_store import InMemoryRuntimeObjectStore
from aep.task_execution import FailureClass
from aep.task_dag import TaskDagPlan, TaskPlanNode
from aep.workflow_scheduler import WorkflowScheduler


TIMESTAMP = "2026-08-06T12:00:00Z"
REVISION = "abc1234"
WORKFLOW_ID = "workflowexecution-bbbbbbbbbbbb"
TASK_EXECUTION_ID = "taskexecution-aaaaaaaaaaaa"
EVENT_ID = "event-analyze0001"


ISSUE_ANALYSIS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "requestedChange",
        "acceptanceCriteria",
        "acceptanceCriterionInsertions",
        "risks",
        "likelyRepositoryAreas",
    ],
    "properties": {
        "requestedChange": {"type": "string", "minLength": 1},
        "acceptanceCriteria": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "acceptanceCriterionInsertions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["criterion", "requiredInsertions"],
            },
        },
        "risks": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "likelyRepositoryAreas": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
}


VALID_ANALYSIS = {
    "requestedChange": "Implement deterministic issue analysis.",
    "acceptanceCriteria": ["Persist a typed issue analysis artifact."],
    "acceptanceCriterionInsertions": [{
        "criterion": "Persist a typed issue analysis artifact.",
        "requiredInsertions": [],
    }],
    "risks": ["Provider output may violate the schema."],
    "likelyRepositoryAreas": ["src/aep", "tests"],
}

NORMALIZED_ISSUE_ANALYSIS_SCHEMA = {
    **ISSUE_ANALYSIS_SCHEMA,
    "required": [
        *ISSUE_ANALYSIS_SCHEMA["required"],
        "planningPredicates",
        "evaluatorRequirements",
    ],
    "properties": {
        **ISSUE_ANALYSIS_SCHEMA["properties"],
        "planningPredicates": {"type": "array", "minItems": 0},
        "evaluatorRequirements": {"type": "array"},
    },
}


def test_evaluator_owned_requirement_rejects_null_scope_status_predicate() -> None:
    output = {
        "acceptanceCriteria": ["git diff --check passes"],
        "planningPredicates": [{
            "path": "README.md", "region": None,
            "predicate": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
            "postcondition": {"kind": "STATUS_EQUALS", "value": "GIT_DIFF_CHECK_PASSES"},
        }],
        "evaluatorRequirements": [],
    }

    with pytest.raises(AnalyzeIssueContractError, match="evaluatorRequirements"):
        _validate_evaluator_owned_requirements(output)


def test_evaluator_owned_requirement_requires_approved_pairing() -> None:
    output = {
        "acceptanceCriteria": ["git diff --check passes"],
        "planningPredicates": [],
        "evaluatorRequirements": [{
            "criterion": "git diff --check passes", "path": "README.md",
            "owner": "PATCH_EVALUATION", "requirementId": "STATUS_EQUALS",
            "selectionReason": "formatting requirement",
        }],
    }

    with pytest.raises(AnalyzeIssueContractError, match="unsupported evaluator-owned"):
        _validate_evaluator_owned_requirements(output)


def test_evaluator_owned_requirement_requires_explicit_git_diff_check_criterion() -> None:
    output = {
        "acceptanceCriteria": ["Check that the diff passes security review"],
        "planningPredicates": [],
        "evaluatorRequirements": [{
            "criterion": "Check that the diff passes security review", "path": "README.md",
            "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
            "selectionReason": "security requirement",
        }],
    }

    with pytest.raises(AnalyzeIssueContractError, match="unsupported evaluator-owned"):
        _validate_evaluator_owned_requirements(output)


def test_evaluator_owned_requirement_accepts_explicit_git_diff_check_criterion() -> None:
    output = {
        "acceptanceCriteria": ["git diff --check passes"], "planningPredicates": [],
        "evaluatorRequirements": [{
            "criterion": "git diff --check passes", "path": "README.md",
            "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
            "selectionReason": "formatting requirement",
        }],
    }

    _validate_evaluator_owned_requirements(output)


def test_evaluator_owned_requirement_accepts_markdown_delimited_diff_check() -> None:
    output = {
        "acceptanceCriteria": ["Ensure `git diff --check` passes."], "planningPredicates": [],
        "evaluatorRequirements": [{
            "criterion": "Ensure `git diff --check` passes.", "path": "README.md",
            "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
            "selectionReason": "formatting requirement",
        }],
    }

    _validate_evaluator_owned_requirements(output)


def test_criterion_ids_allow_explanatory_selection_reasons() -> None:
    output = {
        "acceptanceCriteria": [
            {"id": "criterion-layout", "text": "Show the deploy subdirectories."},
            {"id": "criterion-diff", "text": "Ensure `git diff --check` passes."},
        ],
        "acceptanceCriterionInsertions": [
            {"criterionId": "criterion-layout", "requiredInsertions": []},
            {"criterionId": "criterion-diff", "requiredInsertions": []},
        ],
        "planningPredicates": [{
            "criterionId": "criterion-layout", "path": "README.md",
            "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
            "predicate": {"kind": "TEXT_ABSENT", "value": "deploy/local/"},
            "postcondition": {"kind": "TEXT_PRESENT", "value": "deploy/local/"},
            "selectionReason": "Add local under the layout block.",
        }],
        "evaluatorRequirements": [{
            "criterionId": "criterion-diff", "path": "README.md",
            "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
            "selectionReason": "Patch whitespace evaluation.",
        }],
    }

    _validate_acceptance_criterion_insertions(output)
    _validate_evaluator_owned_requirements(output)


def test_evaluator_owned_predicate_is_normalized_without_mutation_authority() -> None:
    output = {
        "acceptanceCriteria": [
            {"id": "layout", "text": "Update the layout."},
            {"id": "diff", "text": "Ensure `git diff --check` passes."},
        ],
        "acceptanceCriterionInsertions": [
            {"criterionId": "layout", "requiredInsertions": []},
            {"criterionId": "diff", "requiredInsertions": []},
        ],
        "planningPredicates": [
            {"criterionId": "layout", "path": "README.md",
             "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
             "predicate": {"kind": "TEXT_ABSENT", "value": "deploy/"},
             "postcondition": {"kind": "TEXT_PRESENT", "value": "deploy/"},
             "selectionReason": "Add deployment layout."},
            {"criterionId": "diff", "path": "README.md",
             "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
             "predicate": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
             "postcondition": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
             "selectionReason": "Redundant diff predicate."},
        ],
        "evaluatorRequirements": [{
            "criterionId": "diff", "path": "README.md", "owner": "PATCH_EVALUATION",
            "requirementId": "DIFF_CHECK_PASSES", "selectionReason": "Evaluate diff.",
        }],
    }

    result, evidence = _normalize_evaluator_owned_predicates(output)

    assert [item["criterionId"] for item in result["planningPredicates"]] == ["layout"]
    assert evidence == ({
        "criterionId": "diff", "path": "README.md",
        "reason": "EVALUATOR_OWNED_PREDICATE_REMOVED",
    },)


def test_evaluator_only_analysis_normalizes_to_an_empty_predicate_partition() -> None:
    output = {
        "acceptanceCriteria": [{
            "id": "diff", "text": "Ensure `git diff --check` passes.",
        }],
        "acceptanceCriterionInsertions": [{
            "criterionId": "diff", "requiredInsertions": [],
        }],
        "planningPredicates": [{
            "criterionId": "diff", "path": "README.md",
            "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
            "predicate": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
            "postcondition": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
            "selectionReason": "Redundant diff predicate.",
        }],
        "evaluatorRequirements": [{
            "criterionId": "diff", "path": "README.md", "owner": "PATCH_EVALUATION",
            "requirementId": "DIFF_CHECK_PASSES", "selectionReason": "Evaluate diff.",
        }],
    }

    result, evidence = _normalize_evaluator_owned_predicates(output)

    assert result["planningPredicates"] == []
    assert evidence[0]["criterionId"] == "diff"


def test_unowned_criterion_fails_closed() -> None:
    output = {
        "acceptanceCriteria": [
            {"id": "layout", "text": "Update the layout."},
            {"id": "preserve", "text": "Preserve surrounding guidance."},
        ],
        "acceptanceCriterionInsertions": [
            {"criterionId": "layout", "requiredInsertions": []},
            {"criterionId": "preserve", "requiredInsertions": []},
        ],
        "planningPredicates": [{
            "criterionId": "layout", "path": "README.md",
            "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
            "predicate": {"kind": "TEXT_ABSENT", "value": "deploy/"},
            "postcondition": {"kind": "TEXT_PRESENT", "value": "deploy/"},
            "selectionReason": "Add deployment layout.",
        }],
        "evaluatorRequirements": [],
    }

    with pytest.raises(AnalyzeIssueContractError, match="requires document or evaluator ownership"):
        _validate_evaluator_owned_requirements(output)


def test_criterion_ids_reject_duplicate_criterion_text() -> None:
    output = {
        "acceptanceCriteria": [
            {"id": "first", "text": "Add the layout entry."},
            {"id": "second", "text": "Add the layout entry."},
        ],
        "planningPredicates": [],
        "evaluatorRequirements": [],
    }

    with pytest.raises(AnalyzeIssueContractError, match="unique stable IDs and text"):
        _validate_evaluator_owned_requirements(output)


def test_status_equals_requires_a_bound_status_acceptance_criterion() -> None:
    output = {
        "acceptanceCriteria": ["Tests pass"],
        "planningPredicates": [{
            "selectionReason": "Tests pass", "region": {"kind": "MARKDOWN_SECTION", "name": "Status"},
            "predicate": {"kind": "STATUS_EQUALS", "value": "Not Started"},
            "postcondition": {"kind": "STATUS_EQUALS", "value": "Completed"},
        }], "evaluatorRequirements": [],
    }

    with pytest.raises(AnalyzeIssueContractError, match="structured Status"):
        _validate_evaluator_owned_requirements(output)


@pytest.mark.parametrize("path", [" docs/task.md", "docs\\task.md", "docs/task.md/", "docs//task.md"])
def test_evaluator_owned_requirement_requires_canonical_repository_path(path: str) -> None:
    output = {
        "acceptanceCriteria": ["git diff --check passes"], "planningPredicates": [],
        "evaluatorRequirements": [{
            "criterion": "git diff --check passes", "path": path,
            "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
            "selectionReason": "formatting requirement",
        }],
    }

    with pytest.raises(AnalyzeIssueContractError, match="unsupported evaluator-owned"):
        _validate_evaluator_owned_requirements(output)


def test_status_equals_requires_bounded_structured_status_transition() -> None:
    output = {
        "acceptanceCriteria": ["Tests pass"],
        "planningPredicates": [{
            "region": {"kind": "WHOLE_FILE", "name": "WHOLE_FILE"},
            "predicate": {"kind": "STATUS_EQUALS", "value": "TESTS_PASS"},
            "postcondition": {"kind": "STATUS_EQUALS", "value": "TESTS_PASS"},
        }],
        "evaluatorRequirements": [],
    }

    with pytest.raises(AnalyzeIssueContractError, match="structured Status"):
        _validate_evaluator_owned_requirements(output)


def test_success_composes_boundaries_and_attaches_complete_task_evidence() -> None:
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
            provider_metadata={"requestId": "fake-analyze-1"},
        )
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    assert len(adapter.requests) == 1
    request = adapter.requests[0]
    assert request.configuration.token_limit == 4_096
    assert request.input["contextPackage"]["elements"][1]["content"]["issue"]["title"] == (
        "Add AnalyzeIssue handling"
    )

    execution = store.get(TASK_EXECUTION_ID)
    assert execution["status"] == "RUNNING"
    assert execution["contextPackageId"].startswith("contextpackage-")
    assert store.get(execution["contextPackageId"])["tokenBudget"] == 32_000
    assert execution["resolvedAgentId"].startswith("resolvedagent-")
    assert len(execution["agentInvocationIds"]) == 1
    assert len(execution["evaluationResultIds"]) == 1
    assert len(execution["generatedArtifactIds"]) == 1

    evaluation = store.get(execution["evaluationResultIds"][0])
    assert evaluation["outcome"] == "PASS"
    assert evaluation["target"] == {
        "type": "AgentInvocation",
        "id": execution["agentInvocationIds"][0],
    }
    artifact = store.get(execution["generatedArtifactIds"][0])
    assert artifact["artifactType"] == "ISSUE_ANALYSIS"
    assert artifact["evaluationResultIds"] == [evaluation["id"]]
    assert artifact["repositoryRevision"] == REVISION
    assert json.loads(handler._artifact_store.get_content(artifact["id"])) == VALID_ANALYSIS


def test_normalized_output_is_evaluated_as_the_published_artifact() -> None:
    output = deepcopy(VALID_ANALYSIS)
    output["acceptanceCriteria"].append("Ensure `git diff --check` passes.")
    output["acceptanceCriterionInsertions"].append({
        "criterion": "Ensure `git diff --check` passes.", "requiredInsertions": [],
    })
    output["planningPredicates"] = [
        {
            "selectionReason": "Persist a typed issue analysis artifact.",
            "path": "README.md",
            "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
            "predicate": {"kind": "TEXT_ABSENT", "value": "artifact"},
            "postcondition": {"kind": "TEXT_PRESENT", "value": "artifact"},
        },
        {
            "selectionReason": "Ensure `git diff --check` passes.",
            "path": "README.md",
            "region": {"kind": "MARKDOWN_SECTION", "name": "Repository Layout"},
            "predicate": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
            "postcondition": {"kind": "UNSUPPORTED_SEMANTIC", "value": "format"},
        },
    ]
    output["evaluatorRequirements"] = [{
        "criterion": "Ensure `git diff --check` passes.", "path": "README.md",
        "owner": "PATCH_EVALUATION", "requirementId": "DIFF_CHECK_PASSES",
        "selectionReason": "Evaluate formatting.",
    }]
    store, handler, task, _adapter = setup_handler(
        ModelResponse(output=output, usage=ModelUsage(31, 19), latency_ms=12),
        resource_set=resource_collection(NORMALIZED_ISSUE_ANALYSIS_SCHEMA),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    execution = store.get(TASK_EXECUTION_ID)
    artifact = store.get(execution["generatedArtifactIds"][0])
    evaluation = store.get(execution["evaluationResultIds"][0])
    assert evaluation["target"] == {"type": "GeneratedArtifact", "id": artifact["id"]}
    assert artifact["normalizationEvidence"][0]["criterionId"] == (
        "Ensure `git diff --check` passes."
    )
    assert [
        item["selectionReason"]
        for item in json.loads(handler._artifact_store.get_content(artifact["id"]))[
            "planningPredicates"
        ]
    ] == ["Persist a typed issue analysis artifact."]


def test_scheduler_owns_terminal_transition_and_propagates_revision_evidence() -> None:
    resources, task = resource_collection()
    store = InMemoryRuntimeObjectStore()
    workflow = workflow_execution()
    workflow["taskExecutionIds"] = []
    store.create(workflow, deterministic_key="workflow")
    artifact_store = InMemoryGeneratedArtifactStore(runtime_store=store)
    handler = AnalyzeIssueTaskHandler(
        resources=resources,
        runtime_store=store,
        context_builder=ContextBuilder(
            repository_knowledge=repository_provider(),
            artifact_store=artifact_store,
            runtime_store=store,
        ),
        artifact_store=artifact_store,
        model_adapter=FakeModelAdapter(
            [ModelResponse(output=VALID_ANALYSIS, usage=ModelUsage(1, 1), latency_ms=1)]
        ),
        event_resolver=lambda event_id: normalized_event() if event_id == EVENT_ID else None,
        clock=lambda: TIMESTAMP,
    )
    workflow_ref = ResourceRef("Workflow", "issue-to-pr", "1.0.0")
    plan = TaskDagPlan(
        workflow_ref=workflow_ref,
        nodes=(TaskPlanNode(task.ref, task, (), ()),),
        ready_groups=((task.ref,),),
    )

    result = WorkflowScheduler(store, handler, clock=lambda: TIMESTAMP).reconcile(
        plan, store.get(WORKFLOW_ID)
    )

    execution = result.task_executions[0]
    assert execution["status"] == "SUCCEEDED"
    assert execution["provenance"]["repositoryRevision"] == REVISION
    assert execution["provenance"]["knowledgeGraphVersion"] == "snapshot-analyze-v1"
    assert len(execution["generatedArtifactIds"]) == 1


def test_invalid_model_output_is_an_evaluation_failure_without_artifact() -> None:
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output={"requestedChange": "Missing required fields"},
            usage=ModelUsage(input_tokens=10, output_tokens=4),
            latency_ms=2,
        )
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.EVALUATION
    assert "acceptanceCriteria" in result.message
    assert len(adapter.requests) == 1
    execution = store.get(TASK_EXECUTION_ID)
    assert len(execution["agentInvocationIds"]) == 1
    assert "generatedArtifactIds" not in execution
    assert len(execution["evaluationResultIds"]) == 1
    invocation = store.get(execution["agentInvocationIds"][0])
    assert invocation["status"] == "FAILED"
    assert invocation["failure"]["class"] == "EVALUATION"
    evaluation = store.get(execution["evaluationResultIds"][0])
    assert evaluation["outcome"] == "FAIL"
    assert evaluation["target"] == {
        "type": "AgentInvocation",
        "id": invocation["id"],
    }
    assert any(
        error["path"] == "$.acceptanceCriteria"
        for error in evaluation["evidence"]["errors"]
    )


def test_insertion_map_mismatch_fails_the_invocation_before_publication() -> None:
    output = deepcopy(VALID_ANALYSIS)
    output["acceptanceCriterionInsertions"] = [
        {"criterion": "unknown", "requiredInsertions": []}
    ]
    store, handler, task, _adapter = setup_handler(
        ModelResponse(output=output, usage=ModelUsage(10, 4), latency_ms=2)
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.EVALUATION
    execution = store.get(TASK_EXECUTION_ID)
    invocation = store.get(execution["agentInvocationIds"][0])
    assert invocation["status"] == "FAILED"
    assert invocation["outputSchemaValidation"] == "FAILED"
    assert "generatedArtifactIds" not in execution


def test_missing_context_fails_configuration_before_model_invocation() -> None:
    store, handler, task, adapter = setup_handler(
        ModelResponse(output=VALID_ANALYSIS, usage=ModelUsage(1, 1), latency_ms=1),
        include_event=False,
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.CONFIGURATION
    assert "event is required" in result.message
    assert adapter.requests == []
    execution = store.get(TASK_EXECUTION_ID)
    assert "contextPackageId" not in execution


def test_recoverable_provider_failure_is_returned_for_scheduler_retry() -> None:
    store, handler, task, adapter = setup_handler(
        ModelInvocationError(
            "provider temporarily unavailable",
            classification=ModelErrorClass.RECOVERABLE,
            code="unavailable",
        )
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.RECOVERABLE
    assert result.message == "provider temporarily unavailable"
    assert len(adapter.requests) == 1
    execution = store.get(TASK_EXECUTION_ID)
    assert execution["contextPackageId"].startswith("contextpackage-")
    assert execution["resolvedAgentId"].startswith("resolvedagent-")
    invocation = store.get(execution["agentInvocationIds"][0])
    assert invocation["status"] == "FAILED"
    assert invocation["failure"]["retryable"] is True
    assert "generatedArtifactIds" not in execution


def test_unconditional_agent_tool_denial_is_classified_as_policy() -> None:
    store, handler, task, adapter = setup_handler(
        ModelResponse(output=VALID_ANALYSIS, usage=ModelUsage(1, 1), latency_ms=1),
        resource_set=denied_resource_collection(),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.POLICY
    assert "denies Tool/github-read-issue:1.0.0" in result.message
    assert adapter.requests == []
    execution = store.get(TASK_EXECUTION_ID)
    assert execution["contextPackageId"].startswith("contextpackage-")
    assert "resolvedAgentId" not in execution


def setup_handler(
    outcome: ModelResponse | ModelInvocationError,
    *,
    include_event: bool = True,
    resource_set: tuple[ResourceCollection, Resource] | None = None,
    clock=None,
    adapter=None,
) -> tuple[
    InMemoryRuntimeObjectStore,
    AnalyzeIssueTaskHandler,
    Resource,
    FakeModelAdapter,
]:
    resources, task = resource_set or resource_collection()
    store = InMemoryRuntimeObjectStore()
    store.create(workflow_execution(), deterministic_key="workflow")
    store.create(task_execution(), deterministic_key="task")
    artifact_store = InMemoryGeneratedArtifactStore(runtime_store=store)
    context_builder = ContextBuilder(
        repository_knowledge=repository_provider(),
        artifact_store=artifact_store,
        runtime_store=store,
    )
    clock = clock or (lambda: TIMESTAMP)
    adapter = adapter or FakeModelAdapter([outcome])
    event = normalized_event() if include_event else None
    handler = AnalyzeIssueTaskHandler(
        resources=resources,
        runtime_store=store,
        context_builder=context_builder,
        artifact_store=artifact_store,
        model_adapter=adapter,
        event_resolver=lambda event_id: event if event_id == EVENT_ID else None,
        clock=clock,
    )
    return store, handler, task, adapter


def resource_collection(
    output_schema: dict | None = None,
    *,
    workflow_budget: dict | None = None,
    task_budget: dict | None = None,
    agent_budget: dict | None = None,
    model_pricing: dict | None = None,
    model_retry_policy: dict | None = None,
    model_token_limit: int | None = 4_096,
) -> tuple[ResourceCollection, Resource]:
    schema = output_schema or ISSUE_ANALYSIS_SCHEMA
    workspace = resource("Workspace", "local", {"repository": "octo/repo"})
    workflow_spec = {
        "triggers": [{"eventRef": ref("Event", "github-issue-created")}],
        "tasks": [{"taskRef": ref("Task", "analyze-issue")}],
    }
    if workflow_budget is not None:
        workflow_spec["budget"] = workflow_budget
    workflow = resource("Workflow", "issue-to-pr", workflow_spec)
    task_spec = {
        "objective": "Analyze the normalized GitHub issue.",
        "agentRef": ref("Agent", "issue-analyzer"),
        "outputs": schema,
        "requiredContext": ["issue"],
        "inputContextTokenBudget": 32_000,
        "evaluations": [ref("Evaluation", "issue-analysis-schema")],
    }
    if task_budget is not None:
        task_spec["budget"] = task_budget
    task = resource("Task", "analyze-issue", task_spec)
    agent_spec = {
        "role": "Issue Analyzer",
        "promptRef": ref("Prompt", "issue-analysis"),
        "modelRef": ref("Model", "fake-reasoning"),
        "outputSchema": schema,
    }
    if agent_budget is not None:
        agent_spec["budget"] = agent_budget
    agent = resource("Agent", "issue-analyzer", agent_spec)
    prompt = resource(
        "Prompt",
        "issue-analysis",
        {
            "system": "Analyze only the supplied ContextPackage.",
            "formatting": "Return JSON matching the output schema.",
        },
    )
    model_spec = {
        "provider": "local",
        "model": "fake-analyzer-v1",
        "parameters": {"temperature": 0},
        "timeoutMs": 5_000,
    }
    if model_token_limit is not None:
        model_spec["tokenLimit"] = model_token_limit
    if model_pricing is not None:
        model_spec["pricing"] = model_pricing
    if model_retry_policy is not None:
        model_spec["retryPolicy"] = model_retry_policy
    model = resource("Model", "fake-reasoning", model_spec)
    evaluation = resource(
        "Evaluation",
        "issue-analysis-schema",
        {"type": "schema", "inputSchema": schema},
    )
    values = (workspace, workflow, task, agent, prompt, model, evaluation)
    return ResourceCollection(workspace=workspace, resources=values), task


def denied_resource_collection() -> tuple[ResourceCollection, Resource]:
    resources, task = resource_collection()
    original_agent = next(item for item in resources.resources if item.kind == "Agent")
    agent_spec = deepcopy(original_agent.data["spec"])
    agent_spec["toolRefs"] = [ref("Tool", "github-read-issue")]
    agent_spec["policyRefs"] = [ref("Policy", "deny-github-read")]
    denied_agent = resource("Agent", "issue-analyzer", agent_spec)
    tool = resource(
        "Tool",
        "github-read-issue",
        {
            "category": "external-service",
            "capabilities": ["github.issue.read"],
            "inputSchema": {"type": "object"},
            "outputSchema": {"type": "object"},
        },
    )
    policy = resource(
        "Policy",
        "deny-github-read",
        {
            "type": "pre-execution-capability",
            "rules": [
                {
                    "effect": "deny",
                    "capabilities": ["github.issue.read"],
                    "reason": "Issue reads are disabled for this Task.",
                }
            ],
        },
    )
    values = tuple(
        item for item in resources.resources if item.kind != "Agent"
    ) + (denied_agent, tool, policy)
    return ResourceCollection(workspace=resources.workspace, resources=values), task


def resource(kind: str, name: str, spec: dict) -> Resource:
    resource_ref = ResourceRef(kind, name, "1.0.0")
    return Resource(
        ref=resource_ref,
        path=Path(f".ai/{kind.lower()}s/{name}.yaml"),
        data={
            "apiVersion": "aep.dev/v1alpha1",
            "kind": kind,
            "metadata": {"name": name, "version": "1.0.0"},
            "spec": spec,
        },
        references=(),
    )


def ref(kind: str, name: str) -> dict[str, str]:
    return {"kind": kind, "name": name, "version": "1.0.0"}


def repository_provider() -> InMemoryRepositoryKnowledgeProvider:
    return InMemoryRepositoryKnowledgeProvider(
        RepositoryKnowledgeSnapshot(
            api_version="aep.dev/repository-knowledge/v1",
            snapshot_version="snapshot-analyze-v1",
            repository_revision=REVISION,
            created_at=TIMESTAMP,
            scanner_version="mvp-scanner/1.0.0",
            files=(),
            documentation=(),
            dependency_manifests=(),
            test_command_hints=(),
        )
    )


def workflow_execution() -> dict:
    return {
        "apiVersion": "aep.dev/v1alpha1",
        "kind": "WorkflowExecution",
        "id": WORKFLOW_ID,
        "traceId": "trace-analyze-0001",
        "createdAt": TIMESTAMP,
        "updatedAt": TIMESTAMP,
        "provenance": {
            "actor": "workflow-controller",
            "repositoryRevision": REVISION,
            "resourceRefs": [ref("Event", "github-issue-created")],
        },
        "workflowRef": ref("Workflow", "issue-to-pr"),
        "eventRef": ref("Event", "github-issue-created"),
        "eventId": EVENT_ID,
        "repositoryRevision": REVISION,
        "knowledgeGraphVersion": "snapshot-analyze-v1",
        "status": "RUNNING",
        "startedAt": TIMESTAMP,
        "taskExecutionIds": [TASK_EXECUTION_ID],
    }


def task_execution() -> dict:
    return {
        "apiVersion": "aep.dev/v1alpha1",
        "kind": "TaskExecution",
        "id": TASK_EXECUTION_ID,
        "traceId": "trace-analyze-0001",
        "createdAt": TIMESTAMP,
        "updatedAt": TIMESTAMP,
        "provenance": {
            "actor": "workflow-scheduler",
            "workflowExecutionId": WORKFLOW_ID,
            "repositoryRevision": REVISION,
            "resourceRefs": [ref("Task", "analyze-issue")],
        },
        "workflowExecutionId": WORKFLOW_ID,
        "taskRef": ref("Task", "analyze-issue"),
        "attempt": 1,
        "status": "RUNNING",
        "dependencyTaskExecutionIds": [],
        "startedAt": TIMESTAMP,
    }


def normalized_event() -> dict:
    return {
        "id": EVENT_ID,
        "source": "github",
        "type": "github.issue.created",
        "repository": {"id": 123, "full_name": "octo/repo"},
        "issue": {
            "id": 456,
            "number": 29,
            "title": "Add AnalyzeIssue handling",
            "body": "Create the first cognitive Task handler.",
        },
        "sender": {"id": 789, "login": "octocat"},
        "receivedAt": TIMESTAMP,
        "deduplicationKey": "github:delivery:analyze-0001",
    }


def retry_task_execution() -> dict:
    execution = deepcopy(task_execution())
    execution.update({
        "id": "taskexecution-cccccccccccc",
        "attempt": 2,
        "createdAt": "2026-08-06T12:00:01Z",
        "updatedAt": "2026-08-06T12:00:01Z",
        "startedAt": "2026-08-06T12:00:01Z",
    })
    return execution


def test_execution_budget_exact_invocation_limit_blocks_retry_attempt() -> None:
    resources, task = resource_collection(
        task_budget={"maxModelInvocations": 1}
    )
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
        ),
        resource_set=(resources, task),
    )

    first = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert first.succeeded is True
    assert len(adapter.requests) == 1
    workflow = store.get(WORKFLOW_ID)
    assert workflow["budgetConsumption"]["workflow"]["modelInvocations"] == 1
    assert workflow["budgetConsumption"]["tasks"][
        "Task|analyze-issue|1.0.0"
    ]["modelInvocations"] == 1

    retry = retry_task_execution()
    store.create(retry, deterministic_key="task-retry")
    result = handler.execute(task, store.get(retry["id"]))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.POLICY
    assert "execution budget exhausted" in result.message
    assert len(adapter.requests) == 1
    failed = store.get(retry["id"])
    assert failed["budgetDecision"]["allowed"] is False
    assert failed["budgetDecision"]["reason"] == "BUDGET_EXHAUSTED"
    assert failed["budgetDecision"]["dimension"] == "maxModelInvocations"
    assert "agentInvocationIds" not in failed


def test_execution_budget_rejects_input_before_model_invocation() -> None:
    resources, task = resource_collection(task_budget={"maxInputTokens": 1})
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.POLICY
    assert adapter.requests == []
    failed = store.get(TASK_EXECUTION_ID)
    assert failed["budgetDecision"]["dimension"] == "maxInputTokens"


def test_execution_budget_clamps_provider_output_limit_and_records_exhaustion() -> None:
    resources, task = resource_collection(task_budget={"maxOutputTokens": 5})
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=5),
            latency_ms=12,
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    assert adapter.requests[0].configuration.token_limit == 5
    workflow = store.get(WORKFLOW_ID)
    consumption = workflow["budgetConsumption"]["workflow"]
    assert consumption["outputTokens"] == 5
    assert consumption["costStatus"] == "UNAVAILABLE"
    invocation = store.get(store.get(TASK_EXECUTION_ID)["agentInvocationIds"][0])
    assert invocation["budgetCharge"]["outputTokens"] == 5
    assert invocation["budgetCharge"]["costStatus"] == "UNAVAILABLE"


def test_execution_budget_clamps_adapter_retry_policy_to_invocation_limit() -> None:
    resources, task = resource_collection(
        task_budget={"maxModelInvocations": 1},
        model_retry_policy={"maxAttempts": 4, "backoffMs": 10},
    )
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    assert adapter.requests[0].configuration.max_attempts == 1


def test_execution_budget_without_model_output_limit_still_runs() -> None:
    resources, task = resource_collection(
        task_budget={"maxModelInvocations": 1},
        model_token_limit=None,
    )
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    assert adapter.requests[0].configuration.token_limit is None


def test_execution_budget_blocks_when_retry_success_hides_earlier_usage() -> None:
    resources, task = resource_collection(
        task_budget={"maxCostUsd": 100},
        model_pricing={
            "inputPerMillionTokens": 1,
            "outputPerMillionTokens": 1,
            "currency": "USD",
            "source": "fixture-prices",
        },
    )
    store, handler, task, _adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
            cost=0.01,
            provider_metadata={
                "attemptCount": 2,
                "attempts": [
                    {"attempt": 1, "code": "timeout"},
                    {"attempt": 2, "code": "succeeded"},
                ],
            },
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    consumption = store.get(WORKFLOW_ID)["budgetConsumption"]["tasks"][
        "Task|analyze-issue|1.0.0"
    ]
    assert consumption["blockedDecision"]["reason"] == "BUDGET_COST_UNAVAILABLE"
    assert consumption["blockedDecision"]["dimension"] == "maxCostUsd"


def test_execution_budget_retains_tokens_for_failed_dispatched_request() -> None:
    resources, task = resource_collection(task_budget={"maxOutputTokens": 5})
    store, handler, task, adapter = setup_handler(
        ModelInvocationError(
            "model provider request timed out",
            classification=ModelErrorClass.RECOVERABLE,
            code="timeout",
            provider_metadata={"attemptCount": 1},
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert result.succeeded is False
    consumption = store.get(WORKFLOW_ID)["budgetConsumption"]["tasks"][
        "Task|analyze-issue|1.0.0"
    ]
    assert consumption["outputTokens"] == 0
    assert consumption["reservedOutputTokens"] == 5

    retry = retry_task_execution()
    store.create(retry, deterministic_key="task-retry-token")
    blocked = handler.execute(task, store.get(retry["id"]))

    assert blocked.succeeded is False
    assert blocked.failure_class is FailureClass.POLICY
    assert blocked.message.startswith("execution budget exhausted")
    assert len(adapter.requests) == 1


def test_execution_budget_elapsed_uses_post_dispatch_completion_time() -> None:
    current = [datetime.fromisoformat(TIMESTAMP.replace("Z", "+00:00"))]

    def clock() -> str:
        return current[0].isoformat().replace("+00:00", "Z")

    class AdvancingAdapter(FakeModelAdapter):
        def invoke(self, request):
            current[0] += timedelta(seconds=10)
            return super().invoke(request)

    resources, task = resource_collection(task_budget={"maxElapsedMs": 5_000})
    response = ModelResponse(
        output=VALID_ANALYSIS,
        usage=ModelUsage(input_tokens=31, output_tokens=19),
        latency_ms=10_000,
    )
    adapter = AdvancingAdapter([response])
    store, handler, task, _adapter = setup_handler(
        response,
        resource_set=(resources, task),
        clock=clock,
        adapter=adapter,
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is True
    consumption = store.get(WORKFLOW_ID)["budgetConsumption"]["tasks"][
        "Task|analyze-issue|1.0.0"
    ]
    assert consumption["elapsedMs"] >= 10_000

    retry = retry_task_execution()
    store.create(retry, deterministic_key="task-retry-elapsed")
    blocked = handler.execute(task, store.get(retry["id"]))
    assert blocked.succeeded is False
    assert blocked.failure_class is FailureClass.POLICY
    assert "maxElapsedMs" in blocked.message


def test_execution_budget_cost_limit_without_pricing_blocks_before_dispatch() -> None:
    resources, task = resource_collection(task_budget={"maxCostUsd": 1})
    store, handler, task, adapter = setup_handler(
        ModelResponse(
            output=VALID_ANALYSIS,
            usage=ModelUsage(input_tokens=31, output_tokens=19),
            latency_ms=12,
            cost=0.25,
        ),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded is False
    assert result.failure_class is FailureClass.POLICY
    assert adapter.requests == []
    failed = store.get(TASK_EXECUTION_ID)
    assert failed["budgetDecision"]["reason"] == "BUDGET_COST_UNAVAILABLE"


def test_static_openai_model_with_empty_capabilities_remains_invocable() -> None:
    resources, task = resource_collection()
    model = resources.by_kind("Model")[0]
    model.data["spec"].update(provider="openai", capabilities={})
    store, handler, task, adapter = setup_handler(
        ModelResponse(output=VALID_ANALYSIS, usage=ModelUsage(31, 19), latency_ms=12),
        resource_set=(resources, task),
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.succeeded
    assert len(adapter.requests) == 1
    resolved = store.get(store.get(TASK_EXECUTION_ID)["resolvedAgentId"])
    assert "capabilities" not in resolved["modelConfiguration"]
    assert resolved["modelConfiguration"] == adapter.requests[0].configuration.as_record()


def test_rejected_model_output_retains_bounded_redacted_proposal_summary() -> None:
    store, handler, task, _adapter = setup_handler(
        ModelResponse(
            output={"requestedChange": "Missing required fields", "acceptanceCriteria": []},
            usage=ModelUsage(input_tokens=10, output_tokens=4),
            latency_ms=2,
        )
    )

    result = handler.execute(task, store.get(TASK_EXECUTION_ID))

    assert result.failure_class is FailureClass.EVALUATION
    assert result.details is not None
    summary = json.loads(result.details["rejectedProposalSummary"])
    assert summary["redacted"] is True
    assert "requestedChange" in summary["fields"]
    assert "Missing required fields" not in result.details["rejectedProposalSummary"]
