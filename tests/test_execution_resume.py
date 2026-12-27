"""Resume preserves one root/ledger while superseding selected DAG attempts."""
from concurrent.futures import ThreadPoolExecutor
import pytest

from aep.execution_resume import ExecutionResumeService, ResumeError
from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
from aep.resource_loader import ResourceCollection
from aep.runtime_store import DurableJsonRuntimeObjectStore, ImmutableRuntimeObjectError
from aep.task_execution import FailureClass
from aep.workflow_scheduler import WorkflowScheduler, TaskExecutionResult
from test_workflow_scheduler import scheduler_inputs, node, resource, FakeExecutor, TIMESTAMP, WORKFLOW_ID


def scenario(store_factory=None):
    kwargs = {"store_factory": store_factory} if store_factory else {}
    store, plan, root = scheduler_inputs([node("analyze"), node("plan", ("analyze",)),
        node("patch", ("plan",)), node("publish", ("patch",))], **kwargs)
    workspace = resource("Workspace", "local", {"repository": "example/repo"})
    workflow = resource("Workflow", "scheduler-test", {"tasks": [node("analyze"), node("plan", ("analyze",)),
        node("patch", ("plan",)), node("publish", ("patch",))]})
    resources = ResourceCollection(workspace, (workspace, workflow,
        resource("Event", "test-event", {}), *(n.task for n in plan.nodes)))
    artifacts = InMemoryGeneratedArtifactStore(runtime_store=store)
    service = ExecutionResumeService(store, resources=resources, artifact_store=artifacts,
        verify_workspace=lambda w, tasks: {"repositoryRevision": w["repositoryRevision"]})
    return store, plan, root, service


def latest(store):
    tasks = {}
    for t in store.list_by_workflow_execution(WORKFLOW_ID):
        if t["kind"] == "TaskExecution":
            tasks[t["taskRef"]["name"]] = t
    return tasks


def run(store, plan, executor, waves=4):
    scheduler = WorkflowScheduler(store, executor, clock=lambda: TIMESTAMP)
    for _ in range(waves):
        scheduler.reconcile(plan, store.get(WORKFLOW_ID))


def fail_root(store):
    return store.update_status(WORKFLOW_ID, "FAILED", expected_status="RUNNING", updated_at=TIMESTAMP,
        changes={"failure": {"class": "RECOVERABLE", "message": "worker interrupted"}})


@pytest.mark.parametrize("durable", [False, True])
def test_resume_failed_task_preserves_root_ledger_and_successful_work(tmp_path, durable):
    factory = (lambda: DurableJsonRuntimeObjectStore(tmp_path / "state.json")) if durable else None
    store, plan, root, service = scenario(factory)
    executor = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "temporary outage")]})
    run(store, plan, executor, 2)
    before_tasks = latest(store)
    budget = {"workflow": {"modelInvocations": 1, "inputTokens": 100}}
    store.update_status(WORKFLOW_ID, "RUNNING", changes={"budgetConsumption": budget})
    failed = fail_root(store)
    record = service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    assert record["priorWorkflow"] == dict(failed)
    assert store.get(WORKFLOW_ID)["budgetConsumption"] == budget
    assert store.get(WORKFLOW_ID)["id"] == root["id"]
    assert record["reusedTaskExecutionIds"] == [before_tasks["analyze"]["id"]]
    assert latest(store)["plan"]["attempt"] == 2
    assert store.get(before_tasks["plan"]["id"])["status"] == "FAILED"
    assert service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)["id"] == record["id"]
    if durable:
        store = DurableJsonRuntimeObjectStore(tmp_path / "state.json")
    run(store, plan, executor)
    assert executor.calls == [("analyze", 1), ("plan", 1), ("plan", 2), ("patch", 1), ("publish", 1)]
    assert store.get(record["id"])["status"] == "SUCCEEDED"
    assert all(t["status"] == "SUCCEEDED" for t in latest(store).values())
    assert latest(store)["patch"]["provenance"]["parentId"] == record["id"]


def test_from_boundary_supersedes_successful_descendants_without_mutating_them():
    store, plan, _, service = scenario()
    executor = FakeExecutor()
    run(store, plan, executor)
    original = latest(store)
    store.update_status(WORKFLOW_ID, "SUCCEEDED", updated_at=TIMESTAMP)
    record = service.resume(WORKFLOW_ID, from_task="plan", timestamp=TIMESTAMP)
    assert record["reusedTaskExecutionIds"] == [original["analyze"]["id"]]
    assert set(record["supersededTaskExecutionIds"]) == {original[n]["id"] for n in ("plan", "patch", "publish")}
    assert all(store.get(t["id"]) == t for t in original.values())
    run(store, plan, executor)
    assert executor.calls[-3:] == [("plan", 2), ("patch", 2), ("publish", 2)]
    assert latest(store)["patch"]["dependencyTaskExecutionIds"] == [latest(store)["plan"]["id"]]


def test_superseded_success_cannot_unblock_descendants_of_failed_new_attempt():
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor())
    store.update_status(WORKFLOW_ID, "SUCCEEDED", updated_at=TIMESTAMP)
    service.resume(WORKFLOW_ID, from_task="plan", timestamp=TIMESTAMP)
    failing = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "still unavailable")]})
    run(store, plan, failing, 3)
    assert failing.calls == [("plan", 2)]
    assert latest(store)["patch"]["status"] == latest(store)["publish"]["status"] == "PENDING"
    from aep.dogfood_runtime import _has_in_flight_tasks
    assert not _has_in_flight_tasks(tuple(latest(store).values()), max_attempts=2)


