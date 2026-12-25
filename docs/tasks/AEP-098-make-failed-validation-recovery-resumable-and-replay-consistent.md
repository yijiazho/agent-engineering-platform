# AEP-098: Make Failed-Validation Recovery Resumable And Replay Context-Consistent

**Status:** Completed

## Context

The first controlled self-hosting pilot run after the macOS deployment
(issue #166, base revision `b13507fffbc6`, image digest pinned by
`AEP_IMAGE_DIGEST`) failed in `run-validation`, and neither documented recovery
path could continue it. Three independent defects combined. Each was verified
against the durable runtime checkpoint and the source.

### Defect 1: A permanent configuration failure is classified as recoverable

`run-validation` failed twice with `RECOVERABLE`/`retryable: true`
(`taskexecution-595a0f52-2b00-529a-9c07-f65aa76cac11`, attempt 1, and
`taskexecution-c791282c-e5ba-5be4-845d-96d582acc4a5`, attempt 2):

```text
Docker validation failed: Docker create failed (exit 1): Unable to find image
'ghcr.io/yijiazho/agent-engineering-platform-validation@sha256:6e0214265e1c...'
locally ... error from registry: unauthorized
```

The Docker Tool runs `docker create`, which pulls the pinned validation image
implicitly. The Docker client inside `workflow-runtime` has no registry
credentials (`HOME=/root`, no `~/.docker`), while the daemon is the host's. A
private image that is not already in the daemon cache therefore fails with an
authorization error. `DockerStartupError` maps every startup failure to
`RECOVERABLE`, so the scheduler spent its automatic retry on an identical,
guaranteed failure. The deployment gives the operator no check that the image is
available before admission; the readiness probes cover the GitHub App, model
providers and Docker server version but not the pinned validation image.

### Defect 2: Resume refuses side-effect-free failed Tool invocations

`aep resume` failed with
`resume cannot redispatch a completed or uncertain external Tool action`.
In `ExecutionResumeService` (`src/aep/execution_resume.py`), for every Task being
superseded, any `ToolInvocation` whose status is not `PENDING` raises that
error. The two failed `docker-validation` invocations had
`failureClass: STARTUP`: the container was never created, so nothing external
happened and a retry is provably safe. Resume cannot distinguish them from a
`git.push` or `github.create_pr` that may have reached the remote. The rule is
correct for external mutations (it prevents duplicate pull requests) but is
applied to local, network-disabled validation as well, so the common
"fix the environment and continue" case is unrecoverable by design.
`ToolInvocation` also has no uniform field that records whether a mutation was
attempted: Git and GitHub expose their own `remoteMutationState`/`mutationState`
values, and Docker validation exposes none.

### Defect 3: Exact replay mixes new Agent output with historical context

`aep replay` (default `--context reuse`) created
`workflowexecution-replay-1aa1c1b1-f31a-464d-8101-1a05844c1b93`, which failed in
`build-implementation-plan` with a non-retryable `EVALUATION`:

```text
implementation plan must classify every analyzed acceptance criterion exactly once
```

Replay re-invokes the Agent for `analyze-issue`, whose output is
nondeterministic, but reuses the recorded ContextPackage for
`build-implementation-plan`. That package embeds the *original* analysis. The
two analyses of the same issue used different criterion identifiers:

| Execution | Criterion IDs |
| --- | --- |
| Original | `prerequisite-paragraph`, `only-readme-changes` |
| Replay | `AC1`, `AC2` |

The reused planning context contains the original identifiers (and not `AC1` or
`AC2`) while the plan is validated against the replay's new analysis, so the
classification check cannot pass. This was established from the two analysis
artifacts and the reused ContextPackage. The rejected plan body itself was not
retained, so the exact model output could not be inspected. The same
inconsistency applies to every downstream context that embeds upstream Agent
output. `--context rebuild` does not repair it: rebuilding verifies the rebuilt
package against the historical identity, which changes whenever an upstream
Agent output changes. `docs/operations/workflow-resume.md` and the README
already warn about this outcome but offer no supported path.

### Operational gap

`aep resume` and `aep replay` construct a `DogfoodWorkflowRunner` from the
caller's `os.environ`. On a host shell they fail with
`AEP_STATE_ROOT must be configured`. They must run inside the `workflow-runtime`
container, or a one-off container with the same mounts, while no other process
holds the runtime single-writer fence. This is not documented for the
self-hosting profile.

## Deliverable

Make an operator able to recover a pilot execution after a side-effect-free
infrastructure failure, and make replay produce an internally consistent
execution. Preserve every existing fail-closed guarantee for external
mutations.

## Dependencies

* [AEP-010](AEP-010-implement-workflow-scheduler.md)
* [AEP-011](AEP-011-implement-taskexecution-lifecycle.md)
* [AEP-019](AEP-019-define-tool-runtime-contract.md)
* [AEP-023](AEP-023-implement-docker-validation-tool.md)
* [AEP-043](AEP-043-deploy-self-hosting-dogfood-pilot.md)
* [AEP-057](AEP-057-implement-deterministic-execution-replay.md)
* [AEP-058](AEP-058-implement-workflow-execution-resume.md)
* [AEP-062](AEP-062-add-first-class-execution-budgets.md)

