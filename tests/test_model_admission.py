from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from aep.agent_resolver import AgentResolutionError
from aep.execution_budgets import ExecutionBudgetExceeded, ExecutionBudgetError
from aep.model_admission import resolve_agent_with_budget
from aep.resource_loader import ResourceRef
from aep.runtime_store import DurableJsonRuntimeObjectStore, InMemoryRuntimeObjectStore
from test_model_selection import resources, POLICY, PREFERRED, DEFAULT, NOW
from test_agent_resolver import AGENT_REF, TASK_REF, correlation, ref_record, resource_data


WORKFLOW = ResourceRef("Workflow", "pipeline", "1.0.0")


def setup(*, fallback="DENY", budget=None, change=None, store=None):
    def mutate(v):
        v[WORKFLOW] = resource_data(WORKFLOW, {"budget": budget or {"maxModelInvocations": 1}})
        v[POLICY]["spec"]["budgetFallback"] = fallback
        if change:
            change(v)
    bundle = resources(change=mutate)
    store = store or InMemoryRuntimeObjectStore()
    ctx = correlation()
    workflow = store.create({"apiVersion": "aep.dev/v1alpha1", "kind": "WorkflowExecution",
        "id": ctx["workflowExecutionId"], "traceId": ctx["traceId"], "status": "RUNNING",
        "createdAt": NOW, "updatedAt": NOW, "startedAt": NOW,
        "workflowRef": ref_record(WORKFLOW)}, deterministic_key="workflow")
    task = {"apiVersion": "aep.dev/v1alpha1", "kind": "TaskExecution",
        "id": ctx["taskExecutionId"], "traceId": ctx["traceId"], "status": "RUNNING",
        "createdAt": NOW, "updatedAt": NOW, "workflowExecutionId": workflow["id"],
        "taskRef": ref_record(TASK_REF), "attempt": 1}
    store.create(task, deterministic_key="task")
    return store, bundle, workflow, ctx, task


def admit(store, bundle, workflow, ctx):
    return resolve_agent_with_budget(TASK_REF, AGENT_REF, bundle, correlation=ctx,
        resolved_at=NOW, store=store, workflow_execution=workflow, input_tokens=10)


def expensive(v):
    v[PREFERRED]["spec"]["pricing"]["inputPerMillionTokens"] = 1_000_000


@pytest.mark.parametrize("fallback,reason", [("DENY", "BUDGET_INSUFFICIENT"),
    ("LOWER_PRIORITY_ONLY", "BUDGET_CONSTRAINED")])
def test_budget_fallback_only_reserves_dispatched_candidate(fallback, reason):
    store, bundle, workflow, ctx, _ = setup(fallback=fallback, budget={"maxCostUsd": 1}, change=expensive)
    if fallback == "DENY":
        with pytest.raises(ExecutionBudgetExceeded) as caught:
            admit(store, bundle, workflow, ctx)
        assert caught.value.decision["reason"] == reason
        assert "budgetConsumption" not in store.get(workflow["id"])
    else:
        resolved, budget = admit(store, bundle, workflow, ctx)
        assert dict(resolved["modelRef"]) == ref_record(DEFAULT)
        assert budget._reservation["modelInvocations"] == 1
        assert store.get(workflow["id"])["budgetConsumption"]["workflow"]["reservedModelInvocations"] == 1
    decision = next(r for r in store.list_by_task_execution(ctx["taskExecutionId"]) if r["kind"] == "ModelSelectionDecision")
    assert decision["selectionReason"] == reason
    assert decision["rejectedCandidates"][0]["details"]["required"] >= 10
    assert not any(r["kind"] == "ModelInvocation" for r in store.list_by_task_execution(ctx["taskExecutionId"]))


def test_all_candidates_insufficient_and_no_eligible_are_distinct():
    for constrained in (False, True):
        def change(v):
            if constrained:
                v[POLICY]["spec"]["constraints"] = {"requiredCapabilities": ["reasoning", "toolCalling"]}
        store, bundle, workflow, ctx, _ = setup(fallback="LOWER_PRIORITY_ONLY",
            budget={"maxInputTokens": 1}, change=change)
        with pytest.raises(AgentResolutionError if constrained else ExecutionBudgetExceeded) as caught:
            admit(store, bundle, workflow, ctx)
        if not constrained:
            assert caught.value.decision["reason"] == "BUDGET_INSUFFICIENT_FOR_ALL_CANDIDATES"
            assert caught.value.decision["dimension"] == "maxInputTokens"
        else:
            assert caught.value.details["reason"] == "MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE"


