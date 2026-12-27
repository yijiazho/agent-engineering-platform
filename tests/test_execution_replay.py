import json
import pytest

from aep.execution_replay import ExecutionReplayService, ReplayError
from aep.inspection_cli import main
from aep.runtime_store import InMemoryRuntimeObjectStore
from aep.workflow_execution import _runtime_validator


def _store():
    store = InMemoryRuntimeObjectStore()
    source = {"apiVersion": "aep.dev/v1alpha1", "kind": "WorkflowExecution", "id": "wf-source",
        "traceId": "trace-source", "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
        "workflowRef": {"kind": "Workflow", "name": "build", "version": "1.0.0"},
        "eventRef": {"kind": "Event", "name": "trigger", "version": "1.0.0"}, "eventId": "event-1",
        "repositoryRevision": "a" * 40, "knowledgeGraphVersion": "snapshot-1", "status": "SUCCEEDED",
        "taskExecutionIds": [], "provenance": {"actor": "test", "resourceRefs": [
            {"kind": "Workflow", "name": "build", "version": "1.0.0"},
            {"kind": "Event", "name": "trigger", "version": "1.0.0"},
            {"kind": "Prompt", "name": "plan", "version": "1.0.0"},
            {"kind": "Model", "name": "reasoner", "version": "1.0.0"}], "repositoryRevision": "a" * 40}}
    store.create(source, deterministic_key="source")
    return store, source


def test_exact_replay_is_distinct_and_preserves_lineage_and_inputs():
    store, source = _store()
    replay = ExecutionReplayService(store).replay("wf-source", timestamp="2026-01-02T00:00:00Z")
    assert replay["id"] != source["id"]
    assert replay["sourceExecutionId"] == source["id"]
    assert replay["status"] == "PENDING"
    assert "startedAt" not in replay
    assert replay["repositoryRevision"] == source["repositoryRevision"]
    assert replay["replayProvenance"]["publicationMode"] == "disabled"
    events = [item for item in store.list_by_workflow_execution(replay["id"]) if item["kind"] == "ExecutionEvent"]
    assert [event["eventType"] for event in events] == ["WorkflowExecutionReplayCreated"]
    assert store.get("wf-source") == source


def test_replay_does_not_inherit_execution_local_resume_history():
    store, source = _store()
    store._objects[source["id"]].update(activeResumeId="workflowresume-" + "a" * 24,
                                       resumeIds=["workflowresume-" + "a" * 24])
    replay = ExecutionReplayService(store).replay(source["id"], timestamp="2026-01-02T00:00:00Z")
    assert "activeResumeId" not in replay and not replay.get("resumeIds")
    assert store.get(source["id"])["resumeIds"] == ["workflowresume-" + "a" * 24]


def test_override_requires_versioned_known_resource_and_records_provenance():
    store, _ = _store()
    replay = ExecutionReplayService(store).replay(
        "wf-source", overrides=["Prompt:plan:2.0.0", "Model:reasoner:3.0.0"]
    )
    assert replay["replayProvenance"]["overrides"] == [
        {"kind": "Prompt", "name": "plan", "version": "2.0.0"},
        {"kind": "Model", "name": "reasoner", "version": "3.0.0"},
    ]
    assert next(ref for ref in replay["replayProvenance"]["resourceRefs"] if ref["kind"] == "Prompt")["version"] == "2.0.0"
    try:
        ExecutionReplayService(store).replay("wf-source", overrides=["Model:current:latest"])
    except ReplayError:
        pass
    else:
        raise AssertionError("floating override was accepted")
    for invalid in ("Prompt:plan:not-a-version", "Prompt:plan:LATEST"):
        try:
            ExecutionReplayService(store).replay("wf-source", overrides=[invalid])
        except ReplayError:
            pass
        else:
            raise AssertionError(f"invalid override version was accepted: {invalid}")


def test_exact_replay_fails_closed_without_historical_dependencies():
    store, source = _store()
    broken = dict(source); broken["id"] = "wf-broken"; broken["repositoryRevision"] = ""
    store.create(broken, deterministic_key="broken")
    try:
        ExecutionReplayService(store).replay("wf-broken")
    except ReplayError as error:
        assert "historical" in str(error)
    else:
        raise AssertionError("missing revision was accepted")


