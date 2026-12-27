from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import errno
from pathlib import Path
from threading import Event

import pytest

from aep.approval import ApprovalGate
import aep.runtime_store as runtime_store_module
from aep.resource_loader import Resource, ResourceCollection, ResourceRef
from aep.runtime_store import (
    DurableJsonRuntimeObjectStore,
    InMemoryRuntimeObjectStore,
    RuntimeStoreError,
)
from aep.task_dag import resolve_task_dag
from aep.task_dag import TaskDagPlan
from aep.task_execution import FailureClass
from aep.workflow_execution import _runtime_validator
from aep.workflow_scheduler import TaskExecutionResult, WorkflowScheduler
from aep.workflow_scheduler import _retry_is_ready
from aep.workflow_scheduler import InvalidSchedulerInputError


TIMESTAMP = "2026-08-04T20:00:00Z"
WORKFLOW_ID = "workflowexecution-010000000001"
TRACE_ID = "trace-aep-010"


class FakeExecutor:
    def __init__(
        self,
        outcomes: dict[str, list[TaskExecutionResult]] | None = None,
        on_execute: Callable[[str], None] | None = None,
    ) -> None:
        self.outcomes = outcomes or {}
        self.on_execute = on_execute
        self.calls: list[tuple[str, int]] = []

    def execute(self, task, task_execution):
        name = task.name
        self.calls.append((name, task_execution["attempt"]))
        if self.on_execute is not None:
            self.on_execute(name)
        configured = self.outcomes.get(name, [])
        if configured:
            return configured.pop(0)
        return TaskExecutionResult.success()


def test_parallel_ready_tasks_are_created_before_fake_execution() -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze"), node("inventory"), node("plan", ("analyze", "inventory"))]
    )

    def assert_parallel_attempts_exist(_: str) -> None:
        tasks = task_executions(store)
        assert {task["taskRef"]["name"] for task in tasks} == {
            "analyze",
            "inventory",
        }

    executor = FakeExecutor(on_execute=assert_parallel_attempts_exist)
    result = scheduler(store, executor).reconcile(plan, execution)

    assert [task["taskRef"]["name"] for task in result.task_executions] == [
        "analyze",
        "inventory",
    ]
    assert [task["status"] for task in result.task_executions] == [
        "SUCCEEDED",
        "SUCCEEDED",
    ]
    assert executor.calls == [("analyze", 1), ("inventory", 1)]
    assert all(
        task["provenance"]["repositoryRevision"] == execution["repositoryRevision"]
        and task["provenance"]["knowledgeGraphVersion"]
        == execution["knowledgeGraphVersion"]
        for task in result.task_executions
    )


def test_dependent_waits_for_success_and_records_dependency_attempts() -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze"), node("plan", ("analyze",))]
    )
    executor = FakeExecutor()
    runtime = scheduler(store, executor)

    first = runtime.reconcile(plan, execution)
    assert [task["taskRef"]["name"] for task in first.task_executions] == [
        "analyze"
    ]

    second = runtime.reconcile(plan, execution)
    assert [task["taskRef"]["name"] for task in second.task_executions] == ["plan"]
    assert second.task_executions[0]["dependencyTaskExecutionIds"] == [
        first.task_executions[0]["id"]
    ]
    assert executor.calls == [("analyze", 1), ("plan", 1)]


def test_approval_wait_survives_restart_and_resumes_once_after_approval() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    digest = "sha256:" + "a" * 64

    class ApprovalExecutor:
        calls = 0

        def execute(self, task, task_execution):
            self.calls += 1
            if self.calls > 1:
                return TaskExecutionResult.success()
            decision = {
                "apiVersion": "aep.dev/v1alpha1", "kind": "PolicyDecision",
                "id": "policydecision-approval-test", "traceId": TRACE_ID,
                "createdAt": TIMESTAMP, "updatedAt": TIMESTAMP,
                "provenance": {"actor": "policy-engine", "workflowExecutionId": WORKFLOW_ID,
                               "taskExecutionId": task_execution["id"], "repositoryRevision": "abcdef0"},
                "taskExecutionId": task_execution["id"], "policyRefs": [{"kind": "Policy", "name": "review", "version": "1.0.0"}],
                "action": "github.create_pr", "decision": "REQUIRE_APPROVAL", "repositoryRevision": "abcdef0",
            }
            store.create(decision, deterministic_key="policy-decision-approval-test")
            return TaskExecutionResult.awaiting_approval({
                "approvalId": "approval-scheduler-test", "policyDecisionId": decision["id"],
                "requester": "scheduler-test", "digest": digest,
                "authorizedReviewers": ("alice",),
                "target": {"repository": "example/repo", "branch": "main"},
                "artifactDigests": {"patch": digest},
            })

    executor = ApprovalExecutor()
    first = scheduler(store, executor).reconcile(plan, execution)
    task = first.task_executions[0]
    assert task["status"] == "AWAITING_APPROVAL", task.get("failure")
    assert store.get("approval-scheduler-test")["target"]["repository"] == "example/repo"

    restarted = scheduler(store, executor)
    assert restarted.reconcile(plan, execution).task_executions == ()
    ApprovalGate(store).decide(
        "approval-scheduler-test", actor="alice", decision="APPROVED",
        timestamp=TIMESTAMP, reason="Reviewed", current_digest=digest,
    )
    resumed = restarted.reconcile(plan, execution)
    assert resumed.task_executions[0]["status"] == "SUCCEEDED"
    assert executor.calls == 2