def test_dispatch_claim_cannot_use_superseded_upstream_success(tmp_path):
    store, plan, _, service = scenario(lambda: DurableJsonRuntimeObjectStore(tmp_path / "runtime.json"))
    run(store, plan, FakeExecutor())
    store.update_status(WORKFLOW_ID, "SUCCEEDED")
    service.resume(WORKFLOW_ID, from_task="plan", timestamp=TIMESTAMP)
    child = latest(store)["patch"]
    store.update_status(child["id"], "RUNNING", changes={"dispatchState": "PENDING"})
    claimed, _ = store.claim_task_dispatch(child["id"], "stale-reconciler", updated_at=TIMESTAMP)
    assert not claimed


@pytest.mark.parametrize("failure", [FailureClass.EVALUATION, FailureClass.POLICY, FailureClass.CONFIGURATION, FailureClass.PERMANENT])
def test_nonrecoverable_failures_cannot_be_bypassed_by_boundary(failure):
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor({"plan": [TaskExecutionResult.failure(failure, "denied")]}), 2)
    root = fail_root(store)
    with pytest.raises(ResumeError, match="non-recoverable"):
        service.resume(WORKFLOW_ID, from_task="analyze", timestamp=TIMESTAMP)
    assert store.get(WORKFLOW_ID) == root


def test_workspace_failure_rolls_back_request_and_root():
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor(), 1)
    root = fail_root(store)
    service.verify_workspace = lambda *_: {"repositoryRevision": "different"}
    with pytest.raises(ResumeError, match="workspace"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    assert store.get(WORKFLOW_ID) == root
    assert not [o for o in store.list_by_workflow_execution(WORKFLOW_ID) if o["kind"] == "WorkflowResume"]


def test_uncertain_running_dispatch_is_not_repeated():
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    # Simulate a persisted claimed dispatch without a terminal marker.
    from aep.task_execution import TaskExecutionLifecycle
    next_task = TaskExecutionLifecycle(store).create(execution_id="taskexecution-aabbccddeeff",
        workflow_execution_id=WORKFLOW_ID, task_ref=
        {"kind": "Task", "name": "plan", "version": "1.0.0"}, attempt=1,
        correlation={"traceId": task["traceId"], "workflowExecutionId": WORKFLOW_ID,
                     "taskExecutionId": "taskexecution-aabbccddeeff"}, timestamp=TIMESTAMP,
        provenance={"actor": "test", "repositoryRevision": "abcdef0", "resourceRefs": []},
        dependency_task_execution_ids=(task["id"],))
    store.append_task_execution_id(WORKFLOW_ID, next_task["id"])
    store.update_status(next_task["id"], "RUNNING", changes={"dispatchState": "CLAIMED", "dispatchOwnerId": "test-worker"})
    with pytest.raises(ResumeError, match="outcome is unknown"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)


def test_concurrent_duplicate_requests_create_one_resume_and_frontier(tmp_path):
    path = tmp_path / "runtime.json"
    store, plan, _, first = scenario(lambda: DurableJsonRuntimeObjectStore(path))
    run(store, plan, FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]}), 2)
    fail_root(store)
    stores = [DurableJsonRuntimeObjectStore(path) for _ in range(2)]
    def request(_):
        other = stores[_]
        service = ExecutionResumeService(other, resources=first.resources, artifact_store=first.artifacts,
                                         verify_workspace=first.verify_workspace)
        return service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(request, range(2)))
    assert ids[0] == ids[1]
    assert latest(DurableJsonRuntimeObjectStore(path))["plan"]["attempt"] == 2


def test_generic_store_update_still_cannot_reopen_terminal_objects():
    store, plan, _, _ = scenario()
    fail_root(store)
    with pytest.raises(ImmutableRuntimeObjectError):
        store.update_status(WORKFLOW_ID, "RUNNING")


def test_interrupted_pending_wave_keeps_existing_attempt_identity():
    store, plan, _, service = scenario()
    executor = FakeExecutor()
    class Interrupted(WorkflowScheduler):
        def _emit(self, *args, **kwargs):
            raise RuntimeError("worker stopped after queue commitment")
    with pytest.raises(RuntimeError, match="worker stopped"):
        Interrupted(store, executor, clock=lambda: TIMESTAMP).reconcile(plan, store.get(WORKFLOW_ID))
    queued = latest(store)["analyze"]
    assert queued["status"] == "PENDING" and not executor.calls
    record = service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    assert record["retainedTaskExecutionIds"] == [queued["id"]]
    run(store, plan, executor)
    assert latest(store)["analyze"]["id"] == queued["id"]
    assert executor.calls.count(("analyze", 1)) == 1