def test_reuse_context_rejects_missing_historical_context():
    store = InMemoryRuntimeObjectStore()
    _, source = _store()
    source["taskExecutionIds"] = ["task-source"]
    store.create(source, deterministic_key="source")
    task = {"id": "task-source", "kind": "TaskExecution", "workflowExecutionId": source["id"],
            "contextPackageId": "context-missing"}
    store.create(task, deterministic_key="task")
    try:
        ExecutionReplayService(store).replay("wf-source")
    except ReplayError as error:
        assert "ContextPackage" in str(error)
    else:
        raise AssertionError("missing historical ContextPackage was accepted")


def test_replay_requires_terminal_source_and_collects_related_resource_refs():
    store, source = _store()
    running = dict(source); running.update({"id": "wf-running", "status": "RUNNING"})
    store.create(running, deterministic_key="running")
    try:
        ExecutionReplayService(store).replay("wf-running")
    except ReplayError as error:
        assert "terminal" in str(error)
    else:
        raise AssertionError("nonterminal source was replayed")
    related = {"id": "resolved-1", "kind": "ResolvedAgent", "workflowExecutionId": "wf-source",
               "provenance": {"resourceRefs": [{"kind": "Agent", "name": "planner", "version": "1.0.0"},
                   {"kind": "Model", "name": "reasoner", "version": "2.1.0"}]},
               "promptRef": {"kind": "Prompt", "name": "plan", "version": "1.0.0"}}
    store.create(related, deterministic_key="resolved")
    replay = ExecutionReplayService(store).replay("wf-source", overrides=["Prompt:plan:3.0.0"])
    refs = replay["replayProvenance"]["resourceRefs"]
    assert {ref["kind"] for ref in refs} >= {"Agent", "Model", "Prompt", "Workflow", "Event"}
    assert next(ref for ref in refs if ref["kind"] == "Prompt")["version"] == "3.0.0"
    assert "resolvedTaskPlan" not in replay


def test_replay_collects_unstarted_plan_task_refs_and_preserves_plan():
    _, source = _store()
    source["resolvedTaskPlan"] = [
        {"taskRef": {"kind": "Task", "name": "compile", "version": "1.0.0"}, "dependencies": []},
        {"taskRef": {"kind": "Task", "name": "publish", "version": "2.0.0"},
         "dependencies": [{"kind": "Task", "name": "compile", "version": "1.0.0"}]},
    ]
    store = InMemoryRuntimeObjectStore()
    store.create(source, deterministic_key="source-with-plan")
    replay = ExecutionReplayService(store).replay("wf-source")
    assert replay["resolvedTaskPlan"] == source["resolvedTaskPlan"]
    task_versions = {(ref["name"], ref["version"]) for ref in replay["replayProvenance"]["resourceRefs"] if ref["kind"] == "Task"}
    assert task_versions == {("compile", "1.0.0"), ("publish", "2.0.0")}


def test_context_reuse_reads_provenance_ownership_and_collects_knowledgebase_refs():
    store = InMemoryRuntimeObjectStore()
    _, source = _store()
    source["taskExecutionIds"] = ["task-source"]
    store.create(source, deterministic_key="source")
    store.create({"id": "task-source", "kind": "TaskExecution", "workflowExecutionId": "wf-source",
                  "contextPackageId": "context-source", "taskRef": {"kind": "Task", "name": "plan", "version": "1.0.0"}},
                 deterministic_key="task")
    store.create(
        {
            "id": "context-source", "kind": "ContextPackage",
            "taskRef": {"kind": "Task", "name": "plan", "version": "1.0.0"},
            "provenance": {
                "workflowExecutionId": "wf-source", "taskExecutionId": "task-source",
                "resourceRefs": [{"kind": "Task", "name": "plan", "version": "1.0.0"}],
            },
            "repositoryRevision": source["repositoryRevision"],
            "elements": [{"type": "knowledge", "provenance": {"resourceRefs": [
                {"kind": "KnowledgeBase", "name": "repo-docs", "version": "1.2.0"},
            ]}}],
        },
        deterministic_key="context",
    )
    replay = ExecutionReplayService(store).replay("wf-source")
    refs = replay["replayProvenance"]["resourceRefs"]
    assert {ref["kind"] for ref in refs} >= {"KnowledgeBase", "Task"}
    assert replay["replayProvenance"]["contextIdentities"][0]["mode"] == "reuse"


