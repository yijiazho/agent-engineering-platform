"""Persistence boundary for AEP runtime objects."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
import time
from types import MappingProxyType
from typing import Any, Callable, Final


RuntimeObject = Mapping[str, Any]

TERMINAL_STATUSES: Final = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "APPROVED", "REJECTED", "EXPIRED"})
RUNTIME_IDENTITY_FIELDS: Final = frozenset(
    {"apiVersion", "id", "kind", "traceId", "createdAt", "provenance"}
)
KIND_IDENTITY_FIELDS: Final = {
    "TaskExecution": frozenset(
        {"workflowExecutionId", "taskRef", "attempt", "dependencyTaskExecutionIds"}
    )
}
KIND_WRITE_ONCE_FIELDS: Final = {
    "TaskExecution": frozenset({
        "contextPackageId", "resolvedAgentId", "terminalEvidence",
        "dispatchState", "dispatchOwnerId", "executionBudget", "modelAdmission", "modelAdmissionRejection", "proposalRepairResult",
    }),
    "WorkflowExecution": frozenset({"resolvedTaskPlan", "executionBudget", "modelSelectionConstraints", "activeResumeId", "resumeIds"}),
}
STATUS_MANAGED_FIELDS: Final = frozenset({"status", "updatedAt", "completedAt"})


class RuntimeStoreError(Exception):
    """Base class for runtime store errors."""

    def __init__(
        self,
        message: str,
        *,
        diagnostic: Mapping[str, Any] | None = None,
        internal_error: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.diagnostic = MappingProxyType(dict(diagnostic or {}))
        self._internal_error = internal_error


class RuntimeObjectNotFoundError(RuntimeStoreError):
    """Raised when a requested runtime object does not exist."""


class RuntimeObjectAlreadyExistsError(RuntimeStoreError):
    """Raised when an object id is reused with a different deterministic key."""


class ImmutableRuntimeObjectError(RuntimeStoreError):
    """Raised when completed runtime evidence would be changed."""


class StatusConflictError(RuntimeStoreError):
    """Raised when an optimistic status update loses a race."""


class RuntimeObjectStore(ABC):
    """Storage contract for runtime state, separate from Git Resources."""

    @abstractmethod
    def create(self, runtime_object: RuntimeObject, *, deterministic_key: str) -> RuntimeObject:
        """Create an object, or return the prior object for the same key."""

    @abstractmethod
    def claim(self, deterministic_key: str, value: RuntimeObject) -> tuple[bool, RuntimeObject]:
        """Atomically store a value for a key, or return the prior value."""

    @abstractmethod
    def acquire_lease(self, key: str, owner_id: str, *, now: str, expires_at: str) -> bool:
        """Acquire an exclusive durable lease, reclaiming an expired lease."""

    @abstractmethod
    def renew_lease(self, key: str, owner_id: str, *, now: str, expires_at: str) -> bool:
        """Renew a lease still owned by this caller."""

    @abstractmethod
    def release_lease(self, key: str, owner_id: str) -> bool:
        """Release a lease only when the caller still owns it."""

    @abstractmethod
    def update_status_with_lease(
        self,
        object_id: str,
        status: str,
        *,
        lease_key: str,
        owner_id: str,
        now: str,
        expected_status: str | None = None,
        updated_at: str | None = None,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        """Atomically update an object only while the caller owns an active lease."""

    @abstractmethod
    def update_status(
        self,
        object_id: str,
        status: str,
        *,
        expected_status: str | None = None,
        updated_at: str | None = None,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        """Atomically update mutable execution status and associated evidence."""

    @abstractmethod
    def append_event(self, event: RuntimeObject) -> RuntimeObject:
        """Append an ExecutionEvent to the audit stream."""

    def create_with_event(
        self,
        runtime_object: RuntimeObject,
        event: RuntimeObject,
        *,
        deterministic_key: str,
    ) -> RuntimeObject:
        """Atomically create one runtime object and its initial lifecycle event."""
        raise NotImplementedError("store does not support atomic object and event creation")

    @abstractmethod
    def append_task_execution_id(
        self,
        workflow_execution_id: str,
        task_execution_id: str,
        *,
        updated_at: str | None = None,
    ) -> RuntimeObject:
        """Atomically attach a TaskExecution to its owning WorkflowExecution."""

    @abstractmethod
    def get(self, object_id: str) -> RuntimeObject | None:
        """Return an object by id, if present."""

    @abstractmethod
    def list_by_workflow_execution(self, workflow_execution_id: str) -> tuple[RuntimeObject, ...]:
        """List objects belonging to a WorkflowExecution in creation order."""

    @abstractmethod
    def list_by_task_execution(self, task_execution_id: str) -> tuple[RuntimeObject, ...]:
        """List objects produced by a TaskExecution in creation order."""

    supports_atomic_task_transitions: bool = False
    supports_atomic_workflow_transitions: bool = False

    def execution_resume(self, operation: Callable[[Any], Any]) -> Any:
        """Run a validated resume request under one rollback-capable writer fence."""
        raise NotImplementedError("store does not support atomic execution resume")

    def commit_workflow_execution_transition(
        self,
        workflow_execution_id: str,
        status: str,
        *,
        event: RuntimeObject,
        expected_status: str,
        updated_at: str,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        """Atomically persist a WorkflowExecution transition and its event."""
        raise NotImplementedError("store does not support atomic workflow transitions")

    def commit_task_execution_transition(
        self,
        task_execution_id: str,
        status: str,
        *,
        workflow_execution_id: str,
        event: RuntimeObject,
        expected_status: str,
        updated_at: str,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        """Atomically persist a task transition, workflow attachment, and event."""
        raise NotImplementedError("store does not support atomic task transitions")

    def claim_task_dispatch(
        self,
        task_execution_id: str,
        owner_id: str,
        *,
        updated_at: str,
    ) -> tuple[bool, RuntimeObject]:
        """Atomically claim one durable TaskExecution for executor dispatch."""
        raise NotImplementedError("store does not support atomic task dispatch claims")

    def wake_approved_task(self, task_execution_id: str, approval_id: str, *, updated_at: str) -> RuntimeObject:
        """Return an approval-blocked TaskExecution to schedulable PENDING state."""
        raise NotImplementedError("store does not support approval wake-up")

    def bind_approval_request(self, task_execution_id: str, approval_id: str, *, updated_at: str) -> RuntimeObject:
        """Bind the current approval wait to its durable request identity."""
        raise NotImplementedError("store does not support approval request binding")

    def create_approval_request(self, approval: RuntimeObject, *, deterministic_key: str,
                                expected_current_approval_id: str | None,
                                updated_at: str) -> RuntimeObject:
        raise NotImplementedError("store does not support atomic approval request creation")

    def model_admission(self, operation: Callable[[Any], Any]) -> Any:
        """Atomically select and reserve; unsupported stores fail closed."""
        raise NotImplementedError("store does not support atomic model admission")

    def get_claim(self, deterministic_key: str) -> RuntimeObject | None:
        """Read a durable claim without creating one."""
        raise NotImplementedError("store does not support reading claims")

    def mutate_execution_budget(
        self,
        workflow_execution_id: str,
        task_execution_id: str,
        *,
        mutate: Callable[
            [RuntimeObject, RuntimeObject],
            tuple[RuntimeObject, RuntimeObject],
        ],
        updated_at: str,
    ) -> tuple[RuntimeObject, RuntimeObject]:
        """Atomically read and update one workflow/task budget ledger pair."""
        raise NotImplementedError("store does not support atomic budget mutation")


class InMemoryRuntimeObjectStore(RuntimeObjectStore):
    """Thread-safe in-memory store intended for tests and local execution."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._objects: dict[str, dict[str, Any]] = {}
        self._deterministic_keys: dict[str, str] = {}
        self._claims: dict[str, dict[str, Any]] = {}
        self._leases: dict[str, dict[str, str]] = {}
        self._workflow_index: dict[str, list[str]] = {}
        self._task_execution_index: dict[str, list[str]] = {}

    def create(self, runtime_object: RuntimeObject, *, deterministic_key: str) -> RuntimeObject:
        value = _copy_and_validate(runtime_object)
        if not deterministic_key:
            raise ValueError("deterministic_key must not be empty")

        object_id = value["id"]
        with self._lock:
            existing_id = self._deterministic_keys.get(deterministic_key)
            if existing_id is not None:
                return _snapshot(self._objects[existing_id])
            if object_id in self._objects:
                raise RuntimeObjectAlreadyExistsError(
                    f"runtime object {object_id!r} already exists"
                )

            self._objects[object_id] = value
            self._deterministic_keys[deterministic_key] = object_id
            self._index(value)
            return _snapshot(value)

    def create_with_event(
        self,
        runtime_object: RuntimeObject,
        event: RuntimeObject,
        *,
        deterministic_key: str,
    ) -> RuntimeObject:
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                created = InMemoryRuntimeObjectStore.create(
                    self, runtime_object, deterministic_key=deterministic_key
                )
                InMemoryRuntimeObjectStore.append_event(self, event)
                return created
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def commit_workflow_execution_transition(
        self,
        workflow_execution_id: str,
        status: str,
        *,
        event: RuntimeObject,
        expected_status: str,
        updated_at: str,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                workflow = self._require(workflow_execution_id)
                if workflow.get("kind") != "WorkflowExecution":
                    raise ValueError("workflow transitions require a WorkflowExecution")
                _validate_workflow_transition_event(workflow_execution_id, status, event)
                InMemoryRuntimeObjectStore.append_event(self, event)
                return InMemoryRuntimeObjectStore.update_status(
                    self, workflow_execution_id, status,
                    expected_status=expected_status, updated_at=updated_at,
                    changes=changes,
                )
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def claim(self, deterministic_key: str, value: RuntimeObject) -> tuple[bool, RuntimeObject]:
        if not deterministic_key:
            raise ValueError("deterministic_key must not be empty")
        if not isinstance(value, Mapping):
            raise TypeError("value must be a mapping")

        with self._lock:
            existing = self._claims.get(deterministic_key)
            if existing is not None:
                return False, _snapshot(existing)
            claimed = deepcopy(dict(value))
            self._claims[deterministic_key] = claimed
            return True, _snapshot(claimed)

    def acquire_lease(self, key: str, owner_id: str, *, now: str, expires_at: str) -> bool:
        with self._lock:
            current = self._leases.get(key)
            if current is not None and current["ownerId"] != owner_id and current["expiresAt"] > now:
                return False
            self._leases[key] = {"ownerId": owner_id, "expiresAt": expires_at}
            return True

    def renew_lease(self, key: str, owner_id: str, *, now: str, expires_at: str) -> bool:
        with self._lock:
            current = self._leases.get(key)
            if current is None or current["ownerId"] != owner_id or current["expiresAt"] <= now:
                return False
            current["expiresAt"] = expires_at
            return True

    def release_lease(self, key: str, owner_id: str) -> bool:
        with self._lock:
            current = self._leases.get(key)
            if current is None or current["ownerId"] != owner_id:
                return False
            del self._leases[key]
            return True

    def update_status_with_lease(
        self, object_id: str, status: str, *, lease_key: str, owner_id: str, now: str,
        expected_status: str | None = None, updated_at: str | None = None,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        with self._lock:
            lease = self._leases.get(lease_key)
            if lease is None or lease["ownerId"] != owner_id or lease["expiresAt"] <= now:
                raise StatusConflictError("execution lease ownership was lost")
            return InMemoryRuntimeObjectStore.update_status(
                self, object_id, status, expected_status=expected_status,
                updated_at=updated_at, changes=changes,
            )

    def claim_task_dispatch(
        self,
        task_execution_id: str,
        owner_id: str,
        *,
        updated_at: str,
    ) -> tuple[bool, RuntimeObject]:
        if not isinstance(owner_id, str) or not owner_id:
            raise ValueError("owner_id must be a non-empty string")
        with self._lock:
            value = self._require(task_execution_id)
            if value.get("kind") != "TaskExecution":
                raise ValueError("dispatch claims require a TaskExecution")
            if value.get("status") != "RUNNING":
                raise StatusConflictError(
                    f"TaskExecution {task_execution_id!r} is not RUNNING"
                )
            dispatch_state = value.get("dispatchState")
            if dispatch_state == "CLAIMED":
                return False, _snapshot(value)
            if dispatch_state != "PENDING":
                raise ValueError(
                    f"TaskExecution {task_execution_id!r} has no pending dispatch"
                )
            workflow = self._objects.get(value.get("workflowExecutionId"), {})
            if workflow.get("activeResumeId"):
                attempts = [self._objects[i] for i in workflow.get("taskExecutionIds", ())]
                for dependency_id in value.get("dependencyTaskExecutionIds", ()):
                    dep = self._objects.get(dependency_id)
                    if dep is None or dep.get("status") != "SUCCEEDED":
                        return False, _snapshot(value)
                    latest = max((t for t in attempts if t.get("taskRef") == dep.get("taskRef")),
                                 key=lambda t: int(t["attempt"]))
                    if latest["id"] != dependency_id:
                        return False, _snapshot(value)
            value["dispatchState"] = "CLAIMED"
            value["dispatchOwnerId"] = owner_id
            value["updatedAt"] = updated_at
            return True, _snapshot(value)

    def wake_approved_task(self, task_execution_id: str, approval_id: str, *, updated_at: str) -> RuntimeObject:
        with self._lock:
            task = self._require(task_execution_id)
            if task.get("kind") != "TaskExecution":
                raise ValueError("approval wake-up requires a TaskExecution")
            if task.get("approvalId") != approval_id:
                return _snapshot(task)
            if task.get("status") not in {"AWAITING_APPROVAL", "PENDING"}:
                return _snapshot(task)
            if task.get("status") == "AWAITING_APPROVAL":
                task["status"] = "PENDING"
            task.pop("dispatchState", None)
            task.pop("dispatchOwnerId", None)
            task["approvalId"] = approval_id
            task["updatedAt"] = updated_at
            return _snapshot(task)

    def bind_approval_request(self, task_execution_id: str, approval_id: str, *, updated_at: str) -> RuntimeObject:
        with self._lock:
            task = self._require(task_execution_id)
            if task.get("kind") != "TaskExecution" or task.get("status") != "AWAITING_APPROVAL":
                raise ValueError("approval requests can bind only to an awaiting TaskExecution")
            task["approvalId"] = approval_id
            task["updatedAt"] = updated_at
            return _snapshot(task)

    def create_approval_request(self, approval: RuntimeObject, *, deterministic_key: str,
                                expected_current_approval_id: str | None,
                                updated_at: str) -> RuntimeObject:
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                persisted = InMemoryRuntimeObjectStore.create(
                    self, approval, deterministic_key=deterministic_key
                )
                task_id = str(persisted["taskExecutionId"])
                task = self._require(task_id)
                if task.get("kind") != "TaskExecution" or task.get("status") != "AWAITING_APPROVAL":
                    raise ValueError("approval requests can bind only to an awaiting TaskExecution")
                current = task.get("approvalId")
                persisted_id = str(persisted["id"])
                if current == persisted_id:
                    return persisted
                if current != expected_current_approval_id:
                    raise StatusConflictError("TaskExecution approval binding changed")
                task["approvalId"] = persisted_id
                task["updatedAt"] = updated_at
                return persisted
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def model_admission(self, operation: Callable[[Any], Any]) -> Any:
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                return operation(_AdmissionView(self))
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def execution_resume(self, operation: Callable[[Any], Any]) -> Any:
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                return operation(_ResumeView(self))
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def mutate_execution_budget(
        self,
        workflow_execution_id: str,
        task_execution_id: str,
        *,
        mutate: Callable[
            [RuntimeObject, RuntimeObject],
            tuple[RuntimeObject, RuntimeObject],
        ],
        updated_at: str,
    ) -> tuple[RuntimeObject, RuntimeObject]:
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                workflow = self._require(workflow_execution_id)
                task = self._require(task_execution_id)
                if workflow.get("kind") != "WorkflowExecution":
                    raise ValueError("budget mutation requires a WorkflowExecution")
                if workflow.get("status") != "RUNNING":
                    raise ValueError("budget WorkflowExecution is not RUNNING")
                if task.get("kind") != "TaskExecution":
                    raise ValueError("budget mutation requires a TaskExecution")
                if task.get("status") != "RUNNING":
                    raise ValueError("budget TaskExecution is not RUNNING")
                if task.get("workflowExecutionId") != workflow_execution_id:
                    raise ValueError("budget TaskExecution belongs to another workflow")
                workflow_changes, task_changes = mutate(
                    _snapshot(workflow), _snapshot(task)
                )
                updated_workflow = InMemoryRuntimeObjectStore.update_status(
                    self,
                    workflow_execution_id,
                    "RUNNING",
                    expected_status="RUNNING",
                    updated_at=updated_at,
                    changes=workflow_changes,
                )
                updated_task = InMemoryRuntimeObjectStore.update_status(
                    self,
                    task_execution_id,
                    "RUNNING",
                    expected_status="RUNNING",
                    updated_at=updated_at,
                    changes=task_changes,
                )
                return updated_workflow, updated_task
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def update_status(
        self,
        object_id: str,
        status: str,
        *,
        expected_status: str | None = None,
        updated_at: str | None = None,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        if not status:
            raise ValueError("status must not be empty")
        change_values = deepcopy(dict(changes or {}))

        with self._lock:
            value = self._require(object_id)
            protected_fields = (
                RUNTIME_IDENTITY_FIELDS
                | STATUS_MANAGED_FIELDS
                | KIND_IDENTITY_FIELDS.get(value["kind"], frozenset())
            )
            protected = protected_fields.intersection(change_values)
            protected |= {
                field
                for field in KIND_WRITE_ONCE_FIELDS.get(value["kind"], frozenset())
                if field in value and field in change_values
            }
            if protected:
                raise ValueError(
                    f"changes cannot replace protected fields: {sorted(protected)!r}"
                )
            current = value.get("status")
            if current is None:
                raise ValueError(f"runtime object {object_id!r} has no status")
            if expected_status is not None and current != expected_status:
                raise StatusConflictError(
                    f"expected status {expected_status!r} for {object_id!r}, found {current!r}"
                )
            if current in TERMINAL_STATUSES:
                if current == status:
                    return _snapshot(value)
                raise ImmutableRuntimeObjectError(
                    f"completed runtime object {object_id!r} is immutable"
                )

            now = updated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            value.update(change_values)
            value["status"] = status
            value["updatedAt"] = now
            if status in TERMINAL_STATUSES:
                value.setdefault("completedAt", now)
            return _snapshot(value)

    def append_event(self, event: RuntimeObject) -> RuntimeObject:
        value = _copy_and_validate(event)
        if value.get("kind") != "ExecutionEvent":
            raise ValueError("append_event requires an ExecutionEvent")
        return InMemoryRuntimeObjectStore.create(
            self, value, deterministic_key=f"execution-event:{value['id']}"
        )

    def commit_task_execution_transition(
        self,
        task_execution_id: str,
        status: str,
        *,
        workflow_execution_id: str,
        event: RuntimeObject,
        expected_status: str,
        updated_at: str,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        """Provide the contract for test stores; durable stores override the checkpoint."""
        with self._lock:
            snapshot = self._memory_snapshot()
            try:
                updated = InMemoryRuntimeObjectStore.update_status(
                    self, task_execution_id, status,
                    expected_status=expected_status, updated_at=updated_at,
                    changes=changes,
                )
                InMemoryRuntimeObjectStore.append_task_execution_id(
                    self, workflow_execution_id, task_execution_id,
                    updated_at=updated_at,
                )
                InMemoryRuntimeObjectStore.append_event(self, event)
                return updated
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def append_task_execution_id(
        self,
        workflow_execution_id: str,
        task_execution_id: str,
        *,
        updated_at: str | None = None,
    ) -> RuntimeObject:
        if not isinstance(task_execution_id, str) or not task_execution_id:
            raise ValueError("task_execution_id must be a non-empty string")
        with self._lock:
            workflow = self._require(workflow_execution_id)
            if workflow.get("kind") != "WorkflowExecution":
                raise ValueError(
                    f"runtime object {workflow_execution_id!r} is not a WorkflowExecution"
                )
            task = self._require(task_execution_id)
            if (
                task.get("kind") != "TaskExecution"
                or task.get("workflowExecutionId") != workflow_execution_id
            ):
                raise ValueError(
                    f"TaskExecution {task_execution_id!r} does not belong to "
                    f"WorkflowExecution {workflow_execution_id!r}"
                )
            task_execution_ids = workflow.setdefault("taskExecutionIds", [])
            if not isinstance(task_execution_ids, list):
                raise ValueError("WorkflowExecution.taskExecutionIds must be an array")
            if task_execution_id not in task_execution_ids:
                if workflow.get("status") in TERMINAL_STATUSES:
                    raise ImmutableRuntimeObjectError(
                        f"completed runtime object {workflow_execution_id!r} is immutable"
                    )
                task_execution_ids.append(task_execution_id)
                workflow["updatedAt"] = updated_at or datetime.now(
                    timezone.utc
                ).isoformat().replace("+00:00", "Z")
            return _snapshot(workflow)

    def get(self, object_id: str) -> RuntimeObject | None:
        with self._lock:
            value = self._objects.get(object_id)
            return _snapshot(value) if value is not None else None

    def get_claim(self, deterministic_key: str) -> RuntimeObject | None:
        with self._lock:
            value = self._claims.get(deterministic_key)
            return _snapshot(value) if value is not None else None

    def list_by_workflow_execution(self, workflow_execution_id: str) -> tuple[RuntimeObject, ...]:
        with self._lock:
            return tuple(
                _snapshot(self._objects[object_id])
                for object_id in self._workflow_index.get(workflow_execution_id, ())
            )

    def list_by_task_execution(self, task_execution_id: str) -> tuple[RuntimeObject, ...]:
        with self._lock:
            return tuple(
                _snapshot(self._objects[object_id])
                for object_id in self._task_execution_index.get(task_execution_id, ())
            )

    def _require(self, object_id: str) -> dict[str, Any]:
        try:
            return self._objects[object_id]
        except KeyError as error:
            raise RuntimeObjectNotFoundError(
                f"runtime object {object_id!r} was not found"
            ) from error

    def _index(self, value: dict[str, Any]) -> None:
        workflow_execution_id = _workflow_execution_id(value)
        if workflow_execution_id is not None:
            self._workflow_index.setdefault(workflow_execution_id, []).append(value["id"])
        task_execution_id = _task_execution_id(value)
        if task_execution_id is not None:
            self._task_execution_index.setdefault(task_execution_id, []).append(value["id"])

    def _memory_snapshot(self) -> tuple[Any, ...]:
        return (
            deepcopy(self._objects), deepcopy(self._deterministic_keys),
            deepcopy(self._claims), deepcopy(self._leases), deepcopy(self._workflow_index),
            deepcopy(self._task_execution_index),
        )

    def _restore_memory_snapshot(self, snapshot: tuple[Any, ...]) -> None:
        (
            self._objects, self._deterministic_keys, self._claims, self._leases,
            self._workflow_index, self._task_execution_index,
        ) = snapshot


class DurableJsonRuntimeObjectStore(InMemoryRuntimeObjectStore):
    """Durable JSON store with a cross-process writer fence and safe checkpoints."""

    supports_atomic_task_transitions = True
    supports_atomic_workflow_transitions = True

    def __init__(self, path: Path | str) -> None:
        super().__init__()
        self._path = Path(path).resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self._path.with_name(f".{self._path.name}.lock")
        with self._lock, self._writer_fence():
            self._cleanup_stale_checkpoints()
            if self._path.exists():
                self._restore()

    def create(
        self, runtime_object: RuntimeObject, *, deterministic_key: str
    ) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.create(
            self, runtime_object, deterministic_key=deterministic_key
        ))

    def create_with_event(
        self,
        runtime_object: RuntimeObject,
        event: RuntimeObject,
        *,
        deterministic_key: str,
    ) -> RuntimeObject:
        def mutation() -> RuntimeObject:
            created = InMemoryRuntimeObjectStore.create(
                self, runtime_object, deterministic_key=deterministic_key
            )
            InMemoryRuntimeObjectStore.append_event(self, event)
            return created
        return self._mutate(mutation)

    def claim(
        self, deterministic_key: str, value: RuntimeObject
    ) -> tuple[bool, RuntimeObject]:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.claim(self, deterministic_key, value))

    def acquire_lease(self, key: str, owner_id: str, *, now: str, expires_at: str) -> bool:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.acquire_lease(
            self, key, owner_id, now=now, expires_at=expires_at
        ))

    def renew_lease(self, key: str, owner_id: str, *, now: str, expires_at: str) -> bool:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.renew_lease(
            self, key, owner_id, now=now, expires_at=expires_at
        ))

    def release_lease(self, key: str, owner_id: str) -> bool:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.release_lease(self, key, owner_id))

    def update_status_with_lease(
        self, object_id: str, status: str, *, lease_key: str, owner_id: str, now: str,
        expected_status: str | None = None, updated_at: str | None = None,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.update_status_with_lease(
            self, object_id, status, lease_key=lease_key, owner_id=owner_id, now=now,
            expected_status=expected_status, updated_at=updated_at, changes=changes,
        ))

    def claim_task_dispatch(
        self,
        task_execution_id: str,
        owner_id: str,
        *,
        updated_at: str,
    ) -> tuple[bool, RuntimeObject]:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.claim_task_dispatch(
            self, task_execution_id, owner_id, updated_at=updated_at
        ))

    def wake_approved_task(self, task_execution_id: str, approval_id: str, *, updated_at: str) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.wake_approved_task(
            self, task_execution_id, approval_id, updated_at=updated_at
        ))

    def bind_approval_request(self, task_execution_id: str, approval_id: str, *, updated_at: str) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.bind_approval_request(
            self, task_execution_id, approval_id, updated_at=updated_at
        ))

    def create_approval_request(self, approval: RuntimeObject, *, deterministic_key: str,
                                expected_current_approval_id: str | None,
                                updated_at: str) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.create_approval_request(
            self, approval, deterministic_key=deterministic_key,
            expected_current_approval_id=expected_current_approval_id,
            updated_at=updated_at,
        ))

    def model_admission(self, operation: Callable[[Any], Any]) -> Any:
        for attempt in range(100):
            try:
                return self._mutate(lambda: InMemoryRuntimeObjectStore.model_admission(self, operation))
            except RuntimeStoreError as error:
                if error.diagnostic.get("category") != "busy" or attempt == 99:
                    raise
                time.sleep(0.02)
        raise AssertionError("unreachable model admission fence retry state")

    def execution_resume(self, operation: Callable[[Any], Any]) -> Any:
        def transaction():
            self._resume_transaction_reads = True
            try:
                return InMemoryRuntimeObjectStore.execution_resume(self, operation)
            finally:
                self._resume_transaction_reads = False
        for attempt in range(100):
            try:
                return self._mutate(transaction)
            except RuntimeStoreError as error:
                if error.diagnostic.get("category") != "busy" or attempt == 99:
                    raise
                time.sleep(0.02)
        raise AssertionError("unreachable resume fence retry state")

    def mutate_execution_budget(
        self,
        workflow_execution_id: str,
        task_execution_id: str,
        *,
        mutate: Callable[
            [RuntimeObject, RuntimeObject],
            tuple[RuntimeObject, RuntimeObject],
        ],
        updated_at: str,
    ) -> tuple[RuntimeObject, RuntimeObject]:
        for attempt in range(100):
            try:
                return self._mutate(
                    lambda: InMemoryRuntimeObjectStore.mutate_execution_budget(
                        self,
                        workflow_execution_id,
                        task_execution_id,
                        mutate=mutate,
                        updated_at=updated_at,
                    )
                )
            except RuntimeStoreError as error:
                if (
                    error.diagnostic.get("category") != "busy"
                    or attempt == 99
                ):
                    raise
                time.sleep(0.02)
        raise AssertionError("unreachable budget fence retry state")

    def update_status(
        self,
        object_id: str,
        status: str,
        *,
        expected_status: str | None = None,
        updated_at: str | None = None,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.update_status(
            self,
                object_id,
                status,
                expected_status=expected_status,
                updated_at=updated_at,
                changes=changes,
            ))

    def append_event(self, event: RuntimeObject) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.append_event(self, event))

    def append_task_execution_id(
        self,
        workflow_execution_id: str,
        task_execution_id: str,
        *,
        updated_at: str | None = None,
    ) -> RuntimeObject:
        return self._mutate(lambda: InMemoryRuntimeObjectStore.append_task_execution_id(
            self,
                workflow_execution_id,
                task_execution_id,
                updated_at=updated_at,
            ))

    def commit_task_execution_transition(
        self,
        task_execution_id: str,
        status: str,
        *,
        workflow_execution_id: str,
        event: RuntimeObject,
        expected_status: str,
        updated_at: str,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        def mutation() -> RuntimeObject:
            updated = InMemoryRuntimeObjectStore.update_status(
                self, task_execution_id, status, expected_status=expected_status,
                updated_at=updated_at, changes=changes,
            )
            InMemoryRuntimeObjectStore.append_task_execution_id(
                self, workflow_execution_id, task_execution_id, updated_at=updated_at,
            )
            InMemoryRuntimeObjectStore.append_event(self, event)
            return updated

        return self._mutate(mutation)

    def commit_workflow_execution_transition(
        self,
        workflow_execution_id: str,
        status: str,
        *,
        event: RuntimeObject,
        expected_status: str,
        updated_at: str,
        changes: RuntimeObject | None = None,
    ) -> RuntimeObject:
        def mutation() -> RuntimeObject:
            workflow = InMemoryRuntimeObjectStore.get(self, workflow_execution_id)
            if workflow is None or workflow.get("kind") != "WorkflowExecution":
                raise ValueError("workflow transitions require a WorkflowExecution")
            _validate_workflow_transition_event(workflow_execution_id, status, event)
            InMemoryRuntimeObjectStore.append_event(self, event)
            return InMemoryRuntimeObjectStore.update_status(
                self, workflow_execution_id, status,
                expected_status=expected_status, updated_at=updated_at,
                changes=changes,
            )

        return self._mutate(mutation)

    def get(self, object_id: str) -> RuntimeObject | None:
        return self._read(lambda: InMemoryRuntimeObjectStore.get(self, object_id))

    def get_claim(self, deterministic_key: str) -> RuntimeObject | None:
        return self._read(lambda: InMemoryRuntimeObjectStore.get_claim(self, deterministic_key))

    def list_by_workflow_execution(self, workflow_execution_id: str) -> tuple[RuntimeObject, ...]:
        return self._read(lambda: InMemoryRuntimeObjectStore.list_by_workflow_execution(self, workflow_execution_id))

    def list_by_task_execution(self, task_execution_id: str) -> tuple[RuntimeObject, ...]:
        return self._read(lambda: InMemoryRuntimeObjectStore.list_by_task_execution(self, task_execution_id))

    def _restore(self) -> None:
        try:
            encoded = self._path.read_text(encoding="utf-8")
        except UnicodeError as error:
            raise RuntimeStoreError(
                "durable runtime checkpoint is invalid",
                diagnostic={
                    "operation": "restore", "phase": "read",
                    "category": "invalid_checkpoint",
                },
                internal_error=error,
            ) from None
        except OSError as error:
            raise RuntimeStoreError(
                "durable runtime checkpoint could not be read",
                diagnostic=_persistence_diagnostic("restore", "read", error),
                internal_error=error,
            ) from None
        try:
            payload = json.loads(encoded)
            objects = payload["objects"]
            deterministic_keys = payload["deterministicKeys"]
            claims = payload["claims"]
            leases = payload.get("leases", {})
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise RuntimeStoreError(
                "durable runtime checkpoint is invalid",
                diagnostic={"operation": "restore", "phase": "read", "category": "invalid_checkpoint"},
                internal_error=error,
            ) from None
        invalid_checkpoint = {
            "operation": "restore", "phase": "read",
            "category": "invalid_checkpoint",
        }
        if not all(isinstance(item, dict) for item in (objects, deterministic_keys, claims, leases)):
            raise RuntimeStoreError(
                "durable runtime checkpoint is invalid",
                diagnostic=invalid_checkpoint,
            )
        object_order = payload.get("objectOrder", list(objects))
        if (
            not isinstance(object_order, list)
            or not all(isinstance(item, str) for item in object_order)
            or len(object_order) != len(set(object_order))
            or set(object_order) != set(objects)
        ):
            raise RuntimeStoreError(
                "durable runtime checkpoint is invalid",
                diagnostic=invalid_checkpoint,
            )
        self._objects = {
            object_id: _copy_and_validate(objects[object_id])
            for object_id in object_order
        }
        self._deterministic_keys = {
            str(key): str(value) for key, value in deterministic_keys.items()
        }
        self._claims = {
            str(key): deepcopy(value) for key, value in claims.items()
        }
        self._leases = {
            str(key): {"ownerId": str(value["ownerId"]), "expiresAt": str(value["expiresAt"])}
            for key, value in leases.items()
            if isinstance(value, Mapping) and "ownerId" in value and "expiresAt" in value
        }
        self._workflow_index.clear()
        self._task_execution_index.clear()
        for value in self._objects.values():
            self._index(value)

    def _checkpoint(self) -> None:
        payload = {
            "objects": self._objects,
            "objectOrder": list(self._objects),
            "deterministicKeys": self._deterministic_keys,
            "claims": self._claims,
            "leases": self._leases,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        temporary: Path | None = None
        phase = "temporary_create"
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=f".{self._path.name}.", suffix=".tmp",
                dir=self._path.parent, delete=False,
            ) as stream:
                temporary = Path(stream.name)
                phase = "temporary_write"
                stream.write(encoded.encode("utf-8"))
                stream.flush()
                phase = "file_sync"
                os.fsync(stream.fileno())
            phase = "replace"
            os.replace(temporary, self._path)
            temporary = None
            phase = "directory_sync"
            self._sync_directory()
        except OSError as error:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            raise RuntimeStoreError(
                "durable runtime checkpoint persistence failed",
                diagnostic=_persistence_diagnostic("checkpoint", phase, error),
                internal_error=error,
            ) from None

    def _mutate(self, operation: Callable[[], Any]) -> Any:
        with self._lock, self._writer_fence():
            if self._path.exists():
                self._restore()
            snapshot = self._memory_snapshot()
            try:
                result = operation()
                self._checkpoint()
                return result
            except RuntimeStoreError as error:
                if not error.diagnostic.get("phase") == "directory_sync":
                    self._restore_memory_snapshot(snapshot)
                raise
            except Exception:
                self._restore_memory_snapshot(snapshot)
                raise

    def _read(self, operation: Callable[[], Any]) -> Any:
        with self._lock:
            if getattr(self, "_resume_transaction_reads", False):
                # Artifact/workspace validators share the transaction's already
                # fenced snapshot. Reacquiring an OS fence is not reentrant.
                return operation()
            with self._writer_fence():
                if self._path.exists():
                    self._restore()
                return operation()

    def _cleanup_stale_checkpoints(self) -> None:
        pattern = f".{self._path.name}.*.tmp"
        try:
            for candidate in self._path.parent.glob(pattern):
                try:
                    candidate.unlink(missing_ok=True)
                except OSError as error:
                    raise RuntimeStoreError(
                        "stale runtime checkpoint could not be removed",
                        diagnostic=_persistence_diagnostic(
                            "checkpoint_cleanup", "remove", error
                        ),
                        internal_error=error,
                    ) from None
        except OSError as error:
            raise RuntimeStoreError(
                "stale runtime checkpoints could not be enumerated",
                diagnostic=_persistence_diagnostic(
                    "checkpoint_cleanup", "enumerate", error
                ),
                internal_error=error,
            ) from None

    @contextmanager
    def _writer_fence(self):
        handle = None
        descriptor: int | None = None
        phase = "open"
        try:
            descriptor = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            handle = os.fdopen(descriptor, "r+b")
            descriptor = None
            phase = "acquire"
            _lock_file(handle)
        except OSError as error:
            diagnostic_error = error
            diagnostic_phase = phase
            try:
                if handle is not None:
                    handle.close()
                elif descriptor is not None:
                    os.close(descriptor)
            except OSError as cleanup_error:
                diagnostic_error = cleanup_error
                diagnostic_phase = "cleanup"
            raise RuntimeStoreError(
                "durable runtime writer fence could not be acquired",
                diagnostic=_persistence_diagnostic(
                    "writer_fence", diagnostic_phase, diagnostic_error,
                    lock_contention=diagnostic_phase == "acquire" and os.name == "nt",
                ),
                internal_error=diagnostic_error,
            ) from None
        try:
            yield
        except BaseException:
            _release_file_lock(handle, suppress_errors=True)
            raise
        release_error = _release_file_lock(handle, suppress_errors=False)
        if release_error is not None:
            raise RuntimeStoreError(
                "durable runtime writer fence could not be released",
                diagnostic=_persistence_diagnostic(
                    "writer_fence", "release", release_error
                ),
                internal_error=release_error,
            ) from None

    def _sync_directory(self) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(self._path.parent, os.O_RDONLY)
        try:
            _sync_directory_descriptor(descriptor)
        finally:
            os.close(descriptor)


def _sync_directory_descriptor(descriptor: int) -> None:
    """Sync a directory unless its filesystem documents no such operation."""
    try:
        os.fsync(descriptor)
    except OSError as error:
        unsupported = {
            errno.EINVAL,
            getattr(errno, "ENOTSUP", errno.EINVAL),
            getattr(errno, "EOPNOTSUPP", errno.EINVAL),
        }
        if error.errno not in unsupported:
            raise


def _persistence_diagnostic(
    operation: str,
    phase: str,
    error: OSError,
    *,
    lock_contention: bool = False,
) -> dict[str, Any]:
    """Return bounded diagnostics without serializing host paths or exception text."""
    category_by_errno = {
        errno.EACCES: "permission_denied",
        errno.EPERM: "permission_denied",
        errno.ENOSPC: "no_space",
        errno.EROFS: "read_only",
        errno.EBUSY: "busy",
        errno.EEXIST: "collision",
        errno.EIO: "io_error",
    }
    number = getattr(error, "errno", None)
    category = (
        "busy"
        if lock_contention and number in {errno.EACCES, errno.EAGAIN}
        else category_by_errno.get(number, "os_error")
    )
    return {
        "operation": operation,
        "phase": phase,
        "category": category,
        "errno": number if isinstance(number, int) and number >= 0 else None,
    }


def _lock_file(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    import fcntl
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock_file(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _release_file_lock(handle: Any, *, suppress_errors: bool) -> OSError | None:
    error: OSError | None = None
    try:
        _unlock_file(handle)
    except OSError as candidate:
        error = candidate
    try:
        handle.close()
    except OSError as candidate:
        if error is None:
            error = candidate
    return None if suppress_errors else error


def _copy_and_validate(runtime_object: RuntimeObject) -> dict[str, Any]:
    if not isinstance(runtime_object, Mapping):
        raise TypeError("runtime_object must be a mapping")
    value = deepcopy(dict(runtime_object))
    object_id = value.get("id")
    kind = value.get("kind")
    if not isinstance(object_id, str) or not object_id:
        raise ValueError("runtime_object.id must be a non-empty string")
    if not isinstance(kind, str) or not kind:
        raise ValueError("runtime_object.kind must be a non-empty string")
    return value


def _validate_workflow_transition_event(
    workflow_execution_id: str,
    status: str,
    event: RuntimeObject,
) -> None:
    if not isinstance(event, Mapping) or event.get("kind") != "ExecutionEvent":
        raise ValueError("workflow transitions require an ExecutionEvent")
    subject = event.get("subject")
    provenance = event.get("provenance")
    if (
        not isinstance(subject, Mapping)
        or subject.get("kind") != "WorkflowExecution"
        or subject.get("id") != workflow_execution_id
        or not isinstance(provenance, Mapping)
        or provenance.get("workflowExecutionId") != workflow_execution_id
    ):
        raise ValueError("ExecutionEvent must belong to the transitioning WorkflowExecution")
    expected_event = {
        "RUNNING": "WorkflowExecutionStarted",
        "SUCCEEDED": "WorkflowExecutionCompleted",
        "FAILED": "WorkflowExecutionFailed",
        "CANCELLED": "WorkflowExecutionCancelled",
    }.get(status)
    payload = event.get("payload")
    if (
        expected_event is None
        or event.get("eventType") != expected_event
        or not isinstance(payload, Mapping)
        or payload.get("status") != status
    ):
        raise ValueError("ExecutionEvent type and status must match the WorkflowExecution transition")
    failure_class = payload.get("failureClass")
    valid_failure_classes = {
        "RECOVERABLE", "CONFIGURATION", "EVALUATION", "POLICY", "PERMANENT",
    }
    if status == "FAILED" and failure_class not in valid_failure_classes:
        raise ValueError("WorkflowExecutionFailed requires a valid failure class")
    if status != "FAILED" and failure_class is not None:
        raise ValueError("successful WorkflowExecution transitions must not contain a failure class")


def _workflow_execution_id(value: RuntimeObject) -> str | None:
    if value.get("kind") == "WorkflowExecution":
        candidate = value.get("id")
    else:
        candidate = value.get("workflowExecutionId")
        if candidate is None:
            provenance = value.get("provenance")
            if isinstance(provenance, Mapping):
                candidate = provenance.get("workflowExecutionId")
    return candidate if isinstance(candidate, str) else None


def _task_execution_id(value: RuntimeObject) -> str | None:
    candidate = value.get("taskExecutionId")
    if candidate is None:
        provenance = value.get("provenance")
        if isinstance(provenance, Mapping):
            candidate = provenance.get("taskExecutionId")
    return candidate if isinstance(candidate, str) else None


def _snapshot(value: dict[str, Any]) -> RuntimeObject:
    # A deep copy prevents callers from mutating stored evidence through aliases.
    return MappingProxyType(deepcopy(value))


class _AdmissionView:
    """Transaction-local operations without reacquiring the file writer fence."""

    def __init__(self, store: InMemoryRuntimeObjectStore) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Any:
        if name not in {"get", "get_claim", "create", "update_status", "mutate_execution_budget"}:
            raise AttributeError(name)
        method = getattr(InMemoryRuntimeObjectStore, name)
        return lambda *args, **kwargs: method(self._store, *args, **kwargs)


class _ResumeView(_AdmissionView):
    """Only the resume transaction can reopen a root with a retained snapshot."""

    def __getattr__(self, name: str) -> Any:
        if name in {"list_by_workflow_execution", "list_by_task_execution", "append_task_execution_id", "append_event"}:
            method = getattr(InMemoryRuntimeObjectStore, name)
            return lambda *args, **kwargs: method(self._store, *args, **kwargs)
        return super().__getattr__(name)

    def reopen(self, workflow_id: str, record: RuntimeObject) -> RuntimeObject:
        workflow = self._store._require(workflow_id)
        if (workflow.get("kind") != "WorkflowExecution" or workflow.get("status") not in {"RUNNING", "PENDING", "FAILED", "SUCCEEDED"}
                or dict(workflow) != record.get("priorWorkflow")):
            raise StatusConflictError("resume root snapshot does not match the current workflow")
        # The immutable resume object preserves the complete previous terminal
        # state. Ordinary update_status still cannot reopen terminal objects.
        workflow.pop("failure", None)
        workflow.pop("completedAt", None)
        workflow.setdefault("startedAt", record["createdAt"])
        workflow.update(status="RUNNING", updatedAt=record["createdAt"], activeResumeId=record["id"],
                        resumeIds=[*workflow.get("resumeIds", ()), record["id"]])
        return _snapshot(workflow)