def test_resume_reuses_completed_external_action_without_redispatch():
    store, plan, _, service = scenario()
    executor = FakeExecutor()
    run(store, plan, executor)
    publish = latest(store)["publish"]
    store.create({"id": "toolinvocation-aabbccddeeff", "kind": "ToolInvocation", "status": "SUCCEEDED",
                  "taskExecutionId": publish["id"], "provenance": {"workflowExecutionId": WORKFLOW_ID}},
                 deterministic_key="publication")
    fail_root(store)  # The effect completed before the worker lost its root transition.
    record = service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    run(store, plan, executor)
    assert publish["id"] in record["reusedTaskExecutionIds"]
    assert executor.calls.count(("publish", 1)) == 1
    assert not record["newTaskExecutionIds"]
    with pytest.raises(ResumeError, match="another resume boundary"):
        service.resume(WORKFLOW_ID, from_task="publish", timestamp=TIMESTAMP)


@pytest.mark.parametrize("tool_status", ["SUCCEEDED", "FAILED", "RUNNING"])
def test_completed_external_action_cannot_be_invalidated(tool_status):
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor())
    publish = latest(store)["publish"]
    store.create({"id": "toolinvocation-aabbccddeeff", "kind": "ToolInvocation", "status": tool_status,
                  "taskExecutionId": publish["id"], "provenance": {"workflowExecutionId": WORKFLOW_ID}},
                 deterministic_key="publication")
    fail_root(store)
    with pytest.raises(ResumeError, match="external Tool action"):
        service.resume(WORKFLOW_ID, from_task="patch", timestamp=TIMESTAMP)


def test_terminal_dispatch_marker_is_reconciled_without_invoking_handler():
    store, plan, _, service = scenario()
    from aep.task_execution import TaskExecutionLifecycle
    task = TaskExecutionLifecycle(store).create(execution_id="taskexecution-aabbccddeeff",
        workflow_execution_id=WORKFLOW_ID, task_ref={"kind": "Task", "name": "analyze", "version": "1.0.0"},
        attempt=1, correlation={"traceId": "trace-aep-010", "workflowExecutionId": WORKFLOW_ID,
        "taskExecutionId": "taskexecution-aabbccddeeff"}, timestamp=TIMESTAMP,
        provenance={"actor": "test", "resourceRefs": [], "repositoryRevision": "abcdef0"})
    store.append_task_execution_id(WORKFLOW_ID, task["id"])
    store.update_status(task["id"], "RUNNING", updated_at=TIMESTAMP,
                       changes={"dispatchState": "CLAIMED", "dispatchOwnerId": "test-worker",
                                                         "terminalEvidence": {"status": "SUCCEEDED"}})
    store.update_status(WORKFLOW_ID, "RUNNING", changes={"resolvedTaskPlan": [
        {"taskRef": {"kind": "Task", "name": n.task_ref.name, "version": "1.0.0"},
         "dependencies": [{"kind": "Task", "name": d.name, "version": "1.0.0"} for d in n.dependencies]} for n in plan.nodes]})
    later = "2026-08-04T20:01:00Z"
    record = service.resume(WORKFLOW_ID, timestamp=later)
    assert record["reusedTaskExecutionIds"] == [task["id"]]
    assert store.get(task["id"])["completedAt"] == TIMESTAMP
    executor = FakeExecutor()
    scheduler = WorkflowScheduler(store, executor, clock=lambda: later)
    for _ in range(4):
        scheduler.reconcile(plan, store.get(WORKFLOW_ID))
    assert all(name != "analyze" for name, _ in executor.calls)


def test_artifact_digest_mismatch_blocks_reuse():
    from test_generated_artifact_store import artifact_metadata
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    metadata = artifact_metadata("generatedartifact-aabbccddeeff")
    metadata.update(taskExecutionId=task["id"], traceId=task["traceId"], repositoryRevision="abcdef0")
    metadata["provenance"].update(workflowExecutionId=WORKFLOW_ID, taskExecutionId=task["id"], repositoryRevision="abcdef0")
    service.artifacts.publish(metadata, b"original content")
    # A corrupted backing store must not become valid reuse evidence.
    service.artifacts.get_content = lambda _: b"corrupted content"
    original = fail_root(store)
    with pytest.raises(ResumeError, match="digest mismatch"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    assert store.get(WORKFLOW_ID) == original


def test_durable_artifact_validation_uses_the_fenced_resume_snapshot(tmp_path):
    from test_generated_artifact_store import artifact_metadata
    store, plan, _, service = scenario(lambda: DurableJsonRuntimeObjectStore(tmp_path / "runtime.json"))
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    metadata = artifact_metadata("generatedartifact-aabbccddeeff")
    metadata.update(taskExecutionId=task["id"], traceId=task["traceId"], repositoryRevision="abcdef0")
    metadata["provenance"].update(workflowExecutionId=WORKFLOW_ID, taskExecutionId=task["id"], repositoryRevision="abcdef0")
    service.artifacts.publish(metadata, b"original content")
    fail_root(store)
    assert service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)["reusedTaskExecutionIds"] == [task["id"]]