@pytest.mark.parametrize("durable", [False, True])
def test_resume_reuses_admission_and_exact_limit_blocks_new_work(tmp_path, durable):
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, task = setup(store=DurableJsonRuntimeObjectStore(path) if durable else None)
    resolved, budget = admit(store, bundle, workflow, ctx)
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
    again, recovered = admit(store, bundle, workflow, ctx)
    assert again.as_dict() == resolved.as_dict()
    assert recovered._reservation == budget._reservation
    assert store.get(workflow["id"])["budgetConsumption"]["workflow"]["reservedModelInvocations"] == 1
    recovered.record(input_tokens=10, output_tokens=1, latency_ms=1, timestamp=NOW)
    second = dict(task, id=task["id"] + "2", attempt=2)
    store.create(second, deterministic_key="retry")
    with pytest.raises(ExecutionBudgetExceeded):
        admit(store, bundle, workflow, dict(ctx, taskExecutionId=second["id"]))


@pytest.mark.parametrize("durable", [False, True])
def test_projected_schema_is_pinned_atomically_and_recovered_without_reserving_again(tmp_path, durable):
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, _ = setup(store=DurableJsonRuntimeObjectStore(path) if durable else None)
    declared = deepcopy(bundle.get(AGENT_REF).data["spec"].get(
        "outputSchema", bundle.get(TASK_REF).data["spec"].get("outputs")))
    projected = {"type": "string", "enum": ["frozen-requirement"]}
    validated = []
    def validate(record):
        assert record["outputSchema"] == declared
        validated.append(record["id"])
    def resolve(output):
        return resolve_agent_with_budget(TASK_REF, AGENT_REF, bundle, correlation=ctx,
            resolved_at=NOW, store=store, workflow_execution=workflow, input_tokens=10,
            validate_resolved=validate, invocation_output_schema=output)
    resolved, budget = resolve(projected)
    assert store.get(resolved["id"])["outputSchema"] == projected
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
    again, recovered = resolve(projected)
    assert again.as_dict() == resolved.as_dict()
    assert len(validated) == 2
    assert recovered._reservation == budget._reservation
    before = store.get(workflow["id"])
    assert before["budgetConsumption"]["workflow"]["reservedModelInvocations"] == 1
    with pytest.raises(AgentResolutionError, match="different invocation outputSchema"):
        resolve({"type": "string", "enum": ["different-requirement"]})
    assert store.get(workflow["id"]) == before
    assert store.get(resolved["id"]) == resolved.as_dict()


@pytest.mark.parametrize("durable", [False, True])
def test_concurrent_tasks_cannot_both_reserve_last_unit(tmp_path, durable):
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, task = setup(store=DurableJsonRuntimeObjectStore(path) if durable else None)
    second = dict(task, id=task["id"] + "2", attempt=2)
    store.create(second, deterministic_key="second")
    stores = [DurableJsonRuntimeObjectStore(path) for _ in range(2)] if durable else [store, store]
    def attempt(arguments):
        runtime, context = arguments
        try:
            admit(runtime, bundle, workflow, context)
            return True
        except ExecutionBudgetExceeded:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, zip(stores, [ctx, dict(ctx, taskExecutionId=second["id"])]))) == [False, True]


def test_atomic_admission_rolls_back_all_evidence_on_failure():
    store, bundle, workflow, ctx, _ = setup()
    def fail(view):
        view.update_status(workflow["id"], "RUNNING", expected_status="RUNNING", updated_at=NOW,
                           changes={"unexpected": True})
        raise RuntimeError("checkpoint failure")
    with pytest.raises(RuntimeError):
        store.model_admission(fail)
    assert "unexpected" not in store.get(workflow["id"])