def test_later_gate_replaces_current_approval_binding() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64

    class TwoGateExecutor:
        calls = 0

        def execute(self, task, task_execution):
            self.calls += 1
            if self.calls == 3:
                return TaskExecutionResult.success()
            suffix = "a" if self.calls == 1 else "b"
            decision_id = f"policydecision-gate-{suffix}"
            policy = {
                "apiVersion": "aep.dev/v1alpha1", "kind": "PolicyDecision",
                "id": decision_id, "traceId": TRACE_ID,
                "createdAt": TIMESTAMP, "updatedAt": TIMESTAMP,
                "provenance": {"actor": "policy-engine", "workflowExecutionId": WORKFLOW_ID,
                               "taskExecutionId": task_execution["id"], "repositoryRevision": "abcdef0"},
                "taskExecutionId": task_execution["id"], "policyRefs": [{"kind": "Policy", "name": "review", "version": "1.0.0"}],
                "action": f"capability.{suffix}", "decision": "REQUIRE_APPROVAL", "repositoryRevision": "abcdef0",
            }
            store.create(policy, deterministic_key=decision_id)
            return TaskExecutionResult.awaiting_approval({
                "approvalId": f"approval-gate-{suffix}", "policyDecisionId": decision_id,
                "requester": "scheduler-test", "digest": digest_a if suffix == "a" else digest_b,
                "authorizedReviewers": ("alice",), "target": {"action": suffix},
                "artifactDigests": {"patch": digest_a if suffix == "a" else digest_b},
            })

    executor = TwoGateExecutor()
    runtime = scheduler(store, executor)
    first = runtime.reconcile(plan, execution).task_executions[0]
    assert first["approvalId"] == "approval-gate-a"
    ApprovalGate(store).decide(
        "approval-gate-a", actor="alice", decision="APPROVED", timestamp=TIMESTAMP,
        reason="First gate", current_digest=digest_a,
    )
    second = runtime.reconcile(plan, execution).task_executions[0]
    assert second["status"] == "AWAITING_APPROVAL"
    assert second["approvalId"] == "approval-gate-b"
    ApprovalGate(store).decide(
        "approval-gate-b", actor="alice", decision="APPROVED", timestamp=TIMESTAMP,
        reason="Second gate", current_digest=digest_b,
    )
    third = runtime.reconcile(plan, execution).task_executions[0]
    assert third["status"] == "SUCCEEDED"
    assert executor.calls == 3


def test_wait_intent_recovers_if_approval_persistence_fails(monkeypatch) -> None:
    from aep.approval import ApprovalGate

    store, plan, execution = scheduler_inputs([node("analyze")])
    digest = "sha256:" + "c" * 64

    class OneWaitExecutor:
        calls = 0

        def execute(self, task, task_execution):
            self.calls += 1
            if self.calls > 1:
                return TaskExecutionResult.success()
            policy = {
                "apiVersion": "aep.dev/v1alpha1", "kind": "PolicyDecision",
                "id": "policydecision-recover-request", "traceId": TRACE_ID,
                "createdAt": TIMESTAMP, "updatedAt": TIMESTAMP,
                "provenance": {"actor": "policy-engine", "workflowExecutionId": WORKFLOW_ID,
                               "taskExecutionId": task_execution["id"], "repositoryRevision": "abcdef0"},
                "taskExecutionId": task_execution["id"], "policyRefs": [{"kind": "Policy", "name": "review", "version": "1.0.0"}],
                "action": "github.create_pr", "decision": "REQUIRE_APPROVAL", "repositoryRevision": "abcdef0",
            }
            store.create(policy, deterministic_key=policy["id"])
            return TaskExecutionResult.awaiting_approval({
                "approvalId": "approval-recover-request", "policyDecisionId": policy["id"],
                "requester": "scheduler-test", "digest": digest,
                "authorizedReviewers": ("alice",),
            })

    original_request = ApprovalGate.request
    monkeypatch.setattr(ApprovalGate, "request", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("simulated persistence interruption")))
    executor = OneWaitExecutor()
    runtime = scheduler(store, executor)
    with pytest.raises(OSError, match="simulated"):
        runtime.reconcile(plan, execution)
    task = task_executions(store)[0]
    assert task["status"] == "AWAITING_APPROVAL"
    assert task["pendingApprovalRequest"]["approvalId"] == "approval-recover-request"
    assert store.get("approval-recover-request") is None

    monkeypatch.setattr(ApprovalGate, "request", original_request)
    restarted = scheduler(store, executor)
    assert restarted.reconcile(plan, execution).task_executions == ()
    assert store.get("approval-recover-request")["status"] == "PENDING"


def test_rejected_approval_fails_waiting_task_without_reexecution() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    digest = "sha256:" + "d" * 64

    class RejectableExecutor:
        calls = 0

        def execute(self, task, task_execution):
            self.calls += 1
            policy = {
                "apiVersion": "aep.dev/v1alpha1", "kind": "PolicyDecision",
                "id": "policydecision-rejected-wait", "traceId": TRACE_ID,
                "createdAt": TIMESTAMP, "updatedAt": TIMESTAMP,
                "provenance": {"actor": "policy-engine", "workflowExecutionId": WORKFLOW_ID,
                               "taskExecutionId": task_execution["id"], "repositoryRevision": "abcdef0"},
                "taskExecutionId": task_execution["id"], "policyRefs": [{"kind": "Policy", "name": "review", "version": "1.0.0"}],
                "action": "github.create_pr", "decision": "REQUIRE_APPROVAL", "repositoryRevision": "abcdef0",
            }
            store.create(policy, deterministic_key=policy["id"])
            return TaskExecutionResult.awaiting_approval({
                "approvalId": "approval-rejected-wait", "policyDecisionId": policy["id"],
                "requester": "scheduler-test", "digest": digest,
                "authorizedReviewers": ("alice",),
            })

    executor = RejectableExecutor()
    runtime = scheduler(store, executor)
    runtime.reconcile(plan, execution)
    ApprovalGate(store).decide(
        "approval-rejected-wait", actor="alice", decision="REJECTED",
        timestamp=TIMESTAMP, reason="Changes requested", current_digest=digest,
    )

    runtime.reconcile(plan, execution)
    failed = task_executions(store)[0]

    assert failed["status"] == "FAILED"
    assert failed["failure"]["class"] == "POLICY"
    assert executor.calls == 1