def test_context_identity_and_pinned_task_snapshot_are_checked():
    from aep.context_builder import ContextBuilder, _json_copy
    from test_context_builder import knowledge_provider, event
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    root = store.update_status(WORKFLOW_ID, "RUNNING", changes={"eventRef": {
        "kind": "Event", "name": "github-issue-created", "version": "1.0.0"}})
    service.resources = ResourceCollection(service.resources.workspace,
        (*service.resources.resources, resource("Event", "github-issue-created", {})))
    normalized = event()
    normalized["id"] = root["eventId"]
    package = ContextBuilder(repository_knowledge=knowledge_provider(revision=root["repositoryRevision"],
        snapshot_version=root["knowledgeGraphVersion"]), artifact_store=service.artifacts).build(
            task=plan.nodes[0].task, task_execution=task, workflow_execution=root, event=normalized,
            token_budget=10000, created_at=TIMESTAMP)
    # Simulate the handler's write-once link in persisted historical evidence.
    store._objects[task["id"]]["contextPackageId"] = package["id"]
    store.create(_json_copy(package), deterministic_key="historical-context")
    fail_root(store)
    assert service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)["contextIdentities"][task["id"]]
    store._objects[package["id"]]["repositoryRevision"] = "fedcba0"
    with pytest.raises(ResumeError, match="ContextPackage"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)


def test_approval_rejection_blocks_resume():
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    store.create({"id": "approval-aabbccddeeff", "kind": "Approval", "status": "REJECTED",
                  "taskExecutionId": task["id"], "provenance": {"workflowExecutionId": WORKFLOW_ID}}, deterministic_key="approval")
    fail_root(store)
    with pytest.raises(ResumeError, match="approval"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)


def replay_with_reused_context():
    from aep.context_builder import ContextBuilder, _json_copy
    from aep.execution_replay import ExecutionReplayService
    from test_context_builder import knowledge_provider, event
    store, plan, _, service = scenario()
    store.update_status(WORKFLOW_ID, "RUNNING", changes={"repositoryRevision": "a" * 40})
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    root = store.update_status(WORKFLOW_ID, "RUNNING", changes={"eventRef": {
        "kind": "Event", "name": "github-issue-created", "version": "1.0.0"}})
    service.resources = ResourceCollection(service.resources.workspace,
        (*service.resources.resources, resource("Event", "github-issue-created", {})))
    normalized = event()
    normalized["id"] = root["eventId"]
    package = ContextBuilder(repository_knowledge=knowledge_provider(revision=root["repositoryRevision"],
        snapshot_version=root["knowledgeGraphVersion"]), artifact_store=service.artifacts).build(
            task=plan.nodes[0].task, task_execution=task, workflow_execution=root, event=normalized,
            token_budget=10000, created_at=TIMESTAMP)
    store._objects[task["id"]]["contextPackageId"] = package["id"]
    store.create(_json_copy(package), deterministic_key="source-context")
    fail_root(store)
    replay = ExecutionReplayService(store).replay(WORKFLOW_ID, timestamp=TIMESTAMP)
    replay = store.update_status(replay["id"], "RUNNING", expected_status="PENDING", updated_at=TIMESTAMP)
    WorkflowScheduler(store, FakeExecutor(), clock=lambda: TIMESTAMP).reconcile(plan, replay)
    replay_task = next(o for o in store.list_by_workflow_execution(replay["id"]) if o["kind"] == "TaskExecution")
    store._objects[replay_task["id"]]["contextPackageId"] = package["id"]
    store.update_status(replay["id"], "FAILED", expected_status="RUNNING", updated_at=TIMESTAMP,
        changes={"failure": {"class": "RECOVERABLE", "message": "interrupted"}})
    return store, plan, service, replay, replay_task, package


@pytest.mark.parametrize("corruption", [None, "identity", "content", "missing", "unrecorded", "mode", "owner", "source-task", "source-trace", "source-event"])
def test_resume_replay_validates_source_owned_context(corruption):
    from aep.context_identity import context_identity
    store, _, service, replay, task, package = replay_with_reused_context()
    provenance = store._objects[replay["id"]]["replayProvenance"]
    if corruption == "identity":
        provenance["contextIdentities"][0]["identity"] = "sha256:" + "0" * 64
    elif corruption == "content":
        element = next(e for e in store._objects[package["id"]]["elements"] if e["type"] == "event")
        element["content"]["issue"]["title"] = "Changed historical event"
    elif corruption == "missing":
        del store._objects[package["id"]]
    elif corruption == "unrecorded":
        provenance["contextIdentities"] = []
    elif corruption == "mode":
        provenance["contextPackages"] = "rebuild"
    elif corruption == "owner":
        store._objects[package["id"]]["provenance"]["workflowExecutionId"] = replay["id"]
    elif corruption == "source-task":
        store._objects[package["taskExecutionId"]]["contextPackageId"] = "contextpackage-000000000000"
    elif corruption == "source-trace":
        store._objects[WORKFLOW_ID]["traceId"] = replay["traceId"]
    elif corruption == "source-event":
        store._objects[WORKFLOW_ID]["eventId"] = "event-00000000-0000-0000-0000-000000000000"
    before = store.get(replay["id"])
    if corruption:
        with pytest.raises(ResumeError, match="ContextPackage"):
            service.resume(replay["id"], timestamp=TIMESTAMP)
        assert store.get(replay["id"]) == before
    else:
        record = service.resume(replay["id"], timestamp=TIMESTAMP)
        assert record["reusedTaskExecutionIds"] == [task["id"]]
        assert record["contextIdentities"][task["id"]] == context_identity(package)
        assert store.get(package["id"])["provenance"]["workflowExecutionId"] == WORKFLOW_ID