@pytest.mark.parametrize("durable", [False, True])
def test_failure_after_planning_rolls_back_decision_and_reservation(tmp_path, monkeypatch, durable):
    store, bundle, workflow, ctx, _ = setup(
        store=DurableJsonRuntimeObjectStore(tmp_path / "runtime.json") if durable else None)
    original_create = InMemoryRuntimeObjectStore.create
    def create(runtime, record, **kwargs):
        if record["kind"] == "ResolvedAgent":
            raise RuntimeError("failed to bind selected agent")
        return original_create(runtime, record, **kwargs)
    monkeypatch.setattr(InMemoryRuntimeObjectStore, "create", create)
    with pytest.raises(RuntimeError, match="failed to bind"):
        admit(store, bundle, workflow, ctx)
    assert "budgetConsumption" not in store.get(workflow["id"])
    assert not any(r["kind"] == "ModelSelectionDecision" for r in store.list_by_task_execution(ctx["taskExecutionId"]))
    assert "modelAdmission" not in store.get(ctx["taskExecutionId"])


def test_production_agents_use_distinct_models_for_the_same_inputs():
    from pathlib import Path
    from aep.resource_loader import ResourceLoader
    from aep.model_selection import select_model
    bundle = ResourceLoader(Path(__file__).parents[1]).load()
    choices = {}
    for name in ("analyze-issue", "build-implementation-plan", "generate-patch", "create-pull-request"):
        task = next(r for r in bundle.by_kind("Task") if r.name == name)
        agent = bundle.get(ResourceRef.from_mapping(task.data["spec"]["agentRef"]))
        decision = select_model(bundle, task=task, agent=agent, correlation=correlation(),
                                created_at=NOW, input_tokens=100)
        assert decision["status"] == "SUCCEEDED"
        choices[agent.name] = decision["selectedModelRef"]["name"]
    assert choices == {"issue-analyzer": "router-efficient", "planner": "router-coding",
                       "code-generator": "router-coding", "pr-writer": "router-efficient"}


def test_tool_policy_denial_after_budget_fallback_remains_a_policy_failure():
    from aep.model_invocation import ModelResponse, ModelUsage
    from aep.resource_loader import ResourceCollection
    from aep.workflow_scheduler import FailureClass
    from test_analyze_issue import (denied_resource_collection, resource, setup_handler,
        VALID_ANALYSIS, TASK_EXECUTION_ID, WORKFLOW_ID)
    bundle, task = denied_resource_collection()
    bundle.by_kind("Workflow")[0].data["spec"]["budget"] = {"maxCostUsd": 1}
    model = bundle.by_kind("Model")[0]
    model.data["spec"]["pricing"] = {"currency": "USD", "inputPerMillionTokens": 1,
        "outputPerMillionTokens": 2, "source": "fixture", "effectiveAt": NOW}
    costly = resource("Model", "costly", deepcopy(model.data["spec"]))
    costly.data["spec"]["pricing"]["inputPerMillionTokens"] = 1_000_000
    policy = resource("ModelSelectionPolicy", "selection", {"strategy": "DECLARED_ORDER",
        "candidates": [ref_record(costly.ref), ref_record(model.ref)], "budgetFallback": "LOWER_PRIORITY_ONLY"})
    bundle.by_kind("Agent")[0].data["spec"]["modelSelectionRef"] = ref_record(policy.ref)
    bundle = ResourceCollection(bundle.workspace, bundle.resources + (costly, policy))
    store, handler, task, adapter = setup_handler(ModelResponse(output=VALID_ANALYSIS,
        usage=ModelUsage(1, 1), latency_ms=1), resource_set=(bundle, task))
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert result.failure_class is FailureClass.POLICY
    assert not adapter.requests
    assert "budgetConsumption" not in store.get(WORKFLOW_ID)


@pytest.mark.parametrize("missing", ["source", "effectiveAt"])
@pytest.mark.parametrize("durable", [False, True])
def test_resume_normalizes_partial_pricing_before_validating_evidence(tmp_path, missing, durable):
    def change(v):
        v[PREFERRED]["spec"]["pricing"].pop(missing)
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, _ = setup(change=change,
        store=DurableJsonRuntimeObjectStore(path) if durable else None)
    original, budget = admit(store, bundle, workflow, ctx)
    assert store.get(ctx["taskExecutionId"])["executionBudget"]["pricing"] is None
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
    restored, recovered = admit(store, bundle, workflow, ctx)
    assert restored.as_dict() == original.as_dict()
    assert recovered.resolved.model_pricing is None
    assert recovered._reservation == budget._reservation
    assert store.get(workflow["id"])["budgetConsumption"]["workflow"]["reservedModelInvocations"] == 1