def test_recoverable_failure_retries_with_next_attempt_number() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = FakeExecutor(
        {
            "analyze": [
                TaskExecutionResult.failure(
                    FailureClass.RECOVERABLE, "temporary model timeout"
                ),
                TaskExecutionResult.success(),
            ]
        }
    )
    runtime = scheduler(store, executor, max_attempts=2)

    first = runtime.reconcile(plan, execution)
    retry = runtime.reconcile(plan, execution)

    assert first.task_executions[0]["attempt"] == 1
    assert first.task_executions[0]["status"] == "FAILED"
    assert retry.task_executions[0]["attempt"] == 2
    assert retry.task_executions[0]["status"] == "SUCCEEDED"
    assert retry.task_executions[0]["provenance"]["parentId"] == first.task_executions[0]["id"]
    assert executor.calls == [("analyze", 1), ("analyze", 2)]


def test_permanent_failure_blocks_dependents_and_does_not_retry() -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze"), node("plan", ("analyze",))]
    )
    executor = FakeExecutor(
        {
            "analyze": [
                TaskExecutionResult.failure(
                    FailureClass.PERMANENT, "unsupported task"
                )
            ]
        }
    )
    runtime = scheduler(store, executor, max_attempts=3)

    runtime.reconcile(plan, execution)
    blocked = runtime.reconcile(plan, execution)

    assert blocked.task_executions == ()
    assert executor.calls == [("analyze", 1)]
    assert {task["taskRef"]["name"] for task in task_executions(store)} == {
        "analyze"
    }


def test_configuration_failure_spends_no_automatic_retry() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = FakeExecutor(
        {
            "analyze": [
                TaskExecutionResult.failure(
                    FailureClass.CONFIGURATION, "DOCKER_IMAGE_UNAVAILABLE"
                )
            ]
        }
    )
    runtime = scheduler(store, executor, max_attempts=3)

    failed = runtime.reconcile(plan, execution)
    repeated = runtime.reconcile(plan, execution)

    assert failed.task_executions[0]["failure"]["class"] == "CONFIGURATION"
    assert failed.task_executions[0]["failure"]["retryable"] is False
    assert repeated.task_executions == ()
    assert executor.calls == [("analyze", 1)]


def test_reconciliation_rejects_a_plan_that_differs_from_persisted_evidence() -> None:
    store, plan, execution = scheduler_inputs([node("analyze"), node("publish", ("analyze",))])
    runtime = scheduler(store, FakeExecutor())
    runtime.reconcile(plan, execution)
    stale_plan = TaskDagPlan(
        workflow_ref=plan.workflow_ref, nodes=plan.nodes[:1], ready_groups=((plan.nodes[0].task_ref,),)
    )

    with pytest.raises(InvalidSchedulerInputError, match="resolved task plan"):
        runtime.reconcile(stale_plan, execution)

    assert [entry["taskRef"]["name"] for entry in store.get(WORKFLOW_ID)["resolvedTaskPlan"]] == ["analyze", "publish"]
    with pytest.raises(ValueError, match="resolvedTaskPlan"):
        store.update_status(
            WORKFLOW_ID, "RUNNING", expected_status="RUNNING", updated_at=TIMESTAMP,
            changes={"resolvedTaskPlan": []},
        )


def test_failure_persists_safe_structured_details() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    details = {
        "reason": "SIZE_LIMIT_EXCEEDED", "path": "docs/task.md",
        "blobSize": 300_000, "appliedTrustedCeiling": 262_144,
        "evaluationComplete": False,
    }
    executor = FakeExecutor({"analyze": [TaskExecutionResult.failure(
        FailureClass.CONFIGURATION, "planning evidence inspection failed",
        details=details,
    )]})

    result = scheduler(store, executor).reconcile(plan, execution)

    assert result.task_executions[0]["failure"]["details"] == details


def test_failure_rejects_unapproved_structured_details() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = FakeExecutor({"analyze": [TaskExecutionResult.failure(
        FailureClass.CONFIGURATION, "unsafe diagnostic",
        details={"providerResponse": "secret"},
    )]})

    result = scheduler(store, executor).reconcile(plan, execution)

    failure = result.task_executions[0]["failure"]
    assert failure["message"] == "Task executor failed: ValueError"
    assert "details" not in failure


@pytest.mark.parametrize(
    "details",
    [
        {"operation": "x" * 129},
        {"operation": None},
        {"phase": None},
        {"category": None},
        {"errno": -1},
        {"errno": True},
        {
            "reason": "one", "path": "two", "declaredMaxBytesHint": 3,
            "blobSize": 4, "appliedTrustedCeiling": 5,
            "predicateType": "six", "inspectionStrategy": "seven",
            "evaluationComplete": False, "operation": "nine",
        },
    ],
)
def test_failure_diagnostic_details_match_runtime_schema_bounds(details) -> None:
    result = TaskExecutionResult.failure(
        FailureClass.RECOVERABLE, "invalid diagnostic", details=details
    )

    with pytest.raises(ValueError):
        result.validate()


def test_reconciliation_is_idempotent_after_success() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = FakeExecutor()
    runtime = scheduler(store, executor)

    runtime.reconcile(plan, execution)
    repeated = runtime.reconcile(plan, execution)

    assert repeated.task_executions == ()
    assert executor.calls == [("analyze", 1)]
    assert len(task_executions(store)) == 1


def test_events_cover_queued_started_succeeded_and_failed_states() -> None:
    store, plan, execution = scheduler_inputs(
        [node("pass"), node("fail")]
    )
    executor = FakeExecutor(
        {
            "fail": [
                TaskExecutionResult.failure(
                    FailureClass.EVALUATION, "acceptance failed"
                )
            ]
        }
    )

    scheduler(store, executor).reconcile(plan, execution)

    events = execution_events(store)
    assert [event["eventType"] for event in events] == [
        "TaskExecutionQueued",
        "TaskExecutionQueued",
        "TaskExecutionStarted",
        "TaskExecutionSucceeded",
        "TaskExecutionStarted",
        "TaskExecutionFailed",
    ]
    failed = events[-1]
    assert failed["payload"] == {
        "status": "FAILED",
        "attempt": 1,
        "failureClass": "EVALUATION",
        "retryable": False,
    }

    task_validator = _runtime_validator("taskexecution.schema.json")
    event_validator = _runtime_validator("executionevent.schema.json")
    for task in task_executions(store):
        task_validator.validate(dict(task))
    for event in events:
        event_validator.validate(dict(event))