def test_context_rebuild_fails_closed_without_rebuilder_and_on_identity_mismatch():
    store = InMemoryRuntimeObjectStore()
    _, source = _store()
    source["taskExecutionIds"] = ["task-source"]
    store.create(source, deterministic_key="source")
    store.create({
        "id": "task-source", "kind": "TaskExecution",
        "workflowExecutionId": source["id"], "contextPackageId": "context-source",
        "taskRef": {"kind": "Task", "name": "plan", "version": "1.0.0"},
    }, deterministic_key="task")
    context = {
        "id": "context-source", "kind": "ContextPackage",
        "taskExecutionId": "task-source", "taskRef": {"kind": "Task", "name": "plan", "version": "1.0.0"},
        "repositoryRevision": source["repositoryRevision"], "elements": [{"type": "event", "content": {"id": "event-1"}}],
        "provenance": {"workflowExecutionId": source["id"], "taskExecutionId": "task-source"},
    }
    store.create(context, deterministic_key="context")

    rebuilt = ExecutionReplayService(store).replay("wf-source", context_mode="rebuild")
    assert rebuilt["replayProvenance"]["contextIdentities"][0]["mode"] == "rebuild"
    with pytest.raises(ReplayError, match="identity mismatch"):
        ExecutionReplayService(
            store,
            context_rebuilder=lambda task, prior: {**prior, "elements": []},
        ).replay("wf-source", context_mode="rebuild")


def test_invalid_timestamp_fails_before_store_mutation():
    store, _ = _store()
    before = len(store.list_by_workflow_execution("wf-source"))
    try:
        ExecutionReplayService(store).replay("wf-source", timestamp="not-rfc3339")
    except ReplayError as error:
        assert "RFC3339" in str(error)
    else:
        raise AssertionError("invalid replay timestamp was accepted")
    assert len(store.list_by_workflow_execution("wf-source")) == before


def test_atomic_runtime_create_rolls_back_if_initial_event_is_invalid():
    store = InMemoryRuntimeObjectStore()
    value = {"id": "execution-1", "kind": "WorkflowExecution"}
    try:
        store.create_with_event(value, {"id": "event-1", "kind": "WrongKind"}, deterministic_key="execution-1")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid initial event was accepted")
    assert store.get("execution-1") is None


def test_cli_replay_persists_execution(tmp_path, capsys):
    store, source = _store()
    path = tmp_path / "objects.json"
    path.write_text(json.dumps({"objects": {source["id"]: source}, "deterministicKeys": {"source": source["id"]}, "claims": {}, "objectOrder": [source["id"]]}), encoding="utf-8")
    assert main(["--state-file", str(path), "--output", "json", "replay", "wf-source", "--plan-only"]) == 0
    result = json.loads(capsys.readouterr().out)["workflowExecution"]
    assert result["sourceExecutionId"] == "wf-source"
    assert result["status"] == "PENDING"
    checkpoint = json.loads(path.read_text(encoding="utf-8"))
    assert len(checkpoint["objects"]) == 3
    events = [value for value in checkpoint["objects"].values() if value["kind"] == "ExecutionEvent"]
    assert len(events) == 1
    replay_record = next(value for value in checkpoint["objects"].values() if value.get("sourceExecutionId") == "wf-source")
    _runtime_validator("workflowexecution.schema.json").validate(replay_record)
    _runtime_validator("executionevent.schema.json").validate(events[0])
    assert main(["--state-file", str(path), "replay", "wf-source", "--plan-only"]) == 0
    human = capsys.readouterr().out
    assert "Status: PENDING" in human
    assert "Elapsed: not started" in human
    assert "Tasks:\n- none" in human