@pytest.mark.parametrize("scope", ["workflow", "task", "agent"])
@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("durable", [False, True])
def test_restored_admission_rechecks_elapsed_only_before_unclaimed_dispatch(tmp_path, scope, claimed, durable):
    later = "2026-11-27T12:01:00Z"
    def change(v):
        resource = {"workflow": WORKFLOW, "task": TASK_REF, "agent": AGENT_REF}[scope]
        v[resource]["spec"].setdefault("budget", {})["maxElapsedMs"] = 1000
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, _ = setup(change=change,
        store=DurableJsonRuntimeObjectStore(path) if durable else None)
    _, original = admit(store, bundle, workflow, ctx)
    key = "agent-invocation-pair:restored"
    if claimed:
        store.claim(key, {"agentInvocationId": "agentinvocation-restored"})
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
    _, recovered = admit(store, bundle, workflow, ctx)
    args = dict(estimated_input_tokens=10, configured_output_token_limit=100,
                timestamp=later, invocation_pair_key=key)
    if claimed:
        assert recovered.preflight(**args) == original._selection_reservation
    else:
        with pytest.raises(ExecutionBudgetExceeded) as caught:
            recovered.preflight(**args)
        assert caught.value.decision["dimension"] == "maxElapsedMs"
        assert caught.value.decision["internalScope"] == scope
        with pytest.raises(ExecutionBudgetExceeded):
            recovered.preflight(**args)
        with pytest.raises(ExecutionBudgetExceeded):
            admit(store, bundle, workflow, ctx)
    ledger = store.get(workflow["id"])["budgetConsumption"]["workflow"]
    assert ledger["modelInvocations"] == 0
    assert ledger["reservedModelInvocations"] == int(claimed)
    assert not any(r["kind"] == "ModelInvocation" for r in store.list_by_task_execution(ctx["taskExecutionId"]))


def policy_selected(bundle):
    from aep.resource_loader import ResourceCollection
    from test_analyze_issue import resource
    agent = bundle.by_kind("Agent")[0]
    policy = resource("ModelSelectionPolicy", "handler-selection", {"strategy": "DECLARED_ORDER",
        "candidates": [deepcopy(agent.data["spec"]["modelRef"])]})
    agent.data["spec"]["modelSelectionRef"] = ref_record(policy.ref)
    return ResourceCollection(bundle.workspace, bundle.resources + (policy,))


@pytest.mark.parametrize("scope", ["workflow", "task", "agent"])
@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("durable", [False, True])
def test_sticky_unknown_spend_blocks_an_admitted_but_unclaimed_task(tmp_path, scope, claimed, durable):
    def change(v):
        resource = {"workflow": WORKFLOW, "task": TASK_REF, "agent": AGENT_REF}[scope]
        v[resource]["spec"].setdefault("budget", {})["maxCostUsd"] = 1
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, task = setup(budget={"maxModelInvocations": 3}, change=change,
        store=DurableJsonRuntimeObjectStore(path) if durable else None)
    _, first = admit(store, bundle, workflow, ctx)
    second_task = dict(task, id=task["id"] + "2", attempt=2)
    store.create(second_task, deterministic_key="second")
    second_ctx = dict(ctx, taskExecutionId=second_task["id"])
    _, second = admit(store, bundle, workflow, second_ctx)
    key = "agent-invocation-pair:second"
    if claimed:
        store.claim(key, {"agentInvocationId": "agentinvocation-second"})
    # The first request has uncertain usage; retain its original allowance.
    first.record(cost_status="UNAVAILABLE", unreconciled_dispatched_attempts=1, timestamp=NOW)
    def scope_record():
        consumption = store.get(workflow["id"])["budgetConsumption"]
        if scope == "workflow":
            return consumption["workflow"]
        return consumption["tasks" if scope == "task" else "agents"][first.task_key if scope == "task" else first.agent_key]
    original = scope_record()["blockedDecision"]
    assert original["reason"] == "BUDGET_COST_UNAVAILABLE" and original["sticky"]
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
        _, second = admit(store, bundle, workflow, second_ctx)
    args = dict(estimated_input_tokens=10, configured_output_token_limit=100,
                timestamp=NOW, invocation_pair_key=key)
    if claimed:
        second.preflight(**args)
    else:
        for _ in range(2):
            with pytest.raises(ExecutionBudgetExceeded) as caught:
                second.preflight(**args)
            assert caught.value.decision == original
        with pytest.raises(ExecutionBudgetExceeded):
            admit(store, bundle, workflow, second_ctx)
    ledger = store.get(workflow["id"])["budgetConsumption"]["workflow"]
    assert ledger["modelInvocations"] == 1
    assert ledger["reservedModelInvocations"] == int(claimed)
    assert ledger["reservedInputTokens"] == 10 * (1 + int(claimed))
    assert ledger["reservedCostUsd"] == pytest.approx(first._selection_reservation.reserved_cost_usd * (1 + int(claimed)))
    assert scope_record()["blockedDecision"] == original
    assert not any(r["kind"] == "ModelInvocation" for r in store.list_by_task_execution(second_task["id"]))


