"""Source-bound scope verification without model-granted mutation authority."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from aep.analyze_issue import _validate_evaluator_owned_requirements, AnalyzeIssueContractError
from aep.criterion_ownership import (
    VERSION, PATH_REQUIREMENT, CriterionOwnershipError, explicit_scope,
    scope_binding, validate_ownership,
)

ROOT = Path(__file__).parents[1]
SCHEMA = json.loads((ROOT / "schemas/runtime/documentation-scope/v1/issue-analysis.schema.json").read_text())


def analysis():
    return {
        "ownershipVersion": VERSION,
        "requestedChange": "Add a README example without changing other files.",
        "acceptanceCriteria": [{"id": "scope", "text": "Only README.md may change."}],
        "acceptanceCriterionInsertions": [{"criterionId": "scope", "requiredInsertions": []}],
        "planningPredicates": [],
        "evaluatorRequirements": [{"criterionId": "scope", "owner": "PATCH_EVALUATION",
            "requirementId": PATH_REQUIREMENT, "path": "README.md", "selectionReason": "Explicit file restriction",
            "source": {"field": "body", "line": 1, "quote": "Only modify `README.md`."}}],
        "unsupportedCriteria": [], "risks": [], "likelyRepositoryAreas": ["README.md"],
    }


def event():
    from test_analyze_issue import normalized_event
    value = normalized_event()
    value["issue"]["body"] = "Only modify `README.md`."
    return value


@pytest.mark.parametrize("replay", [False, True])
def test_historical_semantic_failures_pass_declared_json_schema(replay):
    legacy_schema = json.loads((ROOT / "fixtures/documentation-scope/legacy-analysis.schema.json").read_text())
    value = analysis()
    for key in ("ownershipVersion", "unsupportedCriteria"):
        value.pop(key)
    value["evaluatorRequirements"] = []
    value["acceptanceCriteria"].append({"id": "content", "text": "README contains an example."})
    value["acceptanceCriterionInsertions"].append({"criterionId": "content", "requiredInsertions": []})
    value["planningPredicates"] = [{"criterionId": "content", "scopeType": "EXACT", "path": "README.md",
        "maxPaths": 1, "maxBytes": 4096, "region": {"kind": "MARKDOWN_SECTION", "name": "Examples"},
        "predicate": {"kind": "TEXT_ABSENT", "value": "example"},
        "postcondition": {"kind": "TEXT_PRESENT", "value": "example"}, "selectionReason": "Requested content"}]
    if replay:
        value["evaluatorRequirements"] = [{"criterionId": "ER-DIFF-CHECK-README", "owner": "PATCH_EVALUATION",
            "requirementId": "DIFF_CHECK_PASSES", "path": "README.md", "selectionReason": "Invented verifier"}]
    original = deepcopy(value)
    Draft202012Validator(legacy_schema).validate(value)
    with pytest.raises(AnalyzeIssueContractError, match="unsupported evaluator-owned|requires document or evaluator ownership"):
        _validate_evaluator_owned_requirements(value)
    assert value == original


@pytest.mark.parametrize("quote,expected", [
    ("Only modify `README.md`.", ("README.md",)),
    ("Only `README.md` may change.", ("README.md",)),
    ("- Change only `README.md` and `docs/guide.md`.", ("README.md", "docs/guide.md")),
])
def test_explicit_exact_scope(quote, expected):
    assert explicit_scope(quote) == expected


@pytest.mark.parametrize("anchor", ["README.md", "docs/guide.md"])
def test_equivalent_valid_member_choices_do_not_change_resolved_scope(anchor):
    value, source = analysis(), event()
    quote = "Only modify `docs/guide.md` and `README.md`."
    source["issue"]["body"] = quote
    requirement = value["evaluatorRequirements"][0]
    requirement.update(path=anchor, source={"field": "body", "line": 1, "quote": quote})
    assert validate_ownership(value, event=source, revision="a" * 40)["scope"]["allowedPaths"] == ["README.md", "docs/guide.md"]


@pytest.mark.parametrize("quote", ["Documentation only.", "No runtime behavior changes.",
    "Only modify ../README.md.", "Only modify docs/*.md.", "Only modify C:/README.md.",
    "Only modify docs/.", "Only modify README.md or src/aep/x.py."])
def test_ambiguous_or_unsafe_scope_cannot_become_authority(quote):
    with pytest.raises(CriterionOwnershipError):
        explicit_scope(quote)


def test_original_issue_behavior_restriction_has_explicit_unsupported_representation():
    source = json.loads((ROOT / "fixtures/documentation-scope/issue-120.json").read_text())
    quote = source["issue"]["body"].splitlines()[-1]
    with pytest.raises(CriterionOwnershipError, match="UNSUPPORTED_SCOPE"):
        explicit_scope(quote)
    value = analysis()
    value["acceptanceCriteria"][0]["text"] = quote.removeprefix("- ")
    value["evaluatorRequirements"] = []
    value["unsupportedCriteria"] = [{"criterionId": "scope", "reason": "File membership cannot establish unchanged runtime behavior."}]
    Draft202012Validator(SCHEMA).validate(value)
    assert validate_ownership(value, event=source, revision="a" * 40) == {}


def test_supported_source_scope_is_bound_without_mutating_analysis():
    value = analysis()
    original = deepcopy(value)
    Draft202012Validator(SCHEMA).validate(value)
    bindings = validate_ownership(value, event=event(), revision="a" * 40)
    assert bindings["scope"]["allowedPaths"] == ["README.md"]
    assert bindings["scope"]["repositoryRevision"] == "a" * 40
    assert bindings["scope"]["requestDigest"].startswith("sha256:")
    assert "authorizedPaths" not in bindings["scope"]
    assert original == value


@pytest.mark.parametrize("closed", [False, True])
def test_source_binding_distinguishes_fenced_examples_from_following_instructions(closed):
    value, source = analysis(), event()
    lines = ["```text", "Example"] + (["```"] if closed else []) + ["Only modify `README.md`."]
    source["issue"]["body"] = "\n".join(lines)
    value["evaluatorRequirements"][0]["source"]["line"] = len(lines)
    if closed:
        assert validate_ownership(value, event=source, revision="a" * 40)["scope"]
    else:
        with pytest.raises(CriterionOwnershipError, match="AMBIGUOUS_SOURCE"):
            validate_ownership(value, event=source, revision="a" * 40)


@pytest.mark.parametrize("corruption", ["unknown", "duplicate", "unowned", "conflict", "insertions", "quote", "path", "invented-check", "example"])
def test_invalid_bindings_fail_closed(corruption):
    value, source = analysis(), event()
    requirement = value["evaluatorRequirements"][0]
    if corruption == "unknown": requirement["criterionId"] = "invented"
    elif corruption == "duplicate": value["evaluatorRequirements"].append(deepcopy(requirement))
    elif corruption == "unowned": value["evaluatorRequirements"] = []
    elif corruption == "conflict": value["unsupportedCriteria"] = [{"criterionId": "scope", "reason": "unknown"}]
    elif corruption == "insertions": value["acceptanceCriterionInsertions"][0]["requiredInsertions"] = [{"path": "README.md", "value": "added"}]
    elif corruption == "quote": requirement["source"]["quote"] = "Only modify src/aep/x.py."
    elif corruption == "path": requirement["path"] = "src/aep/x.py"
    elif corruption == "invented-check":
        requirement["requirementId"] = "DIFF_CHECK_PASSES"
        value["acceptanceCriteria"][0]["text"] = "git diff --check passes"
    elif corruption == "example":
        source["issue"]["body"] = "> Only modify `README.md`."
        requirement["source"]["quote"] = source["issue"]["body"]
    with pytest.raises(CriterionOwnershipError):
        validate_ownership(value, event=source, revision="a" * 40)


def test_analysis_handler_publishes_explicit_unsupported_without_fake_scope():
    from test_analyze_issue import setup_handler, resource_collection, TASK_EXECUTION_ID
    from aep.model_invocation import ModelResponse, ModelUsage
    value = analysis()
    value["evaluatorRequirements"] = []
    value["unsupportedCriteria"] = [{"criterionId": "scope", "reason": "No trusted documentation taxonomy"}]
    store, handler, task, _ = setup_handler(ModelResponse(output=value, usage=ModelUsage(1, 1), latency_ms=1), resource_set=resource_collection(SCHEMA))
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert result.succeeded
    saved = handler._artifact_store.list_by_task_execution(TASK_EXECUTION_ID)
    content = json.loads(handler._artifact_store.get_content(saved[0]["id"]))
    assert content["unsupportedCriteria"] == value["unsupportedCriteria"]
    assert content["planningPredicates"] == []


def test_analysis_handler_checks_original_event_not_model_criterion_text():
    from test_analyze_issue import setup_handler, resource_collection, TASK_EXECUTION_ID
    from aep.model_invocation import ModelResponse, ModelUsage
    value = analysis()
    value["evaluatorRequirements"][0]["requirementId"] = "DIFF_CHECK_PASSES"
    value["acceptanceCriteria"][0]["text"] = "git diff --check passes"
    Draft202012Validator(SCHEMA).validate(value)
    store, handler, task, _ = setup_handler(ModelResponse(output=value, usage=ModelUsage(1, 1), latency_ms=1), resource_set=resource_collection(SCHEMA))
    handler._event_resolver = lambda _: event()
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert not result.succeeded
    assert "UNREQUESTED_CHECK" in result.message
    assert not handler._artifact_store.list_by_task_execution(TASK_EXECUTION_ID)
    execution = store.get(TASK_EXECUTION_ID)
    invocation = store.get(execution["agentInvocationIds"][0])
    evaluation = store.get(execution["evaluationResultIds"][0])
    assert invocation["outputSchemaValidation"] == "FAILED"
    assert invocation["output"] == value
    assert evaluation["outcome"] == "PASS"  # Declared JSON Schema is a separate check.


def test_scope_handler_accepts_supported_binding_and_records_success():
    from test_analyze_issue import setup_handler, resource_collection, TASK_EXECUTION_ID
    from aep.model_invocation import ModelResponse, ModelUsage
    value = analysis()
    store, handler, task, _ = setup_handler(ModelResponse(output=value, usage=ModelUsage(1, 1), latency_ms=1), resource_set=resource_collection(SCHEMA))
    handler._event_resolver = lambda _: event()
    assert handler.execute(task, store.get(TASK_EXECUTION_ID)).succeeded
    saved = handler._artifact_store.list_by_task_execution(TASK_EXECUTION_ID)
    assert json.loads(handler._artifact_store.get_content(saved[0]["id"])) == value


@pytest.mark.parametrize("unsupported_only", [False, True])
def test_context_materializes_non_authorizing_scope_and_unsupported_evidence(unsupported_only):
    import test_context_builder as inputs
    from aep.context_builder import ContextBuilder
    from aep.runtime_store import InMemoryRuntimeObjectStore
    from aep.build_implementation_plan import BuildImplementationPlanTaskHandler
    value = analysis()
    if unsupported_only:
        value["evaluatorRequirements"] = []
        value["unsupportedCriteria"] = [{"criterionId": "scope", "reason": "Unrepresentable restriction"}]
    artifacts = inputs.artifact_store()
    metadata = dict(artifacts.get("generatedartifact-aaaaaaaaaaaa"))
    metadata.update(id="generatedartifact-bbbbbbbbbbbb", artifactType="ISSUE_ANALYSIS")
    metadata.pop("contentAddress")
    artifacts.publish(metadata, value)
    task = inputs.task("plan", ["planning-evidence"])
    task["spec"]["planningPredicateSource"] = "PRIOR_ISSUE_ANALYSIS"
    execution = inputs.task_execution(task)
    execution["dependencyTaskExecutionIds"] = [inputs.PRIOR_TASK_EXECUTION_ID]
    runtime_store = inputs.seed_producer(InMemoryRuntimeObjectStore())
    source = inputs.event()
    source["issue"]["body"] = event()["issue"]["body"]
    context = ContextBuilder(repository_knowledge=inputs.knowledge_provider(), artifact_store=artifacts, runtime_store=runtime_store,
        repository_file_reader=inputs.InspectionReader(lambda *args: "# Examples\nold\n")).build(
            task=task, task_execution=execution, workflow_execution=inputs.workflow_execution(),
            event=source, prior_task_execution_ids=(inputs.PRIOR_TASK_EXECUTION_ID,), created_at=inputs.CREATED_AT)
    evidence = [item["content"] for item in context["elements"] if item["type"] == "planning-evidence"]
    if unsupported_only:
        assert len(evidence) == 1 and evidence[0]["unsupportedCriteria"]
        assert "path" not in evidence[0]
        handler = BuildImplementationPlanTaskHandler.__new__(BuildImplementationPlanTaskHandler)
        proposed = {"intendedFiles": [], "unsupportedAcceptanceCriteria": ["scope"]}
        proposed["authorizedPaths"] = ["src/aep/untrusted.py"]
        canonical = handler._authoritative_output(proposed, {}, inputs.workflow_execution(), context)
        assert canonical["authorizedPaths"] == []
        assert canonical["intendedFiles"] == []
        assert canonical["unsupportedAcceptanceCriteria"] == ["scope"]
    else:
        assert len(evidence) == 1 and evidence[0]["authorizationRole"] == "EVALUATOR_ONLY"
        assert evidence[0]["inspection"]["region"] is None
        assert evidence[0]["scopeBinding"]["allowedPaths"] == ("README.md",)
        assert evidence[0]["scopeBinding"]["repositoryRevision"] == inputs.REVISION


@pytest.mark.parametrize("drop", [False, True])
def test_planner_preserves_explicit_unsupported_disposition(drop):
    from test_build_implementation_plan import setup_handler, TASK_EXECUTION_ID
    value = analysis()
    value["evaluatorRequirements"] = []
    value["unsupportedCriteria"] = [{"criterionId": "scope", "reason": "Unrepresentable restriction"}]
    plan = {"acceptanceCriteriaClassifications": [{"criterionId": "scope", "criterion": "Only README.md may change.",
        "classification": "ALREADY_SATISFIED" if drop else "UNSUPPORTED", "requiredInsertions": []}],
        "requiredInsertions": [], "unsupportedAcceptanceCriteria": [] if drop else ["scope"]}
    _, handler, _, _ = setup_handler({}, analysis_output=value)
    if drop:
        with pytest.raises(ValueError, match="unsupported criteria must survive"):
            handler._validate_acceptance_criteria_accounting({"dependencyTaskExecutionIds": ["taskexecution-111111111111"]}, plan)
    else:
        handler._validate_acceptance_criteria_accounting({"dependencyTaskExecutionIds": ["taskexecution-111111111111"]}, plan)


@pytest.mark.parametrize("allowed", ["tracked.txt", "README.md"])
def test_patch_scope_is_independent_of_planned_paths(repository, allowed):
    from test_patch_evaluation import evaluate
    _, revision, _ = repository
    source = event()
    source["issue"]["body"] = f"Only modify `{allowed}`."
    req = {**analysis()["evaluatorRequirements"][0], "path": allowed,
           "source": {"field": "body", "line": 1, "quote": source["issue"]["body"]}}
    scope = scope_binding(req, source, revision)
    _, result = evaluate(repository, "clean.patch", allowed_paths=("tracked.txt",), evaluator_requirements=({
        "selectionId": "planselection-scope", "criterionId": "scope", "criterion": "Only the specified file may change",
        "owner": "PATCH_EVALUATION", "requirementId": PATH_REQUIREMENT, "scopeBinding": scope},))
    binding = result["evidence"]["evaluatorRequirements"][0]
    assert binding["changedPaths"] == ["tracked.txt"]
    assert binding["criterionId"] == "scope"
    assert binding["result"] == ("PASS" if allowed == "tracked.txt" else "FAIL")
    assert result["outcome"] == binding["result"]
    from aep.inspection_cli import ExecutionInspector
    safe = ExecutionInspector({}).safe_output(result["evidence"])
    assert safe["evaluatorRequirements"][0]["scopeBinding"]["source"]["quote"] == "[REDACTED]"
    assert safe["evaluatorRequirements"][0]["scopeBinding"]["allowedPaths"] == [allowed]


def test_stale_changed_path_binding_cannot_be_evaluated(repository):
    from test_patch_evaluation import evaluate
    binding = scope_binding(analysis()["evaluatorRequirements"][0], event(), "0" * 40)
    with pytest.raises(ValueError, match="missing or stale"):
        evaluate(repository, "clean.patch", evaluator_requirements=({"selectionId": "planselection-scope",
            "criterionId": "scope", "criterion": "scope", "owner": "PATCH_EVALUATION", "requirementId": PATH_REQUIREMENT,
            "scopeBinding": binding},))


def test_rename_restriction_checks_source_as_well_as_destination(repository):
    from test_patch_evaluation import evaluate
    _, revision, _ = repository
    source = event()
    source["issue"]["body"] = "Only modify private/tracked.txt."
    scope = scope_binding({"path": "private/tracked.txt", "source": {"field": "body", "line": 1,
        "quote": source["issue"]["body"]}}, source, revision)
    _, result = evaluate(repository, "rename.patch", allowed_paths=("tracked.txt", "private/tracked.txt"),
        evaluator_requirements=({"selectionId": "planselection-scope", "criterionId": "scope", "criterion": "rename scope",
            "owner": "PATCH_EVALUATION", "requirementId": PATH_REQUIREMENT, "scopeBinding": scope},))
    binding = result["evidence"]["evaluatorRequirements"][0]
    assert binding["violations"] == ["tracked.txt"]
    assert binding["result"] == "FAIL"


def test_explicit_unsupported_remains_a_patch_acceptance_blocker(repository):
    from test_patch_evaluation import artifact, evaluate_patch, InMemoryRuntimeObjectStore
    _, revision, adapter = repository
    content = (ROOT / "fixtures/patch-evaluation/clean.patch").read_bytes()
    result = evaluate_patch(store=InMemoryRuntimeObjectStore(), git_adapter=adapter, authorize_git=lambda _: True,
        result_id="evaluationresult-123456789abc", task_execution_id="taskexecution-123456789abc",
        evaluation_ref={"kind": "Evaluation", "name": "patch-safety", "version": "1.4.0"},
        patch_artifact=artifact(content, revision), patch_content=content, expected_revision=revision,
        allowed_paths=("tracked.txt",), unsupported_acceptance_criteria=("unknown-behavior",),
        working_branch="agent/work", correlation={"traceId": "trace-scope", "workflowExecutionId": "workflowexecution-123456789abc",
            "taskExecutionId": "taskexecution-123456789abc"}, timestamp="2026-08-04T00:00:00Z",
        provenance={"actor": "patch-evaluator", "resourceRefs": []})
    assert result["outcome"] == "FAIL"
    assert "UNSUPPORTED_ACCEPTANCE_CRITERION" in {item["code"] for item in result["evidence"]["errors"]}


@pytest.mark.parametrize("unsupported_only", [False, True])
def test_controlled_synthetic_issue_runs_analysis_and_planning_with_scope_evidence(unsupported_only):
    """Exercise the real two handlers, scheduler and immutable artifact boundary."""
    from dataclasses import replace
    import test_analyze_issue as analyzer
    import test_build_implementation_plan as planner
    import test_context_builder as inputs
    from aep.analyze_issue import AnalyzeIssueTaskHandler
    from aep.build_implementation_plan import BuildImplementationPlanTaskHandler
    from aep.context_builder import ContextBuilder
    from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
    from aep.model_invocation import FakeModelAdapter, ModelResponse, ModelUsage
    from aep.resource_loader import ResourceCollection
    from aep.runtime_store import InMemoryRuntimeObjectStore
    from aep.task_dag import resolve_task_dag
    from aep.workflow_scheduler import WorkflowScheduler

    proposed = analysis()
    proposed["acceptanceCriteria"].append({"id": "content", "text": "Add the requested example."})
    insertion = {"path": "README.md", "value": "new"}
    proposed["acceptanceCriterionInsertions"].append({"criterionId": "content", "requiredInsertions": [insertion]})
    proposed["planningPredicates"] = [{"criterionId": "content", "scopeType": "EXACT", "path": "README.md",
        "maxPaths": 1, "maxBytes": 4096, "region": {"kind": "MARKDOWN_SECTION", "name": "Examples"},
        "predicate": {"kind": "TEXT_PRESENT", "value": "old"},
        "postcondition": {"kind": "TEXT_PRESENT", "value": "new"}, "selectionReason": "Requested example"}]
    plan_schema = json.loads((ROOT / ".ai/tasks/build-implementation-plan.yaml").read_text())["spec"]["outputs"]
    plan_output = {"intendedFiles": ["README.md"], "deletionAuthorizedFiles": [], "noChangeFiles": [],
        "requiredInsertions": [insertion], "unsupportedAcceptanceCriteria": [],
        "acceptanceCriteriaClassifications": [
            {"criterionId": "scope", "criterion": "Only README.md may change.", "classification": "EVALUATOR_OWNED", "requiredInsertions": []},
            {"criterionId": "content", "criterion": "Add the requested example.", "classification": "REQUIRED_INSERTION", "requiredInsertions": [insertion]}],
        "tests": ["Inspect the example"], "assumptions": [], "risks": [], "implementationSteps": ["Update the example"],
        **{key: [] for key in ("authorizedPaths", "requiredChangePaths", "verifiedNoChangePaths", "unsupportedPaths", "pathEvidence", "evaluatorEvidence")}}
    if unsupported_only:
        proposed = analysis()
        proposed["evaluatorRequirements"] = []
        proposed["unsupportedCriteria"] = [{"criterionId": "scope", "reason": "Scope interpretation requires review"}]
        plan_output.update(intendedFiles=[], requiredInsertions=[], unsupportedAcceptanceCriteria=["scope"],
            acceptanceCriteriaClassifications=[{"criterionId": "scope", "criterion": "Only README.md may change.",
                "classification": "UNSUPPORTED", "requiredInsertions": []}])
    analysis_resources, analysis_task = analyzer.resource_collection(SCHEMA)
    planning_resources, _ = planner.resource_collection(evaluation_schema=plan_schema)
    resources_by_ref = {r.ref: r for r in (*analysis_resources.resources, *planning_resources.resources)}
    for ref, resource in list(resources_by_ref.items()):
        data = deepcopy(resource.data)
        if resource.kind == "Workflow":
            data["spec"]["tasks"] = [{"taskRef": analyzer.ref("Task", "analyze-issue")},
                {"taskRef": analyzer.ref("Task", "build-implementation-plan"), "dependsOn": [analyzer.ref("Task", "analyze-issue")]}]
        if resource.kind == "Task" and resource.name == "build-implementation-plan":
            data["spec"].update(outputs=plan_schema, requiredContext=["prior-artifacts", "planning-evidence"],
                planningPredicateSource="PRIOR_ISSUE_ANALYSIS", planningEvidenceInspection={
                    "maxFileBytes": 262144, "maxTotalBytes": 1048576, "statusFieldScanBytes": 65536})
        if resource.kind == "Agent" and resource.name == "planner":
            data["spec"]["outputSchema"] = plan_schema
        resources_by_ref[ref] = replace(resource, data=data)
    resources = ResourceCollection(analysis_resources.workspace, tuple(resources_by_ref.values()))
    workflow = next(r for r in resources.resources if r.kind == "Workflow")
    dag = resolve_task_dag(workflow, resources)
    store = InMemoryRuntimeObjectStore()
    root = analyzer.workflow_execution()
    root["taskExecutionIds"] = []
    store.create(root, deterministic_key="workflow")
    artifacts = InMemoryGeneratedArtifactStore(runtime_store=store)
    context_builder = ContextBuilder(repository_knowledge=inputs.knowledge_provider(
        revision=analyzer.REVISION, snapshot_version=root["knowledgeGraphVersion"]), artifact_store=artifacts,
        runtime_store=store, repository_file_reader=inputs.InspectionReader(lambda *args: "# Examples\nold\n"))
    adapter = FakeModelAdapter([ModelResponse(output=value, usage=ModelUsage(10, 10), latency_ms=1)
                               for value in (proposed, plan_output)])
    kwargs = dict(resources=resources, runtime_store=store, context_builder=context_builder,
        artifact_store=artifacts, model_adapter=adapter, event_resolver=lambda _: event(), clock=lambda: analyzer.TIMESTAMP)
    handlers = {"analyze-issue": AnalyzeIssueTaskHandler(**kwargs), "build-implementation-plan": BuildImplementationPlanTaskHandler(**kwargs)}
    class Executor:
        def execute(self, task, execution):
            return handlers[task.name].execute(task, execution)
    scheduler = WorkflowScheduler(store, Executor(), clock=lambda: analyzer.TIMESTAMP)
    for _ in range(2):
        scheduler.reconcile(dag, store.get(root["id"]))
    tasks = [o for o in store.list_by_workflow_execution(root["id"]) if o["kind"] == "TaskExecution"]
    assert len(tasks) == 2 and all(t["status"] == "SUCCEEDED" for t in tasks), tasks
    plan_artifact = next(a for a in artifacts.list_by_task_execution(tasks[1]["id"]) if a["artifactType"] == "IMPLEMENTATION_PLAN")
    result = json.loads(artifacts.get_content(plan_artifact["id"]))
    assert result["authorizedPaths"] == ([] if unsupported_only else ["README.md"])
    assert len(result["evaluatorEvidence"]) == (0 if unsupported_only else 1)
    assert len(result["pathEvidence"]) == (0 if unsupported_only else 1)
    if unsupported_only:
        from aep.generate_patch import _allowed_paths, GeneratePatchContractError
        assert result["unsupportedAcceptanceCriteria"] == ["scope"]
        with pytest.raises(GeneratePatchContractError):
            _allowed_paths(result)


@pytest.mark.parametrize("allowed", ["src/app.py", "README.md"])
def test_generate_patch_consumes_persisted_scope_evidence_and_rolls_back_violation(tmp_path, monkeypatch, allowed):
    import test_generate_patch as inputs
    from aep.planning_evidence import finalize_planning_evidence
    original_context, original_plan = inputs.planning_context, inputs.evidence_plan
    records = []
    def context(revision, editable):
        value = original_context(revision, editable)
        source = event()
        quote = f"Only modify `{allowed}`."
        source["issue"]["body"] = quote
        binding = scope_binding({"path": allowed, "source": {"field": "body", "line": 1, "quote": quote}}, source, revision)
        record = deepcopy(editable)
        record.update(path=allowed, authorizationRole="EVALUATOR_ONLY", scopeClass="WHOLE_FILE_EVALUATOR",
            owningEvaluator="PATCH_EVALUATION", requirementId=PATH_REQUIREMENT, criterionId="scope",
            criterion="Only the specified file may change", scopeBinding=binding)
        record = finalize_planning_evidence(record,
            postconditions=[{"kind": "EVALUATOR_REQUIREMENT", "value": PATH_REQUIREMENT}],
            postcondition_results=[{"kind": "EVALUATOR_REQUIREMENT", "value": PATH_REQUIREMENT, "result": "EVALUATOR_OWNED"}],
            selection_reasons=["Explicit source restriction"])
        records.append(record)
        value["elements"].append({"type": "planning-evidence", "content": record,
            "provenance": {"actor": "context-builder", "repositoryRevision": revision, "resourceRefs": []}})
        return value
    def plan(record, **kwargs):
        return {**original_plan(record, **kwargs), "evaluatorEvidence": [records[0]["selectionId"]]}
    monkeypatch.setattr(inputs, "planning_context", context)
    monkeypatch.setattr(inputs, "evidence_plan", plan)
    store, handler, task, _, workspace, _ = inputs.setup_handler(tmp_path,
        {"changes": [{"path": "src/app.py", "content": "value = 2\n"}],
         "dispositions": [{"path": "src/app.py", "disposition": "CHANGE"}]},
        evidence_bound=True, postcondition_value="value = 2")
    result = handler.execute(task, store.get(inputs.TASK_EXECUTION_ID))
    assert result.succeeded == (allowed == "src/app.py"), result.message
    task_state = store.get(inputs.TASK_EXECUTION_ID)
    evaluation = next(store.get(key) for key in task_state["evaluationResultIds"]
                      if store.get(key)["evaluationRef"]["name"] == "patch-safety")
    evidence = evaluation["evidence"]["evaluatorRequirements"][0]
    assert evidence["criterionId"] == "scope"
    assert evidence["scopeBinding"]["allowedPaths"] == [allowed]
    assert (workspace / "src/app.py").read_text() == ("value = 2\n" if result.succeeded else "value = 1\n")


# Reuse the real Git adapter fixture, including platform-specific subprocess setup.
from test_patch_evaluation import repository  # noqa: E402, F401