def test_durable_scheduler_commits_one_start_event_and_restart_does_not_dispatch_again(tmp_path) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: DurableJsonRuntimeObjectStore(path)
    )
    executor = FakeExecutor()
    first = scheduler(store, executor).reconcile(plan, execution)

    restarted = DurableJsonRuntimeObjectStore(path)
    second_executor = FakeExecutor()
    repeated = scheduler(restarted, second_executor).reconcile(plan, execution)

    assert first.task_executions[0]["status"] == "SUCCEEDED"
    assert repeated.task_executions == ()
    assert executor.calls == [("analyze", 1)]
    assert second_executor.calls == []
    assert [event["eventType"] for event in execution_events(restarted)].count(
        "TaskExecutionStarted"
    ) == 1


@pytest.mark.parametrize("failure_mode", ["start_pre_replace", "start_directory_sync"])
def test_durable_start_checkpoint_failure_recovers_once_with_diagnostics(
    tmp_path, failure_mode: str
) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")],
        store_factory=lambda: FaultInjectingDurableStore(path, failure_mode),
    )
    executor = FakeExecutor()

    result = scheduler(store, executor).reconcile(plan, execution)

    task = result.task_executions[0]
    assert task["status"] == "SUCCEEDED"
    assert executor.calls == [("analyze", 1)]
    assert task["persistenceDiagnostics"] == [{
        "operation": "checkpoint",
        "phase": "directory_sync" if failure_mode == "start_directory_sync" else "replace",
        "category": "io_error",
        "errno": 5,
    }]
    assert [event["eventType"] for event in execution_events(store)].count(
        "TaskExecutionStarted"
    ) == 1
    _runtime_validator("taskexecution.schema.json").validate(dict(task))


def test_start_retry_adopts_its_own_post_commit_checkpoint(tmp_path) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")],
        store_factory=lambda: RetryPostCommitStartStore(path),
    )
    executor = FakeExecutor()

    result = scheduler(store, executor).reconcile(plan, execution)

    task = result.task_executions[0]
    assert task["status"] == "SUCCEEDED"
    assert executor.calls == [("analyze", 1)]
    assert [item["phase"] for item in task["persistenceDiagnostics"]] == [
        "replace", "directory_sync",
    ]
    assert [event["eventType"] for event in execution_events(store)].count(
        "TaskExecutionStarted"
    ) == 1


def test_failed_start_diagnostic_checkpoint_is_recovered_on_restart(
    tmp_path,
) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")],
        store_factory=lambda: DiagnosticCheckpointFailureStore(path),
    )
    first_executor = FakeExecutor()

    with pytest.raises(RuntimeStoreError):
        scheduler(store, first_executor).reconcile(plan, execution)

    pending_dispatch = task_executions(store)[0]
    assert pending_dispatch["status"] == "RUNNING"
    assert pending_dispatch["dispatchState"] == "PENDING"
    assert first_executor.calls == []

    restarted = DurableJsonRuntimeObjectStore(path)
    second_executor = FakeExecutor()
    recovered = scheduler(restarted, second_executor).reconcile(plan, execution)

    task = recovered.task_executions[0]
    assert task["status"] == "SUCCEEDED"
    assert task["dispatchState"] == "CLAIMED"
    assert second_executor.calls == [("analyze", 1)]
    assert task["persistenceDiagnostics"] == [{
        "operation": "dispatch_recovery",
        "phase": "resume",
        "category": "interrupted",
    }]
    assert [event["eventType"] for event in execution_events(restarted)].count(
        "TaskExecutionStarted"
    ) == 1


@pytest.mark.parametrize(
    "terminal_evidence",
    [
        {"status": "FAILED"},
        {
            "status": "SUCCEEDED",
            "failure": {
                "class": "RECOVERABLE",
                "message": "must not accompany success",
                "retryable": True,
            },
        },
    ],
)
def test_task_execution_schema_rejects_inconsistent_terminal_evidence(
    terminal_evidence,
) -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    result = scheduler(store, FakeExecutor()).reconcile(plan, execution)
    task = dict(result.task_executions[0])
    task["terminalEvidence"] = terminal_evidence

    assert not _runtime_validator("taskexecution.schema.json").is_valid(task)


def test_durable_start_recovers_from_post_commit_fence_release_failure(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: DurableJsonRuntimeObjectStore(path)
    )
    executor = FakeExecutor()
    original_unlock = runtime_store_module._unlock_file
    failed = False

    def fail_start_release(handle):
        nonlocal failed
        original_unlock(handle)
        has_start_event = any(
            value.get("eventType") == "TaskExecutionStarted"
            for value in store._objects.values()
        )
        if has_start_event and not failed:
            failed = True
            raise OSError(errno.EIO, "sensitive lock path")

    monkeypatch.setattr(runtime_store_module, "_unlock_file", fail_start_release)
    result = scheduler(store, executor).reconcile(plan, execution)

    task = result.task_executions[0]
    assert task["status"] == "SUCCEEDED"
    assert task["persistenceDiagnostics"] == [{
        "operation": "writer_fence", "phase": "release",
        "category": "io_error", "errno": errno.EIO,
    }]
    assert executor.calls == [("analyze", 1)]
    assert [event["eventType"] for event in execution_events(store)].count(
        "TaskExecutionStarted"
    ) == 1