@pytest.mark.parametrize("dimension", ["maxModelInvocations", "maxInputTokens", "maxOutputTokens", "maxCostUsd"])
@pytest.mark.parametrize("scope", ["workflow", "task", "agent"])
@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("overrun", [False, True])
def test_numeric_dispatch_revalidation_counts_the_existing_allowance_once(tmp_path, dimension, scope, durable, claimed, overrun):
    limits = {"maxModelInvocations": 2, "maxInputTokens": 20, "maxOutputTokens": 2, "maxCostUsd": 1}
    def change(v):
        v[PREFERRED]["spec"]["tokenLimit"] = 1
        resource = {"workflow": WORKFLOW, "task": TASK_REF, "agent": AGENT_REF}[scope]
        v[resource]["spec"].setdefault("budget", {})[dimension] = limits[dimension]
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, task = setup(budget={"maxModelInvocations": 4}, change=change,
        store=DurableJsonRuntimeObjectStore(path) if durable else None)
    _, first = admit(store, bundle, workflow, ctx)
    second_task = dict(task, id=task["id"] + "2", attempt=2)
    store.create(second_task, deterministic_key="second")
    second_ctx = dict(ctx, taskExecutionId=second_task["id"])
    _, second = admit(store, bundle, workflow, second_ctx)
    allowance = dict(second._reservation)
    key = "agent-invocation-pair:numeric-second"
    if claimed:
        store.claim(key, {"agentInvocationId": "agentinvocation-numeric-second"})
    usage = dict(input_tokens=10, output_tokens=1, invocation_count=1, timestamp=NOW)
    if dimension == "maxCostUsd":
        usage.update(cost=2 if overrun else 1 - allowance["costUsd"], cost_status="EXACT")
    elif overrun:
        field = {"maxInputTokens": "input_tokens", "maxOutputTokens": "output_tokens",
                 "maxModelInvocations": "invocation_count"}[dimension]
        usage[field] = limits[dimension] + 1
    first.record(**usage)
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
        _, second = admit(store, bundle, workflow, second_ctx)
    args = dict(estimated_input_tokens=10, configured_output_token_limit=1,
                timestamp=NOW, invocation_pair_key=key)
    if overrun and not claimed:
        for _ in range(2):
            with pytest.raises(ExecutionBudgetExceeded) as caught:
                second.preflight(**args)
            assert caught.value.decision["dimension"] == dimension
            assert caught.value.decision["internalScope"] == scope
            assert caught.value.decision["reason"] == "BUDGET_EXHAUSTED"
        with pytest.raises(ExecutionBudgetExceeded):
            admit(store, bundle, workflow, second_ctx)
    else:
        assert second.preflight(**args) == second._selection_reservation
    ledger = store.get(workflow["id"])["budgetConsumption"]["workflow"]
    retained = int(not overrun or claimed)
    for field, amount in allowance.items():
        reserved = "reserved" + field[0].upper() + field[1:]
        assert ledger[reserved] == pytest.approx(amount * retained)
    assert ledger["modelInvocations"] == usage["invocation_count"]
    consumption = store.get(workflow["id"])["budgetConsumption"]
    scope_record = (consumption["workflow"] if scope == "workflow" else
                    consumption["tasks" if scope == "task" else "agents"][second.task_key if scope == "task" else second.agent_key])
    assert scope_record["overrun"] is overrun
    assert not any(r["kind"] == "ModelInvocation" for r in store.list_by_task_execution(second_task["id"]))


