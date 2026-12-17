# Workflow Resume

`aep resume` continues eligible work in the same WorkflowExecution. It preserves
the repository revision, versioned Resource graph, trace, Task identity budgets
and aggregate consumption ledger. It does not repair an invalid analysis or
choose a new repository revision, Prompt, Model or Policy.

```powershell
.\.venv\Scripts\python.exe -m aep.inspection_cli --state-file C:\aep\state\agent-engineering-platform\runtime\objects.json --output json resume <workflow-execution-id>
```

The installed editable-development command is equivalent:

```sh
aep --state-file /path/to/runtime/objects.json resume <workflow-execution-id>
aep --state-file /path/to/runtime/objects.json resume <workflow-execution-id> --from build-implementation-plan
aep --state-file /path/to/runtime/objects.json executions show <workflow-execution-id>
aep --state-file /path/to/runtime/objects.json resumes show <workflow-resume-id>
```

The CLI uses the configured DogfoodWorkflowRunner environment and its normal
credential, capability, validation, approval and publication boundaries. It
dispatches real work: it is not an offline state-file editing command. There is
no flag to turn a non-retryable failure into a retry or to enable publication of
a replay that originally disabled it. No live resume is performed by tests.

## Retry, Resume And Replay

* A scheduler retry creates another TaskExecution for a recoverable failure.
  Automatic attempts remain bounded by scheduler configuration.
* Resume explicitly schedules eligible incomplete work or supersedes the named
  Task and its descendants. Successful independent predecessors remain reused.
  New Task attempts retain parent lineage and share existing execution budgets;
  resume is not a cost, invocation, elapsed-time or approval reset.
* Replay creates a separate WorkflowExecution with explicit source lineage. Use
  replay with a new pinned Resource generation for changed prompts/configuration
  or non-retryable model output. Historical failed executions remain inspectable.

## Verified Inputs And Failure Rules

Before accepting a resume, AEP checks the persisted resolved DAG, exact Resource
references, Task ownership/revision, ContextPackage structure and ownership,
recorded Task Resource content, upstream dependency identities and artifact
digests. Reused context identities are retained in resume evidence. Missing or
inconsistent referenced evidence fails closed. Rejected/expired approvals and
non-recoverable Task failures cannot be bypassed with `--from`.
An approval request deadline expires a PENDING request, not an already APPROVED
decision. Explicit REJECTED/EXPIRED records remain blocking; artifact/action
bindings and the existing publication approval checks are unchanged.

The runtime reconstructs the original registered execution checkout, verifies
its base revision/branch and requires its current diff to equal the successful
persisted PATCH, or to be empty if no successful patch exists. It does not reset
or discard dirty worktrees. Unexplained modifications, incomplete failed writes,
missing artifacts/Resources or an unavailable historical Event block resume.
The original patch, environment and Resources must be recoverable; a fresh clone
with missing successful workspace changes is not silently accepted.
Patch identity uses the Git Tool's shared normalization: existing-file changes
precede added-file patches, whether additions are untracked, staged or committed.
Committing an unchanged generated patch does not make it a different resume input.

When resuming a replay, the runtime reconstructs its effective pinned Resource
graph, including its recorded overrides, rewritten references and override
dependencies. Missing exact override versions still fail closed. Creating a new
replay from a resumed workflow starts fresh resume history owned by the new
execution; source resume records remain attached only to the original workflow.
Default-mode replays may reference unchanged source-owned ContextPackages.
Resume resolves these exact packages through recorded replay lineage for both
historical Event recovery and Task verification. The recorded package ID and
content identity, source workflow/Task attachment, trace, Task reference,
repository revision, Event and knowledge graph must match. Missing packages or
altered/foreign evidence block resume; package ownership is never rewritten.

A RUNNING attempt whose dispatch is still PENDING can be continued. A claimed
dispatch without terminal evidence is ambiguous and is not repeated. An existing
durable handler terminal marker completes its Task transition without calling
the provider or Tool again. A requested boundary cannot invalidate completed or
uncertain external Tool actions; this prevents duplicate publication and avoids
repeating writes with stale preimages. A fully completed external action outside
the invalidated frontier remains reused. Reconcile ambiguous provider/remote
effects through their owning boundary before another resume request.
This implementation conservatively applies that restriction to every Tool call
that progressed past PENDING, including a failed call whose remote outcome may
be unknown. It does not infer that a failed or nominally read-only call is safe
to repeat merely from its status or Tool name.

## Atomic Resume And History

The in-memory and durable JSON stores accept a resume under one rollback-capable
writer fence. Unsupported stores reject the operation. The transaction creates
an immutable WorkflowResume record, retains the complete previous root snapshot,
reopens the same root, supersedes selected attempts with new PENDING attempts and
appends an audit event. Terminal TaskExecutions, artifacts, invocations and prior
events are never rewritten. Ordinary `update_status` still cannot reopen a
terminal runtime object; only this dedicated, snapshot-preserving operation can
continue a terminal workflow root.

Repeated/concurrent requests with the same active boundary reuse the existing
resume record/frontier. A different boundary while a resume is active is denied.
After a later recoverable failure, another accepted request has a new lineage
record. A resume record with status SUCCEEDED means the request was accepted,
not that its workflow finished successfully. Inspect the root and latest Task
attempts for the actual result.

`executions show` includes `resumeHistory` with reused, superseded and new Task
IDs and context identities. The full previous root is retained in the resume
object. Inspection continues to redact sensitive content by default.
`continuedTaskExecutionIds` also includes first attempts reached later by the
scheduler under that resume; their provenance points to its WorkflowResume.
Replacement attempts retain their previous Task as parent and are linked through
the immutable request's `newTaskExecutionIds`.
Already queued or approval-waiting attempts keep their identities and are listed
in `retainedTaskExecutionIds`; they are not mislabeled as reused successes.
Terminal workflow event IDs include the active WorkflowResume identity. A later
failure/completion retains its own event without replacing the original event;
duplicate finalization within the same resume still uses one deterministic ID.

See [AEP-058](../tasks/AEP-058-implement-workflow-execution-resume.md),
[workflow runtime](../architecture/workflow-runtime.md) and
[execution budgets](../architecture/model-selection-budgets.md).