def test_recovered_start_diagnostic_is_durable_before_executor_dispatch(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: DurableJsonRuntimeObjectStore(path)
    )
    original_unlock = runtime_store_module._unlock_file
    failed = False

    def fail_start_release(handle):
        nonlocal failed
        original_unlock(handle)
        has_start_event = any(
            value.get("eventType") == "TaskExecutionStarted"
            for value in store._objects.values()
        )
        if has_start_event and not failed:
            failed = True
            raise OSError(errno.EIO, "sensitive lock path")

    class ProcessExitExecutor:
        def execute(self, task, task_execution):
            raise SystemExit("simulated process exit")

    monkeypatch.setattr(runtime_store_module, "_unlock_file", fail_start_release)
    with pytest.raises(SystemExit, match="simulated process exit"):
        scheduler(store, ProcessExitExecutor()).reconcile(plan, execution)

    restarted = DurableJsonRuntimeObjectStore(path)
    persisted = task_executions(restarted)[0]
    assert persisted["status"] == "RUNNING"
    assert "terminalEvidence" not in persisted
    assert persisted["persistenceDiagnostics"] == [{
        "operation": "writer_fence", "phase": "release",
        "category": "io_error", "errno": errno.EIO,
    }]
    _runtime_validator("taskexecution.schema.json").validate(dict(persisted))


def test_durable_start_does_not_dispatch_after_writer_fence_contention(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: DurableJsonRuntimeObjectStore(path)
    )
    executor = FakeExecutor()
    original_lock = runtime_store_module._lock_file
    failed = False

    def fail_start_acquire(handle):
        nonlocal failed
        has_pending_attempt = any(
            value.get("kind") == "TaskExecution"
            and value.get("status") == "PENDING"
            for value in store._objects.values()
        )
        has_queued_event = any(
            value.get("eventType") == "TaskExecutionQueued"
            for value in store._objects.values()
        )
        if has_pending_attempt and has_queued_event and not failed:
            failed = True
            raise OSError(errno.EBUSY, "injected writer contention")
        original_lock(handle)

    monkeypatch.setattr(runtime_store_module, "_lock_file", fail_start_acquire)
    first = scheduler(store, executor).reconcile(plan, execution)

    assert first.task_executions[0]["status"] == "PENDING"
    assert executor.calls == []
    assert not any(
        event["eventType"] == "TaskExecutionStarted"
        for event in execution_events(store)
    )

    second = scheduler(store, executor).reconcile(plan, execution)

    assert second.task_executions[0]["status"] == "SUCCEEDED"
    assert executor.calls == [("analyze", 1)]
    assert [event["eventType"] for event in execution_events(store)].count(
        "TaskExecutionStarted"
    ) == 1


def test_precommit_start_recovery_does_not_adopt_another_running_attempt(
    tmp_path
) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: DurableJsonRuntimeObjectStore(path)
    )
    blocking = BlockingExecutor()
    owner = scheduler(store, blocking)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(owner.reconcile, plan, execution)
        assert blocking.started.wait(timeout=5)
        running = task_executions(store)[0]
        contender = scheduler(store, FakeExecutor())

        try:
            with pytest.raises(
                RuntimeStoreError,
                match="durable start checkpoint outcome is ambiguous",
            ):
                contender._recover_durable_start(
                    running,
                    TIMESTAMP,
                    {
                        "operation": "checkpoint", "phase": "replace",
                        "category": "io_error", "errno": errno.EIO,
                    },
                )
        finally:
            blocking.release.set()
        completed = future.result(timeout=5)

    assert completed.task_executions[0]["status"] == "SUCCEEDED"
    assert blocking.calls == 1
    assert [event["eventType"] for event in execution_events(store)].count(
        "TaskExecutionStarted"
    ) == 1


def test_terminal_marker_checkpoint_failure_recovers_without_replaying_body(tmp_path) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")],
        store_factory=lambda: FaultInjectingDurableStore(path, "terminal_marker"),
    )
    executor = FakeExecutor()
    first = scheduler(store, executor).reconcile(plan, execution)

    restarted = DurableJsonRuntimeObjectStore(path)
    repeated_executor = FakeExecutor()
    repeated = scheduler(restarted, repeated_executor).reconcile(plan, execution)

    assert first.task_executions[0]["status"] == "SUCCEEDED"
    assert first.task_executions[0]["persistenceDiagnostics"][0]["phase"] == "replace"
    assert executor.calls == [("analyze", 1)]
    assert repeated.task_executions == ()
    assert repeated_executor.calls == []
    _runtime_validator("taskexecution.schema.json").validate(
        dict(first.task_executions[0])
    )


def test_terminal_marker_repair_preserves_original_terminal_timestamp(tmp_path) -> None:
    path = tmp_path / "runtime/objects.json"
    store, plan, execution = scheduler_inputs(
        [node("analyze")],
        store_factory=lambda: FaultInjectingDurableStore(
            path, "terminal_transition"
        ),
    )
    clock = MutableClock(TIMESTAMP)
    executor = FakeExecutor()
    runtime = WorkflowScheduler(store, executor, clock=clock)

    with pytest.raises(RuntimeStoreError):
        runtime.reconcile(plan, execution)

    marker = task_executions(store)[0]
    assert marker["status"] == "RUNNING"
    assert marker["updatedAt"] == TIMESTAMP
    assert marker["terminalEvidence"] == {"status": "SUCCEEDED"}

    clock.value = "2036-08-04T20:00:00Z"
    restarted = DurableJsonRuntimeObjectStore(path)
    repeated_executor = FakeExecutor()
    repeated = WorkflowScheduler(
        restarted, repeated_executor, clock=clock
    ).reconcile(plan, execution)

    repaired = restarted.get(str(marker["id"]))
    terminal_event = next(
        event for event in execution_events(restarted)
        if event["eventType"] == "TaskExecutionSucceeded"
    )
    assert repeated.task_executions == ()
    assert repaired["status"] == "SUCCEEDED"
    assert repaired["updatedAt"] == TIMESTAMP
    assert repaired["completedAt"] == TIMESTAMP
    assert terminal_event["emittedAt"] == TIMESTAMP
    assert executor.calls == [("analyze", 1)]
    assert repeated_executor.calls == []