@pytest.mark.parametrize("durable", [False, True])
def test_dispatch_revalidation_requires_the_full_granted_allowance(tmp_path, durable):
    path = tmp_path / "runtime.json"
    store, bundle, workflow, ctx, task = setup(budget={"maxCostUsd": 1},
        store=DurableJsonRuntimeObjectStore(path) if durable else None)
    _, first = admit(store, bundle, workflow, ctx)
    second_task = dict(task, id=task["id"] + "2", attempt=2)
    store.create(second_task, deterministic_key="second")
    second_ctx = dict(ctx, taskExecutionId=second_task["id"])
    _, second = admit(store, bundle, workflow, second_ctx)
    granted_cost = second._reservation["costUsd"]
    # A minimum request could still fit, but the recorded full grant cannot.
    first.record(input_tokens=10, output_tokens=1, cost=1 - granted_cost / 2,
                 cost_status="EXACT", timestamp=NOW)
    if durable:
        store = DurableJsonRuntimeObjectStore(path)
        _, second = admit(store, bundle, workflow, second_ctx)
    with pytest.raises(ExecutionBudgetExceeded) as caught:
        second.preflight(estimated_input_tokens=10, configured_output_token_limit=100,
            timestamp=NOW, invocation_pair_key="agent-invocation-pair:full-grant")
    assert caught.value.decision["required"] == granted_cost
    assert store.get(workflow["id"])["budgetConsumption"]["workflow"]["reservedCostUsd"] == 0


def test_analyze_schema_mismatch_does_not_commit_an_unused_reservation():
    from aep.model_invocation import ModelResponse, ModelUsage
    from test_analyze_issue import resource_collection, setup_handler, TASK_EXECUTION_ID, WORKFLOW_ID
    bundle, task = resource_collection(workflow_budget={"maxModelInvocations": 1})
    bundle = policy_selected(bundle)
    bundle.by_kind("Agent")[0].data["spec"]["outputSchema"] = {"type": "object", "required": ["different"]}
    store, handler, task, adapter = setup_handler(ModelResponse(output={}, usage=ModelUsage(0, 0), latency_ms=0),
                                                resource_set=(bundle, task))
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert not result.succeeded
    assert "outputSchema must match" in result.message
    assert not adapter.requests
    assert "budgetConsumption" not in store.get(WORKFLOW_ID)
    assert "modelAdmission" not in store.get(TASK_EXECUTION_ID)
    assert not any(r["kind"] == "ModelSelectionDecision" for r in store.list_by_task_execution(TASK_EXECUTION_ID))


@pytest.mark.parametrize("invalid", ["schema", "tools"])
def test_patch_handler_contracts_are_checked_before_committing_admission(tmp_path, invalid):
    from aep.resource_loader import ResourceCollection
    from test_analyze_issue import resource
    from test_generate_patch import setup_handler, TASK_EXECUTION_ID, WORKFLOW_ID
    store, handler, task, _, _, adapter = setup_handler(tmp_path, {"changes": []})
    bundle = policy_selected(handler._resources)
    workflow_resource = resource("Workflow", "issue-to-pr", {"tasks": [{"taskRef": ref_record(task.ref)}]})
    bundle = ResourceCollection(bundle.workspace, bundle.resources + (workflow_resource,))
    task.data["spec"]["budget"] = {"maxModelInvocations": 1}
    agent = bundle.by_kind("Agent")[0]
    if invalid == "schema":
        agent.data["spec"]["outputSchema"] = {"type": "object", "required": ["different"]}
    else:
        extra = resource("Tool", "unexpected", {"category": "execution", "capabilities": ["git.read"],
            "inputSchema": {"type": "object"}, "outputSchema": {"type": "object"}})
        bundle = ResourceCollection(bundle.workspace, bundle.resources + (extra,))
        agent.data["spec"]["toolRefs"].append(ref_record(extra.ref))
    handler._resources = bundle
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert not result.succeeded
    expected = "outputSchema must match" if invalid == "schema" else "may not use Tool 'unexpected'"
    assert expected in result.message, result.message
    assert not adapter.requests
    assert "budgetConsumption" not in store.get(WORKFLOW_ID)
    assert "modelAdmission" not in store.get(TASK_EXECUTION_ID)