def test_runner_resume_recovers_event_from_source_owned_replay_context(tmp_path, monkeypatch):
    from threading import RLock
    from types import SimpleNamespace
    import aep.dogfood_runtime as runtime
    store, _, service, replay, task, package = replay_with_reused_context()
    runner = runtime.DogfoodWorkflowRunner.__new__(runtime.DogfoodWorkflowRunner)
    runner._resource_lock, runner._store = RLock(), store
    runner._resources, runner._artifacts, runner._model = service.resources, service.artifacts, object()
    runner._environment = {"AEP_REPOSITORY_OWNER": "aep", "AEP_REPOSITORY_NAME": "example", "AEP_REPOSITORY_DEFAULT_BRANCH": "main"}
    checkout = SimpleNamespace(workspace_path=tmp_path, branch="aep/execution/test")
    runner._checkout_manager = lambda: SimpleNamespace(provision_orchestration=lambda request: (checkout, None))
    runner._evaluation_checkout = lambda _: tmp_path
    monkeypatch.setattr(runtime, "ResourceLoader", lambda *args, **kwargs: SimpleNamespace(load=lambda: service.resources))
    monkeypatch.setattr(runtime, "_verify_resume_worktree", lambda *args: None)
    requests = []
    runner.run = lambda request: requests.append(request) or replay["id"]
    assert runner.resume(replay["id"]) == replay["id"]
    assert requests[0]["event"]["id"] == replay["eventId"]
    assert requests[0]["isReplay"] and not requests[0]["publicationEnabled"]
    record = store.get(store.get(replay["id"])["activeResumeId"])
    assert record["reusedTaskExecutionIds"] == [task["id"]]


def test_resume_checkpoint_rollback_restores_prior_root_and_attempts(monkeypatch):
    from aep.runtime_store import InMemoryRuntimeObjectStore
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]}), 2)
    original = fail_root(store)
    old_tasks = latest(store)
    def fail(*_args, **_kwargs):
        raise RuntimeError("injected persistence failure")
    monkeypatch.setattr(InMemoryRuntimeObjectStore, "append_event", fail)
    with pytest.raises(RuntimeError, match="injected"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    assert store.get(WORKFLOW_ID) == original
    assert latest(store) == old_tasks


def test_resume_cannot_reset_an_exhausted_model_ledger():
    from aep.execution_budgets import TaskBudget, resolve_execution_budget, ExecutionBudgetExceeded
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]}), 2)
    store.update_status(WORKFLOW_ID, "RUNNING", changes={"budgetConsumption": {
        "workflow": {"modelInvocations": 1, "inputTokens": 10}}})
    fail_root(store)
    service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    resumed = latest(store)["plan"]
    budget = TaskBudget(store=store, workflow_execution_id=WORKFLOW_ID, task_execution_id=resumed["id"],
        task_key="Task|plan|1.0.0", agent_key="Agent|test|1.0.0", provider="fixture", model="fixture",
        resolved=resolve_execution_budget(workflow_budget={"maxModelInvocations": 1}))
    store.update_status(resumed["id"], "RUNNING")
    with pytest.raises(ExecutionBudgetExceeded):
        budget.preflight(estimated_input_tokens=1, configured_output_token_limit=1, timestamp=TIMESTAMP)