def test_concurrent_reconcilers_execute_attempt_once_and_link_it_once() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = FakeExecutor()

    def reconcile(_: int):
        return scheduler(store, executor).reconcile(plan, execution)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(reconcile, range(32)))

    assert executor.calls == [("analyze", 1)]
    tasks = task_executions(store)
    persisted_workflow = store.get(WORKFLOW_ID)
    assert len(tasks) == 1
    assert persisted_workflow["taskExecutionIds"] == [tasks[0]["id"]]


@pytest.mark.parametrize(
    "failure_mode",
    ["terminal_before_commit", "started_event"],
)
def test_fallible_scheduler_operations_recover_as_numbered_retry(
    failure_mode: str,
) -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: FallibleStore(failure_mode)
    )
    executor = FakeExecutor()
    runtime = scheduler(store, executor, max_attempts=2)

    if failure_mode == "started_event":
        with pytest.raises(OSError, match="injected event failure"):
            runtime.reconcile(plan, execution)
    else:
        runtime.reconcile(plan, execution)
    retry = runtime.reconcile(plan, execution)

    tasks = task_executions(store)
    assert [(task["attempt"], task["status"]) for task in tasks] == [
        (1, "FAILED"),
        (2, "SUCCEEDED"),
    ]
    assert retry.task_executions[0]["attempt"] == 2
    assert store.get(WORKFLOW_ID)["taskExecutionIds"] == [
        task["id"] for task in tasks
    ]


def test_ambiguous_start_is_not_reclaimed_without_owner_token() -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze")],
        store_factory=lambda: FallibleStore("start_after_commit"),
    )
    executor = FakeExecutor()
    runtime = scheduler(store, executor, max_attempts=2)

    first = runtime.reconcile(plan, execution)
    repeated = runtime.reconcile(plan, execution)

    assert first.task_executions[0]["status"] == "RUNNING"
    assert repeated.task_executions == ()
    assert executor.calls == []


def test_executor_exception_is_recoverable_and_does_not_strand_running_attempt() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = RaisingExecutor()
    runtime = WorkflowScheduler(
        store,
        executor,
        max_attempts=2,
        clock=lambda: TIMESTAMP,
    )

    first = runtime.reconcile(plan, execution)
    second = runtime.reconcile(plan, execution)

    assert first.task_executions[0]["status"] == "FAILED"
    assert first.task_executions[0]["failure"]["class"] == "RECOVERABLE"
    assert second.task_executions[0]["attempt"] == 2
    assert second.task_executions[0]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("failure_mode", ["queued_event", "membership"])
def test_pre_start_failures_leave_attempt_pending_for_safe_reconciliation(
    failure_mode: str,
) -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: FallibleStore(failure_mode)
    )
    executor = FakeExecutor()
    runtime = scheduler(store, executor)

    with pytest.raises(OSError, match="injected"):
        runtime.reconcile(plan, execution)
    pending = task_executions(store)
    assert [(task["attempt"], task["status"]) for task in pending] == [
        (1, "PENDING")
    ]

    recovered = runtime.reconcile(plan, execution)

    assert recovered.task_executions[0]["attempt"] == 1
    assert recovered.task_executions[0]["status"] == "SUCCEEDED"
    assert executor.calls == [("analyze", 1)]
    assert store.get(WORKFLOW_ID)["taskExecutionIds"] == [pending[0]["id"]]


def test_missing_terminal_event_is_repaired_before_dependent_runs() -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze"), node("plan", ("analyze",))],
        store_factory=lambda: FallibleStore("terminal_event"),
    )
    runtime = scheduler(store, FakeExecutor())

    with pytest.raises(OSError, match="injected event failure"):
        runtime.reconcile(plan, execution)
    second = runtime.reconcile(plan, execution)

    assert second.task_executions[0]["taskRef"]["name"] == "plan"
    assert [event["eventType"] for event in execution_events(store)].count(
        "TaskExecutionSucceeded"
    ) == 2


def test_start_event_repair_reuses_persisted_start_timestamp() -> None:
    store, plan, execution = scheduler_inputs(
        [node("analyze")], store_factory=lambda: FallibleStore("started_event")
    )
    clock = MutableClock(TIMESTAMP)
    runtime = WorkflowScheduler(store, FakeExecutor(), clock=clock)

    with pytest.raises(OSError, match="injected event failure"):
        runtime.reconcile(plan, execution)

    failed = task_executions(store)[0]
    assert failed["startedAt"] == TIMESTAMP
    clock.value = "2036-08-04T20:00:00Z"
    runtime.reconcile(plan, execution)

    started = next(
        event for event in execution_events(store)
        if event["eventType"] == "TaskExecutionStarted"
    )
    assert started["createdAt"] == TIMESTAMP
    assert started["emittedAt"] == TIMESTAMP


def test_live_running_executor_is_not_reclaimed_after_large_clock_advance() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    executor = BlockingExecutor()
    clock = MutableClock("2026-08-04T20:00:00Z")
    first_runtime = WorkflowScheduler(
        store,
        executor,
        max_attempts=2,
        clock=clock,
    )
    second_runtime = WorkflowScheduler(
        store,
        executor,
        max_attempts=2,
        clock=clock,
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first_runtime.reconcile, plan, execution)
        assert executor.started.wait(timeout=2)
        clock.value = "2036-08-04T20:00:00Z"
        concurrent = second_runtime.reconcile(plan, execution)
        executor.release.set()
        first = first_future.result(timeout=2)

    assert concurrent.task_executions == ()
    assert executor.calls == 1
    assert first.task_executions[0]["attempt"] == 1
    assert first.task_executions[0]["status"] == "SUCCEEDED"


