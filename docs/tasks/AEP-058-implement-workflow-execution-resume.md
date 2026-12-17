# AEP-058: Implement Workflow Execution Resume

**Status:** Completed

## Context

Before AEP-058, durable DAG executions lacked a first-class operator action to
continue failed or interrupted work from verified successful tasks. Re-running
the entire workflow wastes model invocations and can change reasoning outputs
even when earlier TaskExecutions were valid.

Resume is not equivalent to replay. Resume must continue the same logical workflow attempt from durable checkpoints while proving that reused task outputs are still valid for the same repository revision, Resource graph, and upstream artifact identities.

## Deliverable

Implement workflow resume semantics and an `aep resume` command that can continue an interrupted or failed WorkflowExecution from the earliest eligible incomplete task or from an explicitly selected task boundary.

The scheduler must reuse only completed TaskExecutions whose immutable inputs remain valid and must invalidate downstream state when a requested resume boundary changes required upstream evidence.

## Dependencies

* AEP-004
* AEP-009
* AEP-010
* AEP-011
* AEP-018
* AEP-039
* AEP-051
* AEP-056

## Acceptance Criteria

* `aep resume <workflow-execution-id>` continues an eligible failed or interrupted execution without re-running successful tasks whose immutable inputs and outputs remain valid.
* `aep resume <id> --from <task>` supports an explicit task boundary and deterministically invalidates or supersedes affected downstream TaskExecutions.
* Resume verifies repository revision, resolved Resource references, upstream artifact digests, ContextPackage identities, and required policy state before reusing prior results.
* A resume request fails closed when the original execution workspace/revision cannot be reconstructed or when required upstream evidence is missing or inconsistent.
* Already completed external side effects are idempotently recognized; resume cannot create a duplicate pull request or repeat another publication action solely because a process restarted.
* Reused and newly executed TaskExecutions are distinguishable in runtime provenance, and the execution history records each resume attempt and selected boundary.
* Scheduler eligibility remains deterministic after restart and produces the same next runnable task set for identical persisted state.
* Resume honors retry classification, capability policy, approval state, and publication policy instead of bypassing those controls.
* Tests cover process interruption, failed-task resume, explicit resume boundary, downstream invalidation, artifact mismatch, duplicate-publication prevention, and repeated resume requests.
* Operational documentation explains when to use retry, resume, and replay and the guarantees of each mechanism.

## Implementation

`ExecutionResumeService` validates the exact DAG/Resource references, Task and
ContextPackage ownership, dependency identities, artifact content addresses,
approval state and a trusted workspace reconstruction boundary. It records
reused contexts and creates deterministic replacement attempts only for the
superseded frontier. Changed upstream identities invalidate descendants.

The in-memory and durable JSON stores commit a WorkflowResume, the complete
prior root snapshot, root continuation, new Task attachments and an audit event
under one rollback-capable writer fence. The same WorkflowExecution/trace and
budget ledger continue. Terminal TaskExecutions and side-effect evidence stay
immutable; ordinary terminal-object updates cannot reopen a workflow.

The scheduler waits for the latest predecessor attempt, rechecks dependencies
before dispatch, and fences durable claims against stale successes. The runtime
classifies completion from latest Task attempts; exhausted predecessors cannot
leave a resumed workflow waiting forever on blocked pending descendants.

`aep resume <id> [--from <task-name>]` runs through the normal dogfood handlers,
authorization, validation and publication gates using pinned historical inputs.
Inspection exposes `resumeHistory`; `aep resumes show <resume-id>` retains the
original root and frontier evidence. A resume record's SUCCEEDED status means
the request was accepted, not that its workflow completed successfully.

## Safety Boundaries And Validation

Non-recoverable failures, rejected/expired approval, persisted Policy denial,
ambiguous claimed dispatch and unexplained worktree changes fail closed.
Known durable terminal markers are reconciled without redispatch. Completed
external actions can be reused but cannot be invalidated for another execution
of that action. No workspace reset, remote publication or live resume is part of
the implementation tests. Unavailable original Resource/Event/artifact evidence
requires recovery or explicit replay, not adoption of current mutable inputs.

The [runtime schema](../../schemas/runtime/v1/workflowresume.schema.json),
[deterministic fixture](../../fixtures/runtime/workflow-resume.json) and
[resume regressions](../../tests/test_execution_resume.py) cover the contract.
Run the focused checks with:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_execution_resume.py tests/test_workflow_scheduler.py tests/test_runtime_store.py tests/test_inspection_cli.py tests/test_execution_replay.py tests/test_execution_budgets.py tests/test_dogfood_deployment.py -q
```

See [workflow resume operations](../operations/workflow-resume.md) for commands,
eligibility and recovery guidance. Existing curated KnowledgeBase paths cover
the updated source, schemas, architecture and task documents; no derived snapshot
or production Resource configuration is hand-edited.

Validation on Windows with the repository CPython 3.12 environment:

* Full local suite: 2,160 passed, 4 skipped.
* Final focused resume/scheduler/store/inspection/replay/budget/runtime run after
  hardening: 208 passed, 1 skipped.
* The focused skip is the existing opt-in service-image build test
  (`AEP_RUN_SERVICE_IMAGE_TESTS` was not enabled); no resume test is skipped.
  Resume tests use credential-free fakes and temporary Git worktrees, including
  durable restart, atomic rollback and concurrent requests. Validation was run
  on Windows; macOS/Linux execution remains covered by the cross-platform CI.
* Changed-document links, schema/fixture validation, task counts and
  `git diff --check` are checked with this change. No live workflow was resumed.

## PR Review Follow-Up

Resume and Git commit verification share canonical patch normalization, preserving
mixed modification/addition patch identity across staging and commit. Terminal
workflow events include the active resume ID while retaining idempotency within
one resume. Resuming a replay reconstructs its original overrides and dependency
rewrites; creating a new replay excludes the source's execution-local resume
history. Approval request deadlines apply to PENDING requests only, preserving
already granted approvals and explicit rejection/expiration semantics.

Credential-free regressions reproduce these cases using temporary Git repos,
persisted workflow events, effective replay Resource graphs and approval states.
These fixes do not change scope/Policy authority, budget accounting, Task status
or production Resources. Existing curated knowledge paths cover the source and
documentation changes; derived snapshots are unchanged.

Review validation on Windows with CPython 3.12: the resume, replay, Git Tool,
dogfood runtime, scheduler, persistence, inspection, approval and publication
test suites pass (256 tests). All seven relative links in the changed documents,
the unchanged 97-task status totals and `git diff --check` also pass. No live
workflow was resumed during this review follow-up.

The subsequent replay-context review fix resolves source-owned ContextPackages
through explicit replay reuse bindings in both historical Event reconstruction
and fenced Task verification. It checks the recorded content identity and source
workflow/Task ownership without copying or rewriting historical packages.
Regressions exercise a real replay record and ContextBuilder package, successful
resume, Event reconstruction, and rejection of missing, altered or foreign
context/lineage evidence. Existing curated knowledge paths cover these changes;
no Resource configuration or derived snapshots change.

Replay-context follow-up validation on Windows/CPython 3.12: 169 tests pass in
the resume, replay, dogfood runtime, runtime store, inspection and AgentInvocation
suites. Changed-document links, the unchanged task totals and
`git diff --check` pass. No live workflow was resumed.