@pytest.mark.parametrize("monetary", [False, True])
def test_missing_price_provenance_blocks_only_monetary_admission(monetary):
    def change(v):
        v[PREFERRED]["spec"].pop("pricing")
    store, bundle, workflow, ctx, _ = setup(budget={"maxCostUsd": 1} if monetary else None, change=change)
    if monetary:
        with pytest.raises(ExecutionBudgetExceeded) as caught:
            admit(store, bundle, workflow, ctx)
        assert caught.value.decision["budgetReason"] == "BUDGET_COST_UNAVAILABLE"
    else:
        resolved, budget = admit(store, bundle, workflow, ctx)
        assert dict(resolved["modelRef"]) == ref_record(PREFERRED)
        charge = budget.record(input_tokens=10, output_tokens=1, latency_ms=1, cost=0.5,
                               cost_status="EXACT", timestamp=NOW)
        assert charge["costStatus"] == "EXACT"


def test_candidate_can_fit_by_narrowing_output_without_downgrading():
    store, bundle, workflow, ctx, _ = setup(budget={"maxCostUsd": 0.00002})
    resolved, budget = admit(store, bundle, workflow, ctx)
    assert dict(resolved["modelRef"]) == ref_record(PREFERRED)
    assert budget._selection_reservation.effective_output_token_limit == 5
    assert budget._selection_reservation.reserved_cost_usd == 0.00002


def test_selected_model_retry_allowance_and_overrun_stay_in_the_same_ledger():
    def change(v):
        v[PREFERRED]["spec"]["retryPolicy"] = {"maxAttempts": 5}
    store, bundle, workflow, ctx, task = setup(budget={"maxModelInvocations": 2, "maxOutputTokens": 4}, change=change)
    _, budget = admit(store, bundle, workflow, ctx)
    reservation = budget._selection_reservation
    assert reservation.max_provider_attempts == 2
    assert reservation.effective_output_token_limit == 2
    budget.record(input_tokens=20, output_tokens=5, latency_ms=1,
                  invocation_count=2, timestamp=NOW)
    consumption = store.get(workflow["id"])["budgetConsumption"]["workflow"]
    assert consumption["overrun"] is True
    assert consumption["modelInvocations"] == 2
    assert consumption["outputTokens"] == 5
    assert consumption["reservedModelInvocations"] == 0
    second = dict(task, id=task["id"] + "2", attempt=2)
    store.create(second, deterministic_key="retry")
    with pytest.raises(ExecutionBudgetExceeded):
        admit(store, bundle, workflow, dict(ctx, taskExecutionId=second["id"]))


def test_selection_cannot_widen_the_workflow_limit():
    def change(v):
        v[TASK_REF]["spec"]["budget"] = {"maxModelInvocations": 2}
    store, bundle, workflow, ctx, _ = setup(change=change)
    with pytest.raises(ExecutionBudgetError, match="widens Workflow"):
        admit(store, bundle, workflow, ctx)
    assert not store.list_by_task_execution(ctx["taskExecutionId"])[1:]


def test_deny_starts_at_the_first_otherwise_eligible_candidate():
    def change(v):
        v[POLICY]["spec"]["constraints"] = {"requiredCapabilities": ["structuredOutput"]}
        v[PREFERRED]["spec"]["capabilities"]["structuredOutput"] = False
        v[DEFAULT]["spec"]["pricing"]["inputPerMillionTokens"] = 1_000_000
    store, bundle, workflow, ctx, _ = setup(budget={"maxCostUsd": 1}, change=change)
    with pytest.raises(ExecutionBudgetExceeded):
        admit(store, bundle, workflow, ctx)
    decision = next(r for r in store.list_by_task_execution(ctx["taskExecutionId"]) if r["kind"] == "ModelSelectionDecision")
    assert [r["reason"] for r in decision["rejectedCandidates"]] == ["CAPABILITY_MISSING", "BUDGET_INSUFFICIENT"]