def test_cli_resume_dispatches_and_exposes_attempt_history(tmp_path, monkeypatch, capsys):
    import json
    from aep.inspection_cli import main
    path = tmp_path / "objects.json"
    store, plan, _, service = scenario(lambda: DurableJsonRuntimeObjectStore(path))
    executor = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]})
    run(store, plan, executor, 2)
    fail_root(store)
    class Runner:
        def __init__(self, env, *, state_file):
            assert state_file == path
        def resume(self, execution_id, *, from_task):
            assert execution_id == WORKFLOW_ID and from_task == "plan"
            service.resume(execution_id, from_task=from_task, timestamp=TIMESTAMP)
            run(store, plan, executor)
            store.update_status(execution_id, "SUCCEEDED", updated_at=TIMESTAMP)
            return execution_id
    monkeypatch.setattr("aep.dogfood_runtime.DogfoodWorkflowRunner", Runner)
    assert main(["--state-file", str(path), "--output", "json", "resume", WORKFLOW_ID, "--from", "plan"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["workflowExecution"]["status"] == "SUCCEEDED"
    assert report["resumeHistory"][0]["fromTask"] == "plan"
    assert main(["--state-file", str(path), "executions", "show", WORKFLOW_ID]) == 0
    assert "Resume: workflowresume-" in capsys.readouterr().out


@pytest.mark.parametrize("is_replay", [False, True])
def test_runner_resume_restores_pinned_resources_and_calls_normal_reconciliation(tmp_path, monkeypatch, is_replay):
    from threading import RLock
    from types import SimpleNamespace
    import aep.dogfood_runtime as runtime
    store, plan, _, service = scenario()
    store.update_status(WORKFLOW_ID, "RUNNING", changes={"repositoryRevision": "a" * 40})
    executor = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]})
    run(store, plan, executor, 2)
    fail_root(store)
    runner = runtime.DogfoodWorkflowRunner.__new__(runtime.DogfoodWorkflowRunner)
    runner._resource_lock, runner._store = RLock(), store
    runner._resources, runner._artifacts, runner._model = service.resources, service.artifacts, object()
    runner._environment = {"AEP_REPOSITORY_OWNER": "example", "AEP_REPOSITORY_NAME": "repo", "AEP_REPOSITORY_DEFAULT_BRANCH": "main"}
    checkout = SimpleNamespace(workspace_path=tmp_path, branch="aep/execution/test")
    runner._checkout_manager = lambda: SimpleNamespace(provision_orchestration=lambda request: (checkout, None))
    runner._evaluation_checkout = lambda _: tmp_path
    pinned = ResourceCollection(service.resources.workspace, service.resources.resources)
    if is_replay:
        from copy import deepcopy
        from dataclasses import replace
        from aep.resource_loader import ResourceRef
        old_kb = resource("KnowledgeBase", "knowledge", {"sources": [{"type": "docs", "path": "docs/"}]})
        dependency = resource("Policy", "override-policy", {})
        new_data = deepcopy(old_kb.data)
        new_data["metadata"]["version"] = "2.0.0"
        new_data["spec"]["policyRefs"] = [{"kind": "Policy", "name": dependency.name, "version": dependency.version}]
        new_kb = replace(old_kb, ref=ResourceRef("KnowledgeBase", "knowledge", "2.0.0"), data=new_data,
                         references=(dependency.ref,))
        historical = []
        for item in pinned.resources:
            if item.kind == "Task" and item.name == "analyze":
                data = deepcopy(item.data)
                data["spec"]["knowledgeBases"] = [{"kind": "KnowledgeBase", "name": "knowledge", "version": "1.0.0"}]
                item = replace(item, data=data, references=(old_kb.ref,))
            historical.append(item)
        pinned = ResourceCollection(pinned.workspace, (*historical, old_kb))
        runner._resources = ResourceCollection(service.resources.workspace, (*service.resources.resources, new_kb, dependency))
        root = store.get(WORKFLOW_ID)
        store._objects[WORKFLOW_ID].update(sourceExecutionId="workflowexecution-000000000001", replayProvenance={
            "overrides": [{"kind": "KnowledgeBase", "name": "knowledge", "version": "2.0.0"}],
            "inheritedResourceRefs": [{"kind": "KnowledgeBase", "name": "knowledge", "version": "1.0.0"}],
            "resourceRefs": [{"kind": "KnowledgeBase", "name": "knowledge", "version": "2.0.0"}],
            "publicationMode": "disabled"})
        store._objects[WORKFLOW_ID]["provenance"]["resourceRefs"] = [*root["provenance"]["resourceRefs"],
            {"kind": "KnowledgeBase", "name": "knowledge", "version": "2.0.0"}]
    original_resources = runner._resources
    monkeypatch.setattr(runtime, "ResourceLoader", lambda *args, **kwargs: SimpleNamespace(load=lambda: pinned))
    monkeypatch.setattr(runtime, "_historical_replay_inputs", lambda source, related: (
        {"id": source["eventId"], "repository": {"full_name": "example/repo"}}, {}))
    verified = []
    monkeypatch.setattr(runtime, "_verify_resume_worktree", lambda *args: verified.append(args[0]))
    def reconcile(request):
        if is_replay:
            task = runner._resources.get(ResourceRef("Task", "analyze", "1.0.0"))
            assert task.data["spec"]["knowledgeBases"][0]["version"] == "2.0.0"
            assert runner._resources.get(dependency.ref) == dependency
        else:
            assert runner._resources is pinned
        assert request["isResume"] and request["publicationEnabled"] == (not is_replay) and request["isReplay"] == is_replay
        assert request["workflowExecutionId"] == WORKFLOW_ID
        run(store, plan, executor)
        return WORKFLOW_ID
    runner.run = reconcile
    assert runner.resume(WORKFLOW_ID) == WORKFLOW_ID
    assert verified == [tmp_path]
    assert runner._resources is original_resources
    assert executor.calls[-3:] == [("plan", 2), ("patch", 1), ("publish", 1)]


def test_original_worktree_changes_must_match_successful_patch(tmp_path):
    from types import SimpleNamespace
    from aep.dogfood_runtime import _verify_resume_worktree
    from test_semantic_index import git, write, commit
    git(tmp_path, "init", "-q")
    write(tmp_path, "README.md", "Before\n")
    revision = commit(tmp_path)
    workflow = {"repositoryRevision": revision}
    task = {"id": "patch-task", "status": "SUCCEEDED"}
    class Store:
        def list_by_task_execution(self, _):
            return [{"id": "patch-artifact", "kind": "GeneratedArtifact", "artifactType": "PATCH"}]
    _verify_resume_worktree(tmp_path, workflow, (), Store(), None)
    write(tmp_path, "README.md", "After\n")
    with pytest.raises(ResumeError, match="verified successful patch"):
        _verify_resume_worktree(tmp_path, workflow, (), Store(), None)
    import subprocess
    patch = subprocess.run(["git", "-C", str(tmp_path), "diff", "--binary", revision, "--"],
                           capture_output=True, check=True).stdout
    artifacts = SimpleNamespace(get_content=lambda _: patch)
    _verify_resume_worktree(tmp_path, workflow, (task,), Store(), artifacts)
    write(tmp_path, "unexpected.txt", "unapproved change\n")
    with pytest.raises(ResumeError, match="verified successful patch"):
        _verify_resume_worktree(tmp_path, workflow, (task,), Store(), artifacts)


