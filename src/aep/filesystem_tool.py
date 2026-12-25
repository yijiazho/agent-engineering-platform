"""Workspace-confined Filesystem Tool adapter and invocation evidence."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from time import monotonic, sleep
from threading import RLock
from typing import Any, BinaryIO, Callable
from uuid import uuid4

from aep.runtime_store import RuntimeObject, RuntimeObjectStore
from aep.observability import bind_correlation
from aep.tool_side_effects import (
    SideEffectClass,
    derive_mutation_state,
    side_effect_class_record,
)
from aep.tool_runtime import (
    AuthorizationHook,
    JsonSchemaToolValidator,
    ToolAdapter,
    ToolExecution,
    ToolFailureClass,
    ToolMetrics,
    ToolRequest,
    ToolResult,
    ToolResultStatus,
    ToolSchemaValidationError,
    invoke_tool,
)


FILESYSTEM_INPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "oneOf": [
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["operation", "path"],
            "properties": {
                "operation": {"const": "read"},
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                "maxBytes": {"type": "integer", "minimum": 1},
            },
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["operation", "path", "content"],
            "properties": {
                "operation": {"const": "write"},
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                "content": {"type": "string"},
            },
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "operation", "path", "content", "expectedExists", "expectedSha256",
                "expectedMode",
            ],
            "properties": {
                "operation": {"const": "compare_write"},
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                "content": {"type": "string"},
                "expectedExists": {"type": "boolean"},
                "expectedSha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "expectedMode": {"type": ["integer", "null"], "minimum": 0, "maximum": 4095},
                "mode": {"type": "integer", "minimum": 0, "maximum": 4095},
            },
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["operation", "path", "expectedExists", "expectedSha256", "expectedMode"],
            "properties": {
                "operation": {"const": "compare_delete"},
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                "expectedExists": {"const": True},
                "expectedSha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "expectedMode": {"type": "integer", "minimum": 0, "maximum": 4095},
            },
        },
    ],
}

FILESYSTEM_OUTPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "oneOf": [
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["operation", "path", "content", "sizeBytes", "sha256", "mode"],
            "properties": {
                "operation": {"const": "read"},
                "path": {"type": "string"},
                "content": {"type": "string"},
                "sizeBytes": {"type": "integer", "minimum": 0},
                "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "mode": {"type": "integer", "minimum": 0, "maximum": 4095},
            },
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["operation", "path", "bytesWritten", "sha256"],
            "properties": {
                "operation": {"enum": ["write", "compare_write", "compare_delete"]},
                "path": {"type": "string"},
                "bytesWritten": {"type": "integer", "minimum": 0},
                "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            },
        },
    ],
}

TRUSTED_REPOSITORY_READ_CALLERS = frozenset(
    {"ContextBuilder", "TaskExecution", "WorkflowRuntime"}
)
INVOCATION_REPLAY_WAIT_SECONDS = 10.0
MUTATION_PREIMAGE_MAX_BYTES = 128_000


class FilesystemBoundaryError(ValueError):
    """Raised when a requested path is not confined to the workspace."""


class FilesystemInvocationIdentityConflictError(ValueError):
    """Raised when an invocation id is reused for different immutable inputs."""


class FilesystemInvocationInProgressError(RuntimeError):
    """Raised when an identical invocation does not reach terminal state in time."""


class _FilesystemPreimage:
    def __init__(self, *, path: str, exists: bool, content: bytes, mode: int | None) -> None:
        self.path = path
        self.exists = exists
        self.content = content
        self.mode = mode


class _CompletedExecution(ToolExecution):
    def __init__(self, result: ToolResult) -> None:
        self._result = result

    def wait(self, timeout_ms: int) -> ToolResult:
        return self._result

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    def cleanup(self) -> None:
        return None


class FilesystemToolAdapter(ToolAdapter):
    """Execute UTF-8 file reads and writes inside one configured workspace."""

    def __init__(
        self,
        workspace: Path | str,
        *,
        handle_path_resolver: Callable[[int], Path] | None = None,
        before_open: Callable[[Path, str], None] | None = None,
    ) -> None:
        candidate = Path(workspace)
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as error:
            raise ValueError(f"workspace does not exist: {candidate}") from error
        if not resolved.is_dir():
            raise ValueError(f"workspace is not a directory: {resolved}")
        self._workspace = resolved
        self._logs: dict[str, Mapping[str, Any]] = {}
        self._handle_path_resolver = handle_path_resolver or _open_handle_path
        self._before_open = before_open
        self._mutation_lock = RLock()

    @property
    def workspace(self) -> Path:
        return self._workspace

    def get_log(self, logs_ref: str) -> Mapping[str, Any] | None:
        value = self._logs.get(logs_ref)
        return dict(value) if value is not None else None

    def start(self, request: ToolRequest) -> ToolExecution:
        if request.input.get("operation") in {"write", "compare_write", "compare_delete"}:
            with self._mutation_lock:
                return self._start(request)
        return self._start(request)

    def _start(self, request: ToolRequest) -> ToolExecution:
        started_at = datetime.now(UTC)
        started_clock = monotonic()
        operation = request.input["operation"]
        relative_path = request.input["path"]

        if operation in {"write", "compare_write", "compare_delete"} and "filesystem.write" not in request.capabilities:
            return _CompletedExecution(
                self._failure(
                    started_at,
                    started_clock,
                    operation,
                    relative_path,
                    ToolFailureClass.POLICY,
                    "write requires the filesystem.write capability",
                )
            )
        if operation == "read" and "filesystem.read" not in request.capabilities:
            return _CompletedExecution(
                self._failure(
                    started_at,
                    started_clock,
                    operation,
                    relative_path,
                    ToolFailureClass.POLICY,
                    "read requires the filesystem.read capability",
                )
            )
        if (
            operation == "read"
            and request.caller.kind not in TRUSTED_REPOSITORY_READ_CALLERS
        ):
            return _CompletedExecution(
                self._failure(
                    started_at,
                    started_clock,
                    operation,
                    relative_path,
                    ToolFailureClass.POLICY,
                    "repository reads are restricted to trusted Context Builder "
                    "or control-plane callers",
                )
            )

        try:
            relative, normalized_path = self._validate_path(relative_path)
            if self._before_open is not None:
                self._before_open(self._workspace / relative, operation)
            if operation == "read":
                with self._open_confined(relative, operation) as stream:
                    max_bytes = request.input.get("maxBytes", 4 * 1024 * 1024)
                    encoded = stream.read(max_bytes + 1)
                    mode = stat.S_IMODE(os.fstat(stream.fileno()).st_mode)
                if len(encoded) > max_bytes:
                    raise FilesystemBoundaryError(
                        f"read exceeds maxBytes for {normalized_path}"
                    )
                content = encoded.decode("utf-8")
                output = {
                    "operation": "read",
                    "path": normalized_path,
                    "content": content,
                    "sizeBytes": len(encoded),
                    "sha256": sha256(encoded).hexdigest(),
                }
                output["mode"] = mode
            elif operation == "compare_delete":
                with self._open_confined(relative, "compare_delete") as stream:
                    current = stream.read()
                    current_stat = os.fstat(stream.fileno())
                    if sha256(current).hexdigest() != request.input["expectedSha256"]:
                        raise FilesystemBoundaryError(
                            f"compare-delete preimage digest mismatch for {normalized_path}"
                        )
                    if stat.S_IMODE(current_stat.st_mode) != request.input["expectedMode"]:
                        raise FilesystemBoundaryError(
                            f"compare-delete preimage mode mismatch for {normalized_path}"
                        )
                    self._delete_confined(relative, stream.fileno(), current_stat)
                output = {
                    "operation": operation,
                    "path": normalized_path,
                    "bytesWritten": 0,
                    "sha256": sha256(b"").hexdigest(),
                }
            else:
                content = request.input["content"]
                encoded = content.encode("utf-8")
                open_operation = "write"
                if operation == "compare_write":
                    expected_exists = request.input["expectedExists"]
                    expected_digest = request.input["expectedSha256"]
                    expected_mode = request.input["expectedMode"]
                    if not expected_exists and expected_digest != sha256(b"").hexdigest():
                        raise FilesystemBoundaryError(
                            f"compare-write absent preimage digest mismatch for {normalized_path}"
                        )
                    if (expected_mode is None) != (not expected_exists):
                        raise FilesystemBoundaryError(
                            f"compare-write expectedMode does not match existence for {normalized_path}"
                        )
                    open_operation = (
                        "compare_write_existing" if expected_exists else "compare_write_new"
                    )
                current = b""
                created_stat: os.stat_result | None = None
                try:
                    with self._open_confined(relative, open_operation) as stream:
                        if operation == "compare_write" and not expected_exists:
                            created_stat = os.fstat(stream.fileno())
                        if operation == "compare_write" and expected_exists:
                            current = stream.read()
                            if sha256(current).hexdigest() != expected_digest:
                                raise FilesystemBoundaryError(
                                    f"compare-write preimage digest mismatch for {normalized_path}"
                                )
                            if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) != expected_mode:
                                raise FilesystemBoundaryError(
                                    f"compare-write preimage mode mismatch for {normalized_path}"
                                )
                        stream.seek(0)
                        stream.truncate(0)
                        stream.write(encoded)
                        stream.flush()
                        os.fsync(stream.fileno())
                        if "mode" in request.input:
                            self._set_handle_mode(stream.fileno(), request.input["mode"])
                except OSError:
                    if operation == "compare_write" and expected_exists:
                        with self._open_confined(relative, "compare_write_existing") as restore:
                            restore.seek(0)
                            restore.truncate(0)
                            restore.write(current)
                            restore.flush()
                            os.fsync(restore.fileno())
                    elif operation == "compare_write":
                        try:
                            with self._open_confined(relative, "compare_delete") as cleanup:
                                cleanup_stat = os.fstat(cleanup.fileno())
                                if created_stat is None or (
                                    cleanup_stat.st_dev, cleanup_stat.st_ino
                                ) != (created_stat.st_dev, created_stat.st_ino):
                                    raise FilesystemBoundaryError(
                                        f"failed-write cleanup entry changed for {normalized_path}"
                                    )
                                self._delete_confined(relative, cleanup.fileno(), cleanup_stat)
                        except FileNotFoundError:
                            pass
                    raise
                output = {
                    "operation": operation,
                    "path": normalized_path,
                    "bytesWritten": len(encoded),
                    "sha256": sha256(encoded).hexdigest(),
                }
        except FilesystemBoundaryError as error:
            result = self._failure(
                started_at,
                started_clock,
                operation,
                relative_path,
                ToolFailureClass.BOUNDARY,
                str(error),
            )
        except FileNotFoundError:
            result = self._failure(
                started_at,
                started_clock,
                operation,
                relative_path,
                ToolFailureClass.NOT_FOUND,
                f"file was not found: {relative_path}",
            )
        except (OSError, UnicodeError) as error:
            result = self._failure(
                started_at,
                started_clock,
                operation,
                relative_path,
                ToolFailureClass.IO,
                f"I/O failed for {relative_path}: {type(error).__name__}",
            )
        else:
            completed_at = datetime.now(UTC)
            logs_ref = self._record_log(
                {
                    "operation": operation,
                    "path": normalized_path,
                    "status": "SUCCEEDED",
                }
            )
            result = ToolResult(
                status=ToolResultStatus.SUCCEEDED,
                output=output,
                logs_ref=logs_ref,
                metrics=ToolMetrics(
                    duration_ms=max(0, round((monotonic() - started_clock) * 1000))
                ),
                started_at=_timestamp(started_at),
                completed_at=_timestamp(completed_at),
            )
        return _CompletedExecution(result)

    def _capture_preimage(self, request: ToolRequest) -> _FilesystemPreimage | None:
        if request.input.get("operation") not in {"write", "compare_write", "compare_delete"}:
            return None
        relative, normalized = self._validate_path(request.input["path"])
        try:
            with self._open_confined(relative, "read") as stream:
                content = stream.read(MUTATION_PREIMAGE_MAX_BYTES + 1)
                if len(content) > MUTATION_PREIMAGE_MAX_BYTES:
                    raise FilesystemBoundaryError(
                        f"mutation preimage exceeds {MUTATION_PREIMAGE_MAX_BYTES} bytes for {normalized}"
                    )
                mode = stat.S_IMODE(os.fstat(stream.fileno()).st_mode)
        except FileNotFoundError:
            return _FilesystemPreimage(path=normalized, exists=False, content=b"", mode=None)
        return _FilesystemPreimage(path=normalized, exists=True, content=content, mode=mode)

    def _restore_preimage(self, preimage: _FilesystemPreimage) -> None:
        relative, _ = self._validate_path(preimage.path)
        if not preimage.exists:
            try:
                with self._open_confined(relative, "compare_delete") as stream:
                    checked_stat = os.fstat(stream.fileno())
                    self._delete_confined(relative, stream.fileno(), checked_stat)
            except FileNotFoundError:
                return
            return
        operation = "compare_write_existing"
        try:
            stream = self._open_confined(relative, operation)
        except FileNotFoundError:
            stream = self._open_confined(relative, "compare_write_new")
        with stream:
            stream.seek(0)
            stream.truncate(0)
            stream.write(preimage.content)
            stream.flush()
            os.fsync(stream.fileno())
            if preimage.mode is not None:
                self._set_handle_mode(stream.fileno(), preimage.mode)

    def _set_handle_mode(self, descriptor: int, mode: int) -> None:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, mode)
        else:
            os.chmod(self._handle_path_resolver(descriptor), mode)

    def _delete_confined(
        self, relative: Path, descriptor: int, checked_stat: os.stat_result
    ) -> None:
        """Delete the checked entry without resolving its parent by pathname again."""

        if os.name == "nt":
            _windows_delete_open_descriptor(descriptor)
            return
        if os.unlink not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
            raise FilesystemBoundaryError(
                "platform does not provide confined relative deletion"
            )
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root_descriptor = os.open(self._workspace, directory_flags)
        parent_descriptor = root_descriptor
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, directory_flags, dir_fd=parent_descriptor)
                if parent_descriptor != root_descriptor:
                    os.close(parent_descriptor)
                parent_descriptor = child
            entry_stat = os.stat(
                relative.name, dir_fd=parent_descriptor, follow_symlinks=False
            )
            if (entry_stat.st_dev, entry_stat.st_ino) != (
                checked_stat.st_dev,
                checked_stat.st_ino,
            ):
                raise FilesystemBoundaryError(
                    f"compare-delete directory entry changed for {relative.as_posix()}"
                )
            os.unlink(relative.name, dir_fd=parent_descriptor)
        finally:
            if parent_descriptor != root_descriptor:
                os.close(parent_descriptor)
            os.close(root_descriptor)

    def _validate_path(self, raw_path: str) -> tuple[Path, str]:
        relative = Path(raw_path)
        if (
            relative.anchor
            or not relative.parts
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise FilesystemBoundaryError(
                f"path must be workspace-relative without traversal: {raw_path}"
            )
        return relative, relative.as_posix()

    def _open_confined(self, relative: Path, operation: str) -> BinaryIO:
        try:
            if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
                descriptor = self._open_from_pinned_workspace(relative, operation)
            elif os.name == "nt":
                descriptor = _windows_open_relative(
                    self._workspace,
                    relative,
                    operation,
                    self._verify_open_handle,
                )
            else:
                raise FilesystemBoundaryError(
                    "platform does not provide confined relative file opens"
                )
        except OSError as error:
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise FilesystemBoundaryError(
                    f"path contains a symlink or non-directory component: {relative}"
                ) from None
            raise
        return os.fdopen(descriptor, "rb" if operation == "read" else "r+b")

    def _open_from_pinned_workspace(self, relative: Path, operation: str) -> int:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root_descriptor = os.open(self._workspace, directory_flags)
        directory_descriptor = root_descriptor
        try:
            for part in relative.parts[:-1]:
                try:
                    child = os.open(
                        part,
                        directory_flags,
                        dir_fd=directory_descriptor,
                    )
                except FileNotFoundError:
                    if operation not in {"write", "compare_write_new"}:
                        raise
                    os.mkdir(part, 0o700, dir_fd=directory_descriptor)
                    child = os.open(
                        part,
                        directory_flags,
                        dir_fd=directory_descriptor,
                    )
                if directory_descriptor != root_descriptor:
                    os.close(directory_descriptor)
                directory_descriptor = child
            flags = os.O_NOFOLLOW
            if operation == "read":
                flags |= os.O_RDONLY
            elif operation in {"compare_write_existing", "compare_delete"}:
                flags |= os.O_RDWR
            elif operation == "compare_write_new":
                flags |= os.O_RDWR | os.O_CREAT | os.O_EXCL
            else:
                flags |= os.O_RDWR | os.O_CREAT
            descriptor = os.open(
                relative.name,
                flags,
                0o600,
                dir_fd=directory_descriptor,
            )
            self._verify_open_handle(descriptor)
            return descriptor
        finally:
            if directory_descriptor != root_descriptor:
                os.close(directory_descriptor)
            os.close(root_descriptor)

    def _verify_open_handle(self, descriptor: int) -> None:
        opened_path = self._handle_path_resolver(descriptor)
        if not opened_path.is_relative_to(self._workspace):
            raise FilesystemBoundaryError(
                "opened file handle resolves outside configured workspace"
            )

    def _failure(
        self,
        started_at: datetime,
        started_clock: float,
        operation: str,
        path: str,
        failure_class: ToolFailureClass,
        message: str,
    ) -> ToolResult:
        completed_at = datetime.now(UTC)
        logs_ref = self._record_log(
            {
                "operation": operation,
                "path": path,
                "status": "FAILED",
                "failureClass": failure_class.value,
                "message": message,
            }
        )
        return ToolResult(
            status=ToolResultStatus.FAILED,
            output=None,
            logs_ref=logs_ref,
            metrics=ToolMetrics(
                duration_ms=max(0, round((monotonic() - started_clock) * 1000))
            ),
            started_at=_timestamp(started_at),
            completed_at=_timestamp(completed_at),
            failure_class=failure_class,
            failure_message=message,
        )

    def _record_log(self, value: Mapping[str, Any]) -> str:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        address = f"sha256:{sha256(payload).hexdigest()}"
        self._logs[address] = dict(value)
        return address


class FilesystemTool:
    """Run the adapter through Tool Runtime and persist ToolInvocation evidence."""

    def __init__(self, workspace: Path | str, store: RuntimeObjectStore) -> None:
        self.adapter = FilesystemToolAdapter(workspace)
        self._store = store
        self._validator = JsonSchemaToolValidator(
            FILESYSTEM_INPUT_SCHEMA, FILESYSTEM_OUTPUT_SCHEMA
        )

    def invoke(
        self,
        *,
        invocation_id: str,
        task_execution_id: str,
        request: ToolRequest,
        authorize: AuthorizationHook,
        policy_decision_id: str | None = None,
    ) -> tuple[ToolResult, RuntimeObject]:
        bind_correlation(request.correlation, task_execution_id=task_execution_id)
        fingerprint = _request_fingerprint(
            task_execution_id, request, policy_decision_id
        )
        owner_token = str(uuid4())
        started_at = _timestamp(datetime.now(UTC))
        pending = _pending_invocation_record(
            invocation_id,
            task_execution_id,
            request,
            fingerprint,
            policy_decision_id,
            started_at,
            owner_token,
        )
        created = self._store.create(
            pending,
            deterministic_key=f"filesystem-tool-invocation:{invocation_id}",
        )
        if created.get("requestFingerprint") != fingerprint:
            raise FilesystemInvocationIdentityConflictError(
                f"invocation id {invocation_id!r} is already bound to different "
                "immutable request inputs"
            )
        if created.get("ownerToken") != owner_token:
            if created.get("status") in {"SUCCEEDED", "FAILED"}:
                return _result_from_invocation(created), created
            prior = self._await_terminal_invocation(invocation_id)
            return _result_from_invocation(prior), prior
        try:
            self._validator.validate_input(request.input)
        except ToolSchemaValidationError:
            authorized: bool | None = None
            authorization_failure = None
        else:
            try:
                authorized = authorize(request)
            except Exception as error:
                authorized = None
                authorization_failure = _unexpected_failure(started_at, error)
            else:
                authorization_failure = None
        with self.adapter._mutation_lock:
            preimage = None
            capture_failure = None
            if authorized:
                try:
                    preimage = self.adapter._capture_preimage(request)
                except (FilesystemBoundaryError, OSError, UnicodeError) as error:
                    capture_failure = _preimage_failure(started_at, error)
            try:
                if authorization_failure is not None:
                    result = authorization_failure
                elif capture_failure is not None:
                    result = capture_failure
                else:
                    result = invoke_tool(
                        request,
                        validator=self._validator,
                        authorize=(
                            authorize
                            if authorized is None
                            else lambda _request: authorized
                        ),
                        adapter=self.adapter,
                    )
            except Exception as error:
                result = _unexpected_failure(started_at, error)
            status = (
                "SUCCEEDED"
                if result.status is ToolResultStatus.SUCCEEDED
                else "FAILED"
            )
            try:
                persisted = self._store.update_status(
                    invocation_id,
                    status,
                    expected_status="PENDING",
                    updated_at=result.completed_at,
                    changes=_terminal_invocation_changes(result),
                )
            except Exception:
                if result.status is ToolResultStatus.SUCCEEDED and preimage is not None:
                    self.adapter._restore_preimage(preimage)
                raise
        return result, persisted

    def _await_terminal_invocation(self, invocation_id: str) -> RuntimeObject:
        deadline = monotonic() + INVOCATION_REPLAY_WAIT_SECONDS
        while monotonic() < deadline:
            prior = self._store.get(invocation_id)
            if prior is not None and prior.get("status") in {"SUCCEEDED", "FAILED"}:
                return prior
            sleep(0.001)
        raise FilesystemInvocationInProgressError(
            f"identical invocation {invocation_id!r} is still in progress"
        )


def _pending_invocation_record(
    invocation_id: str,
    task_execution_id: str,
    request: ToolRequest,
    request_fingerprint: str,
    policy_decision_id: str | None,
    timestamp: str,
    owner_token: str,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "apiVersion": "aep.dev/v1alpha1",
        "kind": "ToolInvocation",
        "id": invocation_id,
        "traceId": request.trace_id,
        "createdAt": timestamp,
        "updatedAt": timestamp,
        "provenance": {
            "actor": "tool-runtime",
            "caller": f"{request.caller.kind}:{request.caller.id}",
            "workflowExecutionId": request.correlation.workflow_execution_id,
            "taskExecutionId": task_execution_id,
            "resourceRefs": [dict(request.tool_ref)],
        },
        "taskExecutionId": task_execution_id,
        "toolRef": dict(request.tool_ref),
        "status": "PENDING",
        "input": _json_copy(request.input),
        "capabilities": list(request.capabilities),
        "sideEffectClass": side_effect_class_record(request.capabilities),
        "requestFingerprint": request_fingerprint,
        "ownerToken": owner_token,
    }
    if request.caller.kind == "AgentInvocation":
        record["agentInvocationId"] = request.caller.id
    if policy_decision_id is not None:
        record["policyDecisionId"] = policy_decision_id
    return record


def _terminal_invocation_changes(result: ToolResult) -> dict[str, Any]:
    changes: dict[str, Any] = {
        "resultStatus": result.status.value,
        "output": result.output_record(),
        "metrics": result.metrics.as_record(),
        "startedAt": result.started_at,
        "mutationState": derive_mutation_state(
            side_effect_class=SideEffectClass.LOCAL_IDEMPOTENT,
            succeeded=result.status is ToolResultStatus.SUCCEEDED,
            output=result.output_record(),
        ).value,
    }
    if result.logs_ref is not None:
        changes["logsAddress"] = result.logs_ref
    if result.failure_class is not None:
        changes["failure"] = {
            "class": _runtime_failure_class(result.failure_class),
            "message": result.failure_message or result.failure_class.value,
            "retryable": result.failure_class
            in {ToolFailureClass.IO, ToolFailureClass.TIMEOUT},
        }
        changes["failureClass"] = result.failure_class.value
    return changes


def _result_from_invocation(invocation: RuntimeObject) -> ToolResult:
    failure_class = invocation.get("failureClass")
    failure = invocation.get("failure")
    return ToolResult(
        status=ToolResultStatus(invocation["resultStatus"]),
        output=invocation.get("output"),
        logs_ref=invocation.get("logsAddress"),
        metrics=ToolMetrics(**_metric_arguments(invocation.get("metrics", {}))),
        started_at=invocation["startedAt"],
        completed_at=invocation["completedAt"],
        failure_class=(
            ToolFailureClass(failure_class) if failure_class is not None else None
        ),
        failure_message=(
            failure.get("message") if isinstance(failure, Mapping) else None
        ),
    )


def _metric_arguments(value: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "duration_ms": value.get("durationMs", 0),
        "cpu_ms": value.get("cpuMs"),
        "memory_bytes": value.get("memoryBytes"),
    }


def _request_fingerprint(
    task_execution_id: str,
    request: ToolRequest,
    policy_decision_id: str | None,
) -> str:
    value = {
        "taskExecutionId": task_execution_id,
        "toolRef": _json_copy(request.tool_ref),
        "input": _json_copy(request.input),
        "caller": request.caller.as_record(),
        "capabilities": list(request.capabilities),
        "timeoutMs": request.timeout_ms,
        "traceId": request.trace_id,
        "policyDecisionId": policy_decision_id,
    }
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return f"sha256:{sha256(canonical.encode()).hexdigest()}"


def _unexpected_failure(started_at: str, error: Exception) -> ToolResult:
    completed_at = _timestamp(datetime.now(UTC))
    return ToolResult(
        status=ToolResultStatus.FAILED,
        output=None,
        logs_ref=None,
        metrics=ToolMetrics(duration_ms=0),
        started_at=started_at,
        completed_at=completed_at,
        failure_class=ToolFailureClass.ADAPTER,
        failure_message=str(error) or type(error).__name__,
    )


def _preimage_failure(started_at: str, error: Exception) -> ToolResult:
    completed_at = _timestamp(datetime.now(UTC))
    if isinstance(error, FilesystemBoundaryError):
        failure_class = ToolFailureClass.BOUNDARY
    else:
        failure_class = ToolFailureClass.IO
    return ToolResult(
        status=ToolResultStatus.FAILED,
        output=None,
        logs_ref=None,
        metrics=ToolMetrics(duration_ms=0),
        started_at=started_at,
        completed_at=completed_at,
        failure_class=failure_class,
        failure_message=str(error) or type(error).__name__,
    )


def _runtime_failure_class(value: ToolFailureClass) -> str:
    return {
        ToolFailureClass.VALIDATION: "CONFIGURATION",
        ToolFailureClass.POLICY: "POLICY",
        ToolFailureClass.TIMEOUT: "RECOVERABLE",
        ToolFailureClass.ADAPTER: "PERMANENT",
        ToolFailureClass.BOUNDARY: "POLICY",
        ToolFailureClass.NOT_FOUND: "PERMANENT",
        ToolFailureClass.IO: "RECOVERABLE",
    }[value]


def _json_copy(value: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(dict(value)))


def _windows_open_relative(
    workspace: Path,
    relative: Path,
    operation: str,
    verify_descriptor: Callable[[int], None],
) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    file_attribute_reparse_point = 0x00000400
    file_flag_backup_semantics = 0x02000000
    file_flag_open_reparse_point = 0x00200000
    generic_read = 0x80000000
    open_existing = 3
    share_all = 0x00000007
    invalid_handle = ctypes.c_void_p(-1).value

    create_file = ctypes.windll.kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = ctypes.windll.kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    root = create_file(
        str(workspace),
        generic_read,
        share_all,
        None,
        open_existing,
        file_flag_backup_semantics | file_flag_open_reparse_point,
        None,
    )
    if root == invalid_handle:
        raise ctypes.WinError()
    parent = root
    try:
        if _windows_handle_attributes(root) & file_attribute_reparse_point:
            raise FilesystemBoundaryError(
                "configured workspace was replaced by a reparse point"
            )
        for component in relative.parts[:-1]:
            try:
                child = _windows_nt_open_relative(
                    parent,
                    component,
                    operation="directory",
                )
            except FileNotFoundError:
                if operation not in {"write", "compare_write_new"}:
                    raise
                child = _windows_nt_open_relative(
                    parent,
                    component,
                    operation="directory_create",
                )
            if _windows_handle_attributes(child) & file_attribute_reparse_point:
                close_handle(child)
                raise FilesystemBoundaryError(
                    f"path contains a reparse-point directory: {relative}"
                )
            if parent != root:
                close_handle(parent)
            parent = child

        final_handle = _windows_nt_open_relative(
            parent,
            relative.name,
            operation=operation,
        )
        if _windows_handle_attributes(final_handle) & file_attribute_reparse_point:
            close_handle(final_handle)
            raise FilesystemBoundaryError(
                f"path targets a reparse point: {relative}"
            )
        descriptor_flags = getattr(os, "O_BINARY", 0)
        descriptor_flags |= os.O_RDONLY if operation == "read" else os.O_RDWR
        descriptor = msvcrt.open_osfhandle(final_handle.value, descriptor_flags)
        try:
            verify_descriptor(descriptor)
        except Exception:
            os.close(descriptor)
            raise
        return descriptor
    finally:
        if parent != root:
            close_handle(parent)
        close_handle(root)


def _windows_nt_open_relative(
    parent_handle: Any,
    name: str,
    *,
    operation: str,
) -> Any:
    import ctypes
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    class ObjectAttributes(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.POINTER(UnicodeString)),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", ctypes.c_void_p),
            ("SecurityQualityOfService", ctypes.c_void_p),
        ]

    class IoStatusBlock(ctypes.Structure):
        _fields_ = [
            ("Status", ctypes.c_void_p),
            ("Information", ctypes.c_size_t),
        ]

    file_directory_file = 0x00000001
    file_non_directory_file = 0x00000040
    file_open = 0x00000001
    file_create = 0x00000002
    file_open_if = 0x00000003
    file_open_reparse_point = 0x00200000
    file_read_attributes = 0x00000080
    file_share_all = 0x00000007
    file_synchronous_io_nonalert = 0x00000020
    generic_read = 0x80000000
    generic_write = 0x40000000
    delete_access = 0x00010000
    obj_case_insensitive = 0x00000040
    synchronize = 0x00100000

    buffer = ctypes.create_unicode_buffer(name)
    unicode_name = UnicodeString(
        Length=len(name.encode("utf-16-le")),
        MaximumLength=(len(name) + 1) * 2,
        Buffer=ctypes.cast(buffer, wintypes.LPWSTR),
    )
    attributes = ObjectAttributes(
        Length=ctypes.sizeof(ObjectAttributes),
        RootDirectory=parent_handle,
        ObjectName=ctypes.pointer(unicode_name),
        Attributes=obj_case_insensitive,
        SecurityDescriptor=None,
        SecurityQualityOfService=None,
    )
    io_status = IoStatusBlock()
    if operation in {"directory", "directory_create"}:
        access = file_read_attributes | synchronize
        disposition = file_open if operation == "directory" else file_open_if
        options = (
            file_directory_file
            | file_open_reparse_point
            | file_synchronous_io_nonalert
        )
    else:
        access = generic_read | synchronize
        if operation != "read":
            access |= generic_write
        if operation == "compare_delete":
            access |= delete_access
        disposition = (
            file_open
            if operation in {"read", "compare_write_existing", "compare_delete"}
            else file_create if operation == "compare_write_new" else file_open_if
        )
        options = (
            file_non_directory_file
            | file_open_reparse_point
            | file_synchronous_io_nonalert
        )

    handle = wintypes.HANDLE()
    nt_create_file = ctypes.windll.ntdll.NtCreateFile
    nt_create_file.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(ObjectAttributes),
        ctypes.POINTER(IoStatusBlock),
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
    ]
    nt_create_file.restype = wintypes.LONG
    status = nt_create_file(
        ctypes.byref(handle),
        access,
        ctypes.byref(attributes),
        ctypes.byref(io_status),
        None,
        0,
        file_share_all,
        disposition,
        options,
        None,
        0,
    )
    if status < 0:
        error_code = ctypes.windll.ntdll.RtlNtStatusToDosError(status)
        raise OSError(error_code, ctypes.FormatError(error_code), name)
    return handle


def _windows_handle_attributes(handle: Any) -> int:
    import ctypes
    from ctypes import wintypes

    class FileAttributeTagInfo(ctypes.Structure):
        _fields_ = [
            ("FileAttributes", wintypes.DWORD),
            ("ReparseTag", wintypes.DWORD),
        ]

    value = FileAttributeTagInfo()
    get_information = ctypes.windll.kernel32.GetFileInformationByHandleEx
    get_information.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    get_information.restype = wintypes.BOOL
    if not get_information(
        handle,
        9,
        ctypes.byref(value),
        ctypes.sizeof(value),
    ):
        raise ctypes.WinError()
    return value.FileAttributes


def _windows_delete_open_descriptor(descriptor: int) -> None:
    """Mark the already verified Windows file handle for deletion."""

    import ctypes
    import msvcrt
    from ctypes import wintypes

    class FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    value = FileDispositionInfo(DeleteFile=True)
    set_information = ctypes.windll.kernel32.SetFileInformationByHandle
    set_information.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    set_information.restype = wintypes.BOOL
    if not set_information(
        msvcrt.get_osfhandle(descriptor),
        4,
        ctypes.byref(value),
        ctypes.sizeof(value),
    ):
        raise ctypes.WinError()


def _open_handle_path(descriptor: int) -> Path:
    if os.name == "nt":
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(descriptor)
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
            handle, buffer, len(buffer), 0
        )
        if length == 0 or length >= len(buffer):
            raise OSError("could not resolve opened filesystem handle")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value).resolve(strict=True)

    proc_path = Path(f"/proc/self/fd/{descriptor}")
    if proc_path.exists():
        return proc_path.resolve(strict=True)

    import fcntl

    # macOS exposes F_GETPATH instead of /proc/self/fd. fcntl returns the
    # filled buffer; it does not mutate a bytearray argument in place.
    if hasattr(fcntl, "F_GETPATH"):
        path_buffer = fcntl.fcntl(descriptor, fcntl.F_GETPATH, b"\0" * 1024)
        if isinstance(path_buffer, int):
            raise OSError("could not resolve opened filesystem handle")
        value = bytes(path_buffer).split(b"\0", 1)[0]
        if not value:
            raise OSError("could not resolve opened filesystem handle")
        return Path(os.fsdecode(value)).resolve(strict=True)

    raise OSError("opened filesystem handle cannot be resolved on this platform")


def _timestamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")