def test_orphan_and_mismatched_workflow_evidence_are_rejected_without_mutation() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    orphan = dict(execution)
    orphan["id"] = "workflowexecution-010000000099"
    mismatched = dict(execution)
    mismatched["repositoryRevision"] = "fedcba0"
    mismatched_graph = dict(execution)
    mismatched_graph["knowledgeGraphVersion"] = "kg-forged-v1"
    missing_graph = dict(execution)
    del missing_graph["knowledgeGraphVersion"]

    with pytest.raises(InvalidSchedulerInputError, match="must exist"):
        scheduler(store, FakeExecutor()).reconcile(plan, orphan)
    with pytest.raises(InvalidSchedulerInputError, match="repositoryRevision"):
        scheduler(store, FakeExecutor()).reconcile(plan, mismatched)
    with pytest.raises(InvalidSchedulerInputError, match="knowledgeGraphVersion"):
        scheduler(store, FakeExecutor()).reconcile(plan, mismatched_graph)
    with pytest.raises(InvalidSchedulerInputError, match="knowledgeGraphVersion"):
        scheduler(store, FakeExecutor()).reconcile(plan, missing_graph)

    assert task_executions(store) == []


def test_schema_invalid_workflow_and_clock_fail_before_scheduler_mutation() -> None:
    store, plan, execution = scheduler_inputs([node("analyze")])
    invalid = dict(execution)
    invalid["traceId"] = "short"

    with pytest.raises(InvalidSchedulerInputError, match="invalid WorkflowExecution"):
        scheduler(store, FakeExecutor()).reconcile(plan, invalid)
    bad_clock = WorkflowScheduler(
        store,
        FakeExecutor(),
        clock=lambda: "not-a-timestamp",
    )
    with pytest.raises(InvalidSchedulerInputError, match="RFC3339"):
        bad_clock.reconcile(plan, execution)

    assert task_executions(store) == []


def scheduler(
    store: InMemoryRuntimeObjectStore,
    executor: FakeExecutor,
    *,
    max_attempts: int = 1,
) -> WorkflowScheduler:
    return WorkflowScheduler(
        store,
        executor,
        max_attempts=max_attempts,
        clock=lambda: TIMESTAMP,
    )


def scheduler_inputs(nodes, *, store_factory=InMemoryRuntimeObjectStore):
    workflow = resource("Workflow", "scheduler-test", {"tasks": nodes})
    tasks = tuple(
        resource(
            "Task",
            entry["taskRef"]["name"],
            {"objective": "Run test Task.", "outputs": {"type": "object"}},
        )
        for entry in nodes
    )
    workspace = resource(
        "Workspace",
        "test-workspace",
        {
            "repository": {
                "provider": "github",
                "owner": "example",
                "name": "repo",
                "defaultBranch": "main",
            },
            "resourceDiscovery": {"root": ".ai"},
        },
    )
    resources = ResourceCollection(
        workspace=workspace,
        resources=(workspace, workflow, *tasks),
    )
    plan = resolve_task_dag(workflow, resources)
    execution = {
        "apiVersion": "aep.dev/v1alpha1",
        "kind": "WorkflowExecution",
        "id": WORKFLOW_ID,
        "traceId": TRACE_ID,
        "createdAt": TIMESTAMP,
        "updatedAt": TIMESTAMP,
        "provenance": {
            "actor": "workflow-controller",
            "resourceRefs": [ref_record(workflow.ref)],
        },
        "workflowRef": ref_record(workflow.ref),
        "eventRef": {
            "kind": "Event",
            "name": "test-event",
            "version": "1.0.0",
        },
        "eventId": "event-scheduler-test",
        "repositoryRevision": "abcdef0",
        "knowledgeGraphVersion": "kg-scheduler-test-v1",
        "status": "RUNNING",
        "taskExecutionIds": [],
    }
    store = store_factory()
    store.create(execution, deterministic_key="workflow:scheduler-test")
    return store, plan, execution


def node(name: str, dependencies: tuple[str, ...] = ()):
    value = {"taskRef": ref_record(ResourceRef("Task", name, "1.0.0"))}
    if dependencies:
        value["dependsOn"] = [
            ref_record(ResourceRef("Task", dependency, "1.0.0"))
            for dependency in dependencies
        ]
    return value


def resource(kind: str, name: str, spec: dict[str, object]) -> Resource:
    return Resource(
        ref=ResourceRef(kind, name, "1.0.0"),
        path=Path(f"{name}.yaml"),
        data={
            "apiVersion": "aep.dev/v1alpha1",
            "kind": kind,
            "metadata": {"name": name, "version": "1.0.0"},
            "spec": spec,
        },
        references=(),
    )


def ref_record(ref: ResourceRef) -> dict[str, str]:
    return {"kind": ref.kind, "name": ref.name, "version": ref.version}


def task_executions(store: InMemoryRuntimeObjectStore):
    return [
        value
        for value in store.list_by_workflow_execution(WORKFLOW_ID)
        if value["kind"] == "TaskExecution"
    ]


def execution_events(store: InMemoryRuntimeObjectStore):
    return [
        value
        for value in store.list_by_workflow_execution(WORKFLOW_ID)
        if value["kind"] == "ExecutionEvent"
    ]


class FallibleStore(InMemoryRuntimeObjectStore):
    def __init__(self, failure_mode: str) -> None:
        super().__init__()
        self.failure_mode = failure_mode
        self.failed = False

    def update_status(self, object_id, status, **kwargs):
        if not self.failed and self.failure_mode == "start_after_commit" and status == "RUNNING" and "resolvedTaskPlan" not in kwargs.get("changes", {}):
            self.failed = True
            super().update_status(object_id, status, **kwargs)
            raise OSError("injected start failure")
        if not self.failed and self.failure_mode == "terminal_before_commit" and status == "SUCCEEDED":
            self.failed = True
            raise OSError("injected terminal failure")
        return super().update_status(object_id, status, **kwargs)

    def append_event(self, event):
        should_fail = (
            self.failure_mode == "started_event"
            and event["eventType"] == "TaskExecutionStarted"
        ) or (
            self.failure_mode == "terminal_event"
            and event["eventType"] == "TaskExecutionSucceeded"
        ) or (
            self.failure_mode == "queued_event"
            and event["eventType"] == "TaskExecutionQueued"
        )
        if not self.failed and should_fail:
            self.failed = True
            raise OSError("injected event failure")
        return super().append_event(event)

    def append_task_execution_id(self, workflow_execution_id, task_execution_id, **kwargs):
        if not self.failed and self.failure_mode == "membership":
            self.failed = True
            raise OSError("injected membership failure")
        return super().append_task_execution_id(
            workflow_execution_id, task_execution_id, **kwargs
        )