def test_cli_replay_reports_dispatched_failure_and_task_evidence(tmp_path, capsys, monkeypatch):
    _, source = _store()
    path = tmp_path / "objects.json"
    path.write_text(json.dumps({"objects": {source["id"]: source}}), encoding="utf-8")

    class FinishedRunner:
        def __init__(self, environment, *, state_file):
            assert state_file == path

        def replay(self, source_id, **kwargs):
            assert source_id == source["id"]
            checkpoint = json.loads(path.read_text(encoding="utf-8"))
            checkpoint["objects"]["wf-replay"] = {
                **source, "id": "wf-replay", "sourceExecutionId": source_id,
                "status": "FAILED", "startedAt": "2026-01-02T00:00:00Z",
                "completedAt": "2026-01-02T00:00:02Z", "taskExecutionIds": ["task-replay"],
            }
            checkpoint["objects"]["task-replay"] = {
                "kind": "TaskExecution", "id": "task-replay", "traceId": "trace-source",
                "workflowExecutionId": "wf-replay", "status": "FAILED",
                "taskRef": {"kind": "Task", "name": "AnalyzeIssue", "version": "1.0.0"},
            }
            path.write_text(json.dumps(checkpoint), encoding="utf-8")
            return "wf-replay"

    monkeypatch.setattr("aep.dogfood_runtime.DogfoodWorkflowRunner", FinishedRunner)
    args = ["--state-file", str(path), "--output", "json", "replay", source["id"]]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["workflowExecution"]["status"] == "FAILED"
    assert result["elapsed"]["milliseconds"] == 2000
    assert [(task["id"], task["status"]) for task in result["tasks"]] == [("task-replay", "FAILED")]
    assert {item["id"] for item in result["relatedObjects"]} == {"task-replay"}

    assert main(["--state-file", str(path), "replay", source["id"]]) == 0
    human = capsys.readouterr().out
    assert "Status: FAILED" in human
    assert "Elapsed: 2000 ms" in human
    assert "task-replay  Task/AnalyzeIssue:1.0.0  FAILED" in human
    assert "in progress" not in human


def test_cli_replay_without_runtime_configuration_requires_explicit_plan_only(
    tmp_path, capsys, monkeypatch,
):
    _, source = _store()
    path = tmp_path / "objects.json"
    original = {"objects": {source["id"]: source}, "deterministicKeys": {"source": source["id"]}, "claims": {}, "objectOrder": [source["id"]]}
    path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.delenv("AEP_STATE_ROOT", raising=False)

    assert main(["--state-file", str(path), "--output", "json", "replay", "wf-source"]) == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "REPLAY_RUNTIME_ERROR"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_cli_translates_durable_checkpoint_errors_to_json(tmp_path, capsys):
    path = tmp_path / "malformed.json"
    path.write_text("not-json", encoding="utf-8")
    assert main(["--state-file", str(path), "--output", "json", "replay", "wf-source", "--plan-only"]) == 2
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "RUNTIME_STORE_ERROR"
    assert error["message"] == "runtime store operation failed"


def test_cli_replay_redacts_sensitive_extension_fields_by_default(tmp_path, capsys):
    _, source = _store()
    source["prompt"] = "private prompt text"
    path = tmp_path / "objects.json"
    path.write_text(json.dumps({"objects": {source["id"]: source}, "deterministicKeys": {"source": source["id"]}, "claims": {}, "objectOrder": [source["id"]]}), encoding="utf-8")
    assert main(["--state-file", str(path), "--output", "json", "replay", "wf-source", "--plan-only"]) == 0
    safe = json.loads(capsys.readouterr().out)["workflowExecution"]
    assert safe["prompt"] == "[REDACTED]"
    assert main(["--state-file", str(path), "--unsafe-debug", "--output", "json", "replay", "wf-source", "--plan-only"]) == 0
    unsafe = json.loads(capsys.readouterr().out)["workflowExecution"]
    assert unsafe["prompt"] == "private prompt text"