## Acceptance Criteria

* Docker validation startup failures are classified by cause. An image that is
  missing or unauthorized, a missing socket and an unsupported platform are
  non-retryable `CONFIGURATION` failures with a stable code and a secret-free
  operator hint. A timeout or daemon unavailability remains `RECOVERABLE`. The
  scheduler never spends an automatic retry on a classified configuration
  failure.
* The self-hosting profile verifies before admission that the pinned validation
  image is present in the Docker daemon, or can be pulled with the credentials
  available to the runtime. A missing image fails startup or readiness with the
  image reference and a documented remedy. No credential value appears in output
  or evidence.
* Each Tool declares an immutable side-effect classification. A failed
  `ToolInvocation` records a normalized `mutationState`
  (`NOT_ATTEMPTED`, `CONFIRMED`, `UNKNOWN`) for every Tool, including Docker
  validation. Resume may redispatch a Task whose failed invocations are all
  `NOT_ATTEMPTED` or belong to a Tool classified as local and idempotent with
  networking disabled. It still refuses any `CONFIRMED` or `UNKNOWN` external
  mutation, a `PULL_REQUEST_DESCRIPTION` artifact, a claimed dispatch without
  terminal evidence, and any historical invocation that lacks the field.
* Resume of a Task that failed with a side-effect-free `STARTUP` failure
  continues the same WorkflowExecution, preserves the successful analysis, plan
  and patch evidence, retains parent lineage and shares the existing budget
  ledger. It does not reset budgets, approvals or attempt counts.
* Replay output is internally consistent. Either (a) exact replay reuses the
  source's successful upstream Task artifacts and contexts together up to the
  first failed Task and re-invokes Agents only from that frontier, or (b) it
  rebuilds each downstream ContextPackage from the replay's own upstream
  artifacts and records that its identity intentionally differs from the source.
  A replay never pairs a historical ContextPackage with a new upstream Agent
  output. The selected behavior, and the reason when identity changes, are
  recorded in replay provenance and shown by inspection.
* A failed Task whose output is rejected by validation retains a bounded,
  redacted summary of the rejected proposal (structure, counts, identifiers, not
  repository content) so that operators can diagnose it. Existing redaction
  rules and `--unsafe-debug` semantics are unchanged.
* `aep resume` and `aep replay` detect a missing runtime environment and return
  an actionable error that names the supported invocation (inside the
  `workflow-runtime` container or a one-off container) and the single-writer
  fence, instead of an unqualified configuration error.
* Operations documentation describes running resume and replay on the
  self-hosting profile, pre-pulling the validation image, and the limits above.

## Required Tests

Credential-free tests with a fake Docker process: an unauthorized-image startup
failure is `CONFIGURATION`, is not retried automatically and produces a hint
without secrets; a timeout stays `RECOVERABLE`. Resume tests for a failed
side-effect-free Docker invocation (allowed, with reused predecessors, shared
budget ledger and parent lineage), and for `CONFIRMED`/`UNKNOWN` Git and GitHub
invocations, a pull-request artifact, a claimed dispatch and a legacy invocation
without `mutationState` (all refused). A replay regression built from the issue
#166 evidence: an upstream analysis with different criterion identifiers must
not be combined with a historical planning context, and the replay reaches
validated planning. Tests for the readiness check and for the operator error
message. Prove that no existing external-mutation guard is weakened and that
historical checkpoints remain readable.

## Scope And Compatibility

This task changes runtime behavior only for failed, side-effect-free Tool
invocations and for replay context selection. It does not change Resource
schemas for existing versions, does not relax approval or publication policy,
and does not permit retrying an unknown external mutation. Existing replays and
resumes remain readable. Changed Task or Tool behavior that Resources depend on
ships in new, explicitly versioned Resources. The interim operator workaround
for Defect 1 is to pre-pull the pinned validation image on the host; Defects 2
and 3 have no workaround except a new issue.

## Implementation Notes

Implemented Docker startup classification (`DockerConfigurationError` with
`DOCKER_IMAGE_UNAVAILABLE`, `DOCKER_IMAGE_PLATFORM_UNSUPPORTED` and
`DOCKER_SOCKET_UNAVAILABLE` codes and operator hints; timeouts and daemon
unavailability remain `RECOVERABLE`). Self-hosting startup verifies the pinned
validation image is inspectable or pullable by the Docker daemon. Every Tool
invocation records an immutable `sideEffectClass` and a normalized
`mutationState`; resume redispatches a failed Task only when its completed
invocations are `NOT_ATTEMPTED` or belong to a `LOCAL_IDEMPOTENT` Tool. Replay
reuses only frontier ContextPackages without upstream Agent output and rebuilds
downstream contexts from its own artifacts, recording per-context mode and
reason in `replayProvenance` and inspection. Rejected Agent proposals retain a
bounded redacted `rejectedProposalSummary`; missing runtime environment errors
name the in-container invocation and single-writer fence. Operations guides
describe the self-hosting recovery, pre-pull step and limits.