class FaultInjectingDurableStore(DurableJsonRuntimeObjectStore):
    def __init__(self, path: Path, failure_mode: str) -> None:
        self.failure_mode = failure_mode
        self.failed = False
        super().__init__(path)

    def _checkpoint(self) -> None:
        tasks = [
            value for value in self._objects.values()
            if value.get("kind") == "TaskExecution"
        ]
        started = any(
            value.get("kind") == "ExecutionEvent"
            and value.get("eventType") == "TaskExecutionStarted"
            for value in self._objects.values()
        )
        start_boundary = any(
            task.get("status") == "RUNNING" and "terminalEvidence" not in task
            for task in tasks
        ) and started
        terminal_marker = any("terminalEvidence" in task for task in tasks)
        terminal_transition = any(
            "terminalEvidence" in task
            and task.get("status") in {"SUCCEEDED", "FAILED"}
            for task in tasks
        )
        should_fail = (
            self.failure_mode in {"start_pre_replace", "start_directory_sync"}
            and start_boundary
        ) or (
            self.failure_mode == "terminal_marker" and terminal_marker
        ) or (
            self.failure_mode == "terminal_transition" and terminal_transition
        )
        if not self.failed and should_fail:
            self.failed = True
            if self.failure_mode == "start_directory_sync":
                super()._checkpoint()
                phase = "directory_sync"
            else:
                phase = "replace"
            raise RuntimeStoreError(
                "injected durable checkpoint failure",
                diagnostic={
                    "operation": "checkpoint", "phase": phase,
                    "category": "io_error", "errno": 5,
                },
            )
        super()._checkpoint()


class RetryPostCommitStartStore(DurableJsonRuntimeObjectStore):
    def __init__(self, path: Path) -> None:
        self.start_failures = 0
        super().__init__(path)

    def _checkpoint(self) -> None:
        tasks = [
            value for value in self._objects.values()
            if value.get("kind") == "TaskExecution"
        ]
        started = any(
            value.get("kind") == "ExecutionEvent"
            and value.get("eventType") == "TaskExecutionStarted"
            for value in self._objects.values()
        )
        start_boundary = any(
            task.get("status") == "RUNNING" and "terminalEvidence" not in task
            for task in tasks
        ) and started
        if start_boundary and self.start_failures == 0:
            self.start_failures += 1
            raise RuntimeStoreError(
                "injected pre-commit start failure",
                diagnostic={
                    "operation": "checkpoint", "phase": "replace",
                    "category": "io_error", "errno": errno.EIO,
                },
            )
        if start_boundary and self.start_failures == 1:
            self.start_failures += 1
            super()._checkpoint()
            raise RuntimeStoreError(
                "injected post-commit retry failure",
                diagnostic={
                    "operation": "checkpoint", "phase": "directory_sync",
                    "category": "io_error", "errno": errno.EIO,
                },
            )
        super()._checkpoint()


class DiagnosticCheckpointFailureStore(DurableJsonRuntimeObjectStore):
    """Commit start, then fail the first diagnostic-only checkpoint."""

    def __init__(self, path: Path) -> None:
        self.failure_stage = 0
        super().__init__(path)

    def _checkpoint(self) -> None:
        running = next((
            value for value in self._objects.values()
            if value.get("kind") == "TaskExecution"
            and value.get("status") == "RUNNING"
            and value.get("dispatchState") == "PENDING"
        ), None)
        started = any(
            value.get("kind") == "ExecutionEvent"
            and value.get("eventType") == "TaskExecutionStarted"
            for value in self._objects.values()
        )
        if running is not None and started and self.failure_stage == 0:
            self.failure_stage = 1
            super()._checkpoint()
            raise RuntimeStoreError(
                "injected post-commit start failure",
                diagnostic={
                    "operation": "checkpoint", "phase": "directory_sync",
                    "category": "io_error", "errno": errno.EIO,
                },
            )
        if (
            running is not None
            and running.get("persistenceDiagnostics")
            and self.failure_stage == 1
        ):
            self.failure_stage = 2
            raise RuntimeStoreError(
                "injected diagnostic checkpoint failure",
                diagnostic={
                    "operation": "checkpoint", "phase": "replace",
                    "category": "io_error", "errno": errno.EIO,
                },
            )
        super()._checkpoint()


class RaisingExecutor:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, task, task_execution):
        self.calls += 1
        if self.calls == 1:
            raise OSError("temporary worker failure")
        return TaskExecutionResult.success()


class MutableClock:
    def __init__(self, value: str) -> None:
        self.value = value

    def __call__(self) -> str:
        return self.value


class BlockingExecutor:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.calls = 0

    def execute(self, task, task_execution):
        self.calls += 1
        self.started.set()
        if not self.release.wait(timeout=2):
            raise TimeoutError("test did not release fake executor")
        return TaskExecutionResult.success()
def test_recoverable_retry_waits_for_persisted_not_before():
    attempt = {
        "status": "FAILED",
        "attempt": 1,
        "failure": {
            "class": "RECOVERABLE",
            "retryable": True,
            "message": "provider throttle",
            "retryNotBefore": "2026-08-15T00:01:15Z",
        },
    }

    assert not _retry_is_ready(attempt, 2, "2026-08-15T00:01:14Z")
    assert _retry_is_ready(attempt, 2, "2026-08-15T00:01:15Z")