def test_mixed_addition_patch_has_same_identity_before_and_after_commit(tmp_path):
    import os
    import subprocess
    from types import SimpleNamespace
    from aep.dogfood_runtime import _verify_resume_worktree
    from test_semantic_index import git, write, commit
    git(tmp_path, "init", "-q")
    write(tmp_path, "z.txt", "Before\n")
    base = commit(tmp_path)
    write(tmp_path, "z.txt", "After\n")
    write(tmp_path, "a.txt", "New file\n")
    tracked = subprocess.run(["git", "-C", str(tmp_path), "diff", "--binary", base, "--"], capture_output=True, check=True).stdout
    added = subprocess.run(["git", "-C", str(tmp_path), "diff", "--no-index", "--binary", "--", os.devnull, "a.txt"],
                           cwd=tmp_path, capture_output=True).stdout
    expected = tracked + added
    task = {"id": "patch-task", "status": "SUCCEEDED"}
    store = SimpleNamespace(list_by_task_execution=lambda _: [{"kind": "GeneratedArtifact", "artifactType": "PATCH", "id": "patch"}])
    artifacts = SimpleNamespace(get_content=lambda _: expected)
    _verify_resume_worktree(tmp_path, {"repositoryRevision": base}, (task,), store, artifacts)
    git(tmp_path, "add", ".")
    _verify_resume_worktree(tmp_path, {"repositoryRevision": base}, (task,), store, artifacts)
    commit(tmp_path)
    _verify_resume_worktree(tmp_path, {"repositoryRevision": base}, (task,), store, artifacts)
    write(tmp_path, "a.txt", "Unexpected edit\n")
    with pytest.raises(ResumeError, match="verified successful patch"):
        _verify_resume_worktree(tmp_path, {"repositoryRevision": base}, (task,), store, artifacts)


@pytest.mark.parametrize("status", ["FAILED", "SUCCEEDED"])
def test_each_resume_retains_distinct_idempotent_terminal_events(status, monkeypatch):
    import aep.dogfood_runtime as runtime
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor())
    runner = runtime.DogfoodWorkflowRunner.__new__(runtime.DogfoodWorkflowRunner)
    runner._store = store
    monkeypatch.setattr(runtime, "_timestamp", lambda: TIMESTAMP)
    changes = {"failure": {"class": "RECOVERABLE", "message": "interrupted"}} if status == "FAILED" else {}
    runner._commit_workflow_transition(store.get(WORKFLOW_ID), status, expected_status="RUNNING",
        event_type="WorkflowExecutionFailed" if status == "FAILED" else "WorkflowExecutionCompleted", changes=changes)
    first = next(o for o in store.list_by_workflow_execution(WORKFLOW_ID) if o.get("eventType") ==
                 ("WorkflowExecutionFailed" if status == "FAILED" else "WorkflowExecutionCompleted"))
    record = service.resume(WORKFLOW_ID, from_task="plan", timestamp=TIMESTAMP)
    executor = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]}) if status == "FAILED" else FakeExecutor()
    run(store, plan, executor)
    second = runner._commit_workflow_transition(store.get(WORKFLOW_ID), status, expected_status="RUNNING",
        event_type=first["eventType"], changes=changes)
    events = [o for o in store.list_by_workflow_execution(WORKFLOW_ID) if o.get("eventType") == first["eventType"]]
    assert len(events) == 2 and events[0] == first
    assert events[1]["payload"]["resumeId"] == record["id"]
    duplicate = runtime._workflow_lifecycle_event(second, event_type=first["eventType"], sequence=101,
                                                emitted_at=TIMESTAMP, status=status, failure=changes.get("failure"))
    assert store.append_event(duplicate)["id"] == events[1]["id"]


@pytest.mark.parametrize("approval_status,blocked", [("APPROVED", False), ("PENDING", True), ("EXPIRED", True), ("REJECTED", True)])
def test_resume_distinguishes_request_deadline_from_granted_approval(approval_status, blocked):
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor(), 1)
    task = latest(store)["analyze"]
    store.create({"id": "approval-aaaabbbbcccc", "kind": "Approval", "status": approval_status,
                  "taskExecutionId": task["id"], "expiresAt": "2026-08-04T19:59:00Z",
                  "provenance": {"workflowExecutionId": WORKFLOW_ID}}, deterministic_key="deadline-approval")
    fail_root(store)
    if blocked:
        with pytest.raises(ResumeError, match="approval"):
            service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)
    else:
        assert service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)["reusedTaskExecutionIds"] == [task["id"]]


def add_tools(service, *tools):
    extra = tuple(resource("Tool", name, {"capabilities": [capability]}) for name, capability in tools)
    service.resources = ResourceCollection(
        service.resources.workspace, (*service.resources.resources, *extra)
    )