def _context_with_artifact(store, source, task_id, context_id, task_name, *, artifact=False):
    task_ref = {"kind": "Task", "name": task_name, "version": "1.0.0"}
    store.create({"id": task_id, "kind": "TaskExecution", "workflowExecutionId": source["id"],
                  "traceId": source["traceId"], "contextPackageId": context_id, "taskRef": task_ref,
                  "provenance": {"workflowExecutionId": source["id"], "taskExecutionId": task_id,
                                 "repositoryRevision": source["repositoryRevision"],
                                 "resourceRefs": [task_ref]}},
                 deterministic_key=task_id)
    elements = [{"type": "task", "content": {"kind": "Task", "metadata": task_name,
                                             "version": "1.0.0", "spec": {}},
                 "provenance": {"workflowExecutionId": source["id"], "taskExecutionId": task_id,
                                "repositoryRevision": source["repositoryRevision"],
                                "resourceRefs": [task_ref]}}]
    if artifact:
        elements.append({"type": "artifact", "content": {"artifactType": "ISSUE_ANALYSIS",
                                                          "acceptanceCriteria": [{"id": "old-id"}]},
                         "provenance": {"workflowExecutionId": source["id"], "taskExecutionId": task_id,
                                        "repositoryRevision": source["repositoryRevision"],
                                        "resourceRefs": [task_ref],
                                        "inputArtifactRefs": [{"generatedArtifactId": "generatedartifact-old",
                                                               "contentAddress": "sha256:" + "b" * 64}]}})
    store.create({"id": context_id, "kind": "ContextPackage", "workflowExecutionId": source["id"],
                  "traceId": source["traceId"], "taskExecutionId": task_id, "taskRef": task_ref,
                  "repositoryRevision": source["repositoryRevision"], "elements": elements,
                  "provenance": {"actor": "context-builder", "workflowExecutionId": source["id"],
                                 "taskExecutionId": task_id,
                                 "repositoryRevision": source["repositoryRevision"],
                                 "resourceRefs": [task_ref]}},
                 deterministic_key=context_id)


def test_replay_reuse_rebuilds_downstream_context_embedding_upstream_agent_output():
    store = InMemoryRuntimeObjectStore()
    _, source = _store()
    source["taskExecutionIds"] = ["task-analyze", "task-plan"]
    store.create(source, deterministic_key="source")
    _context_with_artifact(store, source, "task-analyze", "context-analyze", "analyze", artifact=False)
    _context_with_artifact(store, source, "task-plan", "context-plan", "plan", artifact=True)

    replay = ExecutionReplayService(store).replay("wf-source")

    provenance = replay["replayProvenance"]
    assert provenance["contextPackages"] == "reuse"
    assert provenance["contextPolicy"] == "reuse-frontier-rebuild-downstream"
    by_id = {item["sourceContextPackageId"]: item for item in provenance["contextIdentities"]}
    assert by_id["context-analyze"]["mode"] == "reuse"
    assert by_id["context-analyze"]["reason"] == "no_upstream_agent_output"
    assert by_id["context-plan"]["mode"] == "rebuild"
    assert by_id["context-plan"]["reason"] == "upstream_agent_output"
    assert "identity" not in by_id["context-plan"]
    assert by_id["context-plan"]["sourceIdentity"].startswith("sha256:")