def test_replay_reuses_choice_but_reserves_in_a_new_ledger():
    store, bundle, workflow, ctx, task = setup()
    resolved, budget = admit(store, bundle, workflow, ctx)
    budget.record(input_tokens=10, output_tokens=1, latency_ms=1, timestamp=NOW)
    replay_id = workflow["id"] + "2"
    replay = store.create({**workflow, "id": replay_id, "sourceExecutionId": workflow["id"],
        "replayProvenance": {"modelSelectionDecisions": [{"taskRef": ref_record(TASK_REF),
            "sourceDecisionId": resolved["modelSelectionDecisionId"]}]}}, deterministic_key="replay")
    replay_task = dict(task, id=task["id"] + "2", workflowExecutionId=replay_id)
    store.create(replay_task, deterministic_key="replay-task")
    replay_ctx = dict(ctx, taskExecutionId=replay_task["id"], workflowExecutionId=replay_id)
    reused, fresh_budget = admit(store, bundle, replay, replay_ctx)
    assert reused["modelRef"] == resolved["modelRef"]
    decision = store.get(reused["modelSelectionDecisionId"])
    assert decision["sourceDecisionId"] == resolved["modelSelectionDecisionId"]
    assert decision["selectionReason"] == "REPLAY_REUSED"
    consumption = store.get(replay_id)["budgetConsumption"]["workflow"]
    assert consumption["modelInvocations"] == 0
    assert consumption["reservedModelInvocations"] == 1


@pytest.mark.parametrize("fallback", ["DENY", "LOWER_PRIORITY_ONLY"])
@pytest.mark.parametrize("uncertain", [False, True])
def test_handler_links_admission_and_charges_only_the_dispatched_model(fallback, uncertain):
    from aep.model_invocation import ModelResponse, ModelUsage
    from aep.resource_loader import ResourceCollection
    from test_analyze_issue import (resource_collection, resource, setup_handler,
        VALID_ANALYSIS, TASK_EXECUTION_ID, WORKFLOW_ID)
    bundle, task = resource_collection(workflow_budget={"maxCostUsd": 1, "maxModelInvocations": 2},
        model_pricing={"currency": "USD", "inputPerMillionTokens": 1, "outputPerMillionTokens": 2,
                       "source": "fixture", "effectiveAt": NOW})
    original = bundle.by_kind("Model")[0]
    costly = resource("Model", "costly", deepcopy(original.data["spec"]))
    costly.data["spec"]["pricing"]["inputPerMillionTokens"] = 1_000_000
    policy = resource("ModelSelectionPolicy", "selection", {"strategy": "DECLARED_ORDER",
        "candidates": [ref_record(costly.ref), ref_record(original.ref)], "budgetFallback": fallback})
    bundle.by_kind("Agent")[0].data["spec"]["modelSelectionRef"] = ref_record(policy.ref)
    bundle = ResourceCollection(bundle.workspace, bundle.resources + (costly, policy))
    store, handler, task, adapter = setup_handler(ModelResponse(output=VALID_ANALYSIS,
        usage=ModelUsage(10, 5), latency_ms=1, cost=0.00002, cost_source="EXACT"),
        resource_set=(bundle, task))
    if uncertain and fallback == "LOWER_PRIORITY_ONLY":
        original_invoke = adapter.invoke
        def crash(request):
            original_invoke(request)
            raise RuntimeError("uncertain provider dispatch")
        adapter.invoke = crash
        with pytest.raises(RuntimeError, match="uncertain provider dispatch"):
            handler.execute(task, store.get(TASK_EXECUTION_ID))
        assert not handler.execute(task, store.get(TASK_EXECUTION_ID)).succeeded
        assert len(adapter.requests) == 1
        consumption = store.get(WORKFLOW_ID)["budgetConsumption"]["workflow"]
        assert consumption["modelInvocations"] == 0
        assert consumption["reservedModelInvocations"] == 1
        return
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    if fallback == "DENY":
        assert not result.succeeded
        assert adapter.requests == []
        assert store.get(TASK_EXECUTION_ID)["budgetDecision"]["reason"] == "BUDGET_INSUFFICIENT"
        return
    assert result.succeeded, result.message
    execution = store.get(TASK_EXECUTION_ID)
    admission = execution["modelAdmission"]
    invocation = store.get(execution["agentInvocationIds"][0])
    model = store.get(invocation["modelInvocationIds"][0])
    assert invocation["modelSelectionDecisionId"] == model["modelSelectionDecisionId"] == admission["modelSelectionDecisionId"]
    assert model["modelRef"] == ref_record(original.ref)
    assert model["budgetCharge"]["invocationCount"] == 1
    assert store.get(WORKFLOW_ID)["budgetConsumption"]["workflow"]["costUsd"] == 0.00002
    assert handler.execute(task, store.get(TASK_EXECUTION_ID)).succeeded
    assert len(adapter.requests) == 1
    assert store.get(WORKFLOW_ID)["budgetConsumption"]["workflow"]["modelInvocations"] == 1