def test_resume_redispatches_failed_side_effect_free_docker_invocation():
    store, plan, _, service = scenario()
    executor = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "validation unavailable")]})
    run(store, plan, executor, 2)
    failed = latest(store)["plan"]
    add_tools(service, ("docker-validation", "docker.run"))
    store.create({
        "id": "toolinvocation-aabbccddeeff", "kind": "ToolInvocation", "status": "FAILED",
        "taskExecutionId": failed["id"], "toolRef": {"kind": "Tool", "name": "docker-validation", "version": "1.0.0"},
        "capabilities": ["docker.run"], "sideEffectClass": "LOCAL_IDEMPOTENT",
        "mutationState": "NOT_ATTEMPTED",
        "provenance": {"workflowExecutionId": WORKFLOW_ID},
    }, deterministic_key="docker-invocation")
    budget = {"workflow": {"modelInvocations": 1, "inputTokens": 100}}
    store.update_status(WORKFLOW_ID, "RUNNING", changes={"budgetConsumption": budget})
    fail_root(store)

    record = service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)

    assert record["reusedTaskExecutionIds"] == [latest(store)["analyze"]["id"]]
    assert record["supersededTaskExecutionIds"] == [failed["id"]]
    new_plan = latest(store)["plan"]
    assert new_plan["attempt"] == 2
    assert new_plan["status"] == "PENDING"
    assert new_plan["provenance"]["parentId"] == failed["id"]
    assert store.get(WORKFLOW_ID)["budgetConsumption"] == budget
    assert store.get(failed["id"])["status"] == "FAILED"
    run(store, plan, executor)
    assert latest(store)["plan"]["status"] == "SUCCEEDED"


def test_resume_allows_completed_local_idempotent_tool_invocation():
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor())
    store.update_status(WORKFLOW_ID, "SUCCEEDED", updated_at=TIMESTAMP)
    task = latest(store)["plan"]
    add_tools(service, ("filesystem", "filesystem.write"))
    store.create({
        "id": "toolinvocation-aabbccddeeff", "kind": "ToolInvocation", "status": "SUCCEEDED",
        "taskExecutionId": task["id"], "toolRef": {"kind": "Tool", "name": "filesystem", "version": "1.0.0"},
        "capabilities": ["filesystem.write"], "sideEffectClass": "LOCAL_IDEMPOTENT",
        "mutationState": "CONFIRMED",
        "provenance": {"workflowExecutionId": WORKFLOW_ID},
    }, deterministic_key="filesystem-invocation")

    prior_plan = latest(store)["plan"]
    record = service.resume(WORKFLOW_ID, from_task="plan", timestamp=TIMESTAMP)

    assert prior_plan["id"] in record["supersededTaskExecutionIds"]
    assert latest(store)["plan"]["attempt"] == 2


@pytest.mark.parametrize(
    ("tool_name", "capability", "state"),
    [
        ("git", "git.push", "CONFIRMED"),
        ("git", "git.push", "UNKNOWN"),
        ("github", "github.create_pr", "CONFIRMED"),
        ("github", "github.create_pr", "UNKNOWN"),
    ],
)
def test_resume_refuses_confirmed_or_unknown_external_mutations(tool_name, capability, state):
    store, plan, _, service = scenario()
    executor = FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]})
    run(store, plan, executor, 2)
    failed = latest(store)["plan"]
    add_tools(service, (tool_name, capability))
    store.create({
        "id": "toolinvocation-aabbccddeeff", "kind": "ToolInvocation", "status": "FAILED",
        "taskExecutionId": failed["id"], "toolRef": {"kind": "Tool", "name": tool_name, "version": "1.0.0"},
        "capabilities": [capability], "sideEffectClass": "EXTERNAL_MUTATION",
        "mutationState": state,
        "provenance": {"workflowExecutionId": WORKFLOW_ID},
    }, deterministic_key="external-invocation")
    fail_root(store)

    with pytest.raises(ResumeError, match="external Tool action"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)


def test_resume_refuses_legacy_invocation_without_mutation_state():
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor({"plan": [TaskExecutionResult.failure(FailureClass.RECOVERABLE, "outage")]}), 2)
    failed = latest(store)["plan"]
    add_tools(service, ("docker-validation", "docker.run"))
    store.create({
        "id": "toolinvocation-aabbccddeeff", "kind": "ToolInvocation", "status": "FAILED",
        "taskExecutionId": failed["id"], "toolRef": {"kind": "Tool", "name": "docker-validation", "version": "1.0.0"},
        "capabilities": ["docker.run"], "sideEffectClass": "LOCAL_IDEMPOTENT",
        "provenance": {"workflowExecutionId": WORKFLOW_ID},
    }, deterministic_key="legacy-invocation")
    fail_root(store)

    with pytest.raises(ResumeError, match="external Tool action"):
        service.resume(WORKFLOW_ID, timestamp=TIMESTAMP)


def test_resume_refuses_pull_request_description_artifact():
    from test_generated_artifact_store import artifact_metadata
    store, plan, _, service = scenario()
    run(store, plan, FakeExecutor())
    store.update_status(WORKFLOW_ID, "SUCCEEDED", updated_at=TIMESTAMP)
    task = latest(store)["publish"]
    metadata = artifact_metadata("generatedartifact-aabbccddeeff", artifact_type="PULL_REQUEST_DESCRIPTION")
    metadata.update(taskExecutionId=task["id"], traceId=task["traceId"], repositoryRevision="abcdef0")
    metadata["provenance"].update(workflowExecutionId=WORKFLOW_ID, taskExecutionId=task["id"], repositoryRevision="abcdef0")
    service.artifacts.publish(metadata, b"pull request")

    with pytest.raises(ResumeError, match="external Tool action"):
        service.resume(WORKFLOW_ID, from_task="publish", timestamp=TIMESTAMP)