def test_issue_166_regression_replay_rebuilds_planning_context_for_new_analysis():
    """A replay must not combine a new analysis with the historical plan context."""

    from aep.build_implementation_plan import (
        BuildImplementationPlanContractError,
        BuildImplementationPlanTaskHandler,
    )

    store = InMemoryRuntimeObjectStore()
    _, source = _store()
    source["taskExecutionIds"] = ["task-analyze", "task-plan"]
    store.create(source, deterministic_key="source")
    _context_with_artifact(store, source, "task-analyze", "context-analyze", "analyze", artifact=False)
    _context_with_artifact(store, source, "task-plan", "context-plan", "plan", artifact=True)

    replay = ExecutionReplayService(store).replay("wf-source")
    modes = {item["sourceContextPackageId"]: item for item in replay["replayProvenance"]["contextIdentities"]}
    assert modes["context-plan"]["mode"] == "rebuild"

    class AnalysisArtifacts:
        def __init__(self, criteria):
            self._criteria = criteria

        def list_by_task_execution(self, _task_execution_id):
            return [{"id": "analysis", "artifactType": "ISSUE_ANALYSIS"}]

        def get_content(self, _artifact_id):
            return json.dumps({
                "acceptanceCriteria": self._criteria,
                "acceptanceCriterionInsertions": [
                    {"criterionId": item["id"], "requiredInsertions": []}
                    for item in self._criteria
                ],
            }).encode()

    handler = object.__new__(BuildImplementationPlanTaskHandler)
    handler._artifact_store = AnalysisArtifacts([
        {"id": "AC1", "text": "The section contains the paragraph."},
        {"id": "AC2", "text": "Only README.md is modified."},
    ])
    plan = {
        "requiredInsertions": [],
        "unsupportedAcceptanceCriteria": [],
        "acceptanceCriteriaClassifications": [
            {"criterionId": "AC1", "criterion": "The section contains the paragraph.",
             "classification": "NO_CHANGE_REQUIRED"},
            {"criterionId": "AC2", "criterion": "Only README.md is modified.",
             "classification": "NO_CHANGE_REQUIRED"},
        ],
    }
    handler._validate_acceptance_criteria_accounting(
        {"dependencyTaskExecutionIds": ["analyze"]}, plan
    )

    # The historical planning context carries the original criterion identifiers;
    # pairing it with the replay's new analysis cannot pass planning validation.
    handler._artifact_store = AnalysisArtifacts([
        {"id": "prerequisite-paragraph", "text": "The section contains the paragraph."},
        {"id": "only-readme-changes", "text": "Only README.md is modified."},
    ])
    with pytest.raises(BuildImplementationPlanContractError, match="exactly once"):
        handler._validate_acceptance_criteria_accounting(
            {"dependencyTaskExecutionIds": ["analyze"]}, plan
        )


def test_replay_rebuilds_proposal_repair_context_with_embedded_feedback():
    from aep.execution_replay import context_reuse_eligible

    store = InMemoryRuntimeObjectStore()
    _, source = _store()
    source["taskExecutionIds"] = ["task-analyze"]
    store.create(source, deterministic_key="source")
    task_ref = {"kind": "Task", "name": "analyze-issue", "version": "1.0.0"}
    store.create({"id": "task-analyze", "kind": "TaskExecution", "workflowExecutionId": source["id"],
                  "traceId": source["traceId"], "contextPackageId": "context-analyze", "taskRef": task_ref,
                  "provenance": {"workflowExecutionId": source["id"], "taskExecutionId": "task-analyze",
                                 "repositoryRevision": source["repositoryRevision"],
                                 "resourceRefs": [task_ref]}},
                 deterministic_key="task-analyze")
    context = {
        "id": "context-analyze", "kind": "ContextPackage", "workflowExecutionId": source["id"],
        "traceId": source["traceId"], "taskExecutionId": "task-analyze", "taskRef": task_ref,
        "repositoryRevision": source["repositoryRevision"],
        "elements": [
            {"type": "task", "content": {"kind": "Task", "metadata": {"name": "analyze-issue"},
                                          "spec": {}}},
            {"type": "repository",
             "content": {"proposalRepair": {
                 "findings": [{"code": "UNOWNED_CRITERION"}],
                 "priorProposal": {"acceptanceCriteria": [{"id": "AC1"}]},
             }},
             "provenance": {"workflowExecutionId": source["id"],
                            "taskExecutionId": "task-analyze",
                            "repositoryRevision": source["repositoryRevision"],
                            "resourceRefs": [task_ref]}},
        ],
        "provenance": {"actor": "context-builder", "workflowExecutionId": source["id"],
                       "taskExecutionId": "task-analyze",
                       "repositoryRevision": source["repositoryRevision"],
                       "resourceRefs": [task_ref]},
    }
    store.create(context, deterministic_key="context-analyze")

    assert context_reuse_eligible(context) is False
    replay = ExecutionReplayService(store).replay("wf-source")

    entry = next(item for item in replay["replayProvenance"]["contextIdentities"]
                 if item["sourceContextPackageId"] == "context-analyze")
    assert entry["mode"] == "rebuild"
    assert entry["reason"] == "upstream_agent_output"
