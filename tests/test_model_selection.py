from copy import deepcopy
import json
from pathlib import Path

import pytest

from aep.agent_resolver import AgentResolutionError, resolve_agent
from aep.model_selection import (
    ModelSelectionDecision, ModelSelectionError, intersect_constraints,
    select_model, validate_selection_providers,
)
from aep.resource_loader import ResourceLoader, ResourceValidationError, ResourceRef
from aep.runtime_store import (
    DurableJsonRuntimeObjectStore, ImmutableRuntimeObjectError, InMemoryRuntimeObjectStore,
)
from aep.execution_replay import ExecutionReplayService
from test_agent_resolver import (
    AGENT_REF, TASK_REF, collection, correlation, ref_record, resource_data,
)


POLICY = ResourceRef("ModelSelectionPolicy", "coding", "1.0.0")
DEFAULT = ResourceRef("Model", "default-reasoning", "1.0.0")
PREFERRED = ResourceRef("Model", "preferred", "1.0.0")
NOW = "2026-11-27T12:00:00Z"
PRICE = {"inputPerMillionTokens": 1, "outputPerMillionTokens": 2,
         "currency": "USD", "source": "reviewed-prices-v1", "effectiveAt": NOW}


def resources(*, constraints=None, change=None):
    def mutate(values):
        values[AGENT_REF]["spec"]["modelSelectionRef"] = ref_record(POLICY)
        values[POLICY] = resource_data(POLICY, {
            "strategy": "DECLARED_ORDER", "candidates": [ref_record(PREFERRED), ref_record(DEFAULT)],
            "constraints": constraints or {},
        })
        values[PREFERRED] = resource_data(PREFERRED, {"provider": "openai", "model": "preferred-slug",
            "tokenLimit": 100, "capabilities": {"contextWindow": 1000, "maxOutputTokens": 500,
                "structuredOutput": True, "reasoning": True}, "pricing": deepcopy(PRICE)})
        values[DEFAULT]["spec"].update({"tokenLimit": 50, "capabilities": {
            "contextWindow": 2000, "maxOutputTokens": 500, "structuredOutput": True,
            "toolCalling": True}, "pricing": deepcopy(PRICE)})
        if change:
            change(values)
    return collection(mutate=mutate)


def select(values=None, **kwargs):
    values = values or resources()
    return select_model(values, task=values.get(TASK_REF), agent=values.get(AGENT_REF),
        correlation=correlation(), created_at=NOW, **kwargs)


def test_order_is_authored_default_need_not_be_first_and_metadata_does_not_sort():
    result = select()
    assert dict(result["selectedModelRef"]) == ref_record(PREFERRED)
    assert result["budgetFallback"] == "DENY"
    assert result["rejectedCandidates"] == ()
    resolved = resolve_agent(TASK_REF, AGENT_REF, resources(), correlation=correlation(), resolved_at=NOW)
    assert dict(resolved["modelRef"]) == ref_record(PREFERRED)
    assert dict(resolved["defaultModelRef"]) == ref_record(DEFAULT)
    assert resolved["modelConfiguration"]["model"] == "preferred-slug"
    assert resolved["modelSelectionDecisionId"] == result["id"]


@pytest.mark.parametrize("constraints,change,reason", [
    ({"requiredCapabilities": ["toolCalling"]}, None, "CAPABILITY_MISSING"),
    ({"minContextWindow": 1500}, None, "CONTEXT_WINDOW_TOO_SMALL"),
    ({"allowedProviders": ["openai"]}, lambda v: v[PREFERRED]["spec"].update(provider="local"), "PROVIDER_DISALLOWED"),
    ({"deniedProviders": ["local"]}, lambda v: v[PREFERRED]["spec"].update(provider="local"), "PROVIDER_DISALLOWED"),
    ({"maxCostUsd": 1, "maxInputTokens": 100}, lambda v: v[PREFERRED]["spec"].pop("pricing"), "PRICE_UNAVAILABLE"),
    ({"maxOutputTokens": 75}, None, "OUTPUT_TOKEN_LIMIT_EXCEEDED"),
    ({"maxCostUsd": 0.00025, "maxInputTokens": 100}, None, "COST_LIMIT_EXCEEDED"),
])
def test_skips_rejected_candidates_with_stable_reasons(constraints, change, reason):
    result = select(resources(constraints=constraints, change=change))
    assert dict(result["selectedModelRef"]) == ref_record(DEFAULT)
    assert result["rejectedCandidates"][0]["reason"] == reason
    assert result["rejectedCandidates"][0]["constraint"]


def test_no_candidate_persists_failed_decision_before_any_invocation():
    store = InMemoryRuntimeObjectStore()
    with pytest.raises(AgentResolutionError) as caught:
        resolve_agent(TASK_REF, AGENT_REF, resources(constraints={"requiredCapabilities": ["reasoning", "toolCalling"]}),
            correlation=correlation(), resolved_at=NOW, store=store)
    assert caught.value.details["reason"] == "MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE"
    evidence = store.list_by_task_execution(correlation()["taskExecutionId"])
    assert [r["kind"] for r in evidence] == ["ModelSelectionDecision"]
    assert evidence[0]["status"] == "FAILED"
    assert len(evidence[0]["rejectedCandidates"]) == 2


def test_scope_intersection_never_widens_limits_or_provider_permissions():
    result = intersect_constraints([
        {"allowedProviders": ["openai"], "maxInputTokens": 100, "minContextWindow": 2000,
         "requiredCapabilities": ["reasoning"], "deniedProviders": ["local"]},
        {"allowedProviders": ["openai", "local"], "maxInputTokens": 200, "minContextWindow": 500,
         "requiredCapabilities": ["structuredOutput"]},
    ])
    assert result == {"allowedProviders": ["openai"], "maxInputTokens": 100,
        "minContextWindow": 2000, "requiredCapabilities": ["reasoning", "structuredOutput"],
        "deniedProviders": ["local"]}
    assert intersect_constraints([{"allowedProviders": []}, {"allowedProviders": ["openai"]}])["allowedProviders"] == []


def test_workflow_task_agent_and_execution_constraints_are_all_applied():
    workflow_ref = ResourceRef("Workflow", "pipeline", "1.0.0")
    def change(v):
        v[workflow_ref] = resource_data(workflow_ref, {"modelSelectionConstraints": {"maxInputTokens": 100}})
        v[TASK_REF]["spec"]["modelSelectionConstraints"] = {"maxInputTokens": 200}
        v[AGENT_REF]["spec"]["modelSelectionConstraints"] = {"minContextWindow": 1500}
    values = resources(change=change)
    decision = select(values, workflow=values.get(workflow_ref),
        execution_constraints={"allowedProviders": ["openai"]}, input_tokens=90)
    assert decision["constraints"]["maxInputTokens"] == 100
    assert dict(decision["selectedModelRef"]) == ref_record(DEFAULT)
    assert [s["scope"] for s in decision["constraintScopes"]] == ["Policy", "Workflow", "Task", "Agent", "Execution"]
    failed = select(values, workflow=values.get(workflow_ref), input_tokens=101)
    assert failed["status"] == "FAILED"
    assert any(r["reason"] == "INPUT_TOKEN_LIMIT_EXCEEDED" for r in failed["rejectedCandidates"])


@pytest.mark.parametrize("field", ["source", "effectiveAt"])
def test_missing_pinned_price_identity_fails_closed(field):
    def change(v):
        v[PREFERRED]["spec"]["pricing"].pop(field)
    result = select(resources(constraints={"maxCostUsd": 1, "maxInputTokens": 100}, change=change))
    assert result["rejectedCandidates"][0]["reason"] == "PRICE_UNAVAILABLE"
    assert dict(result["pricingIdentity"]["modelRef"]) == ref_record(DEFAULT)


def test_monetary_selection_requires_bounded_input_and_output_and_exact_limit_succeeds():
    result = select(resources(constraints={"maxCostUsd": 0.0003}), input_tokens=100)
    assert dict(result["selectedModelRef"]) == ref_record(PREFERRED)
    failed = select(resources(constraints={"maxCostUsd": 1}))
    assert failed["status"] == "FAILED"
    assert failed["rejectedCandidates"][0]["constraint"] == "boundedTokenRequirements"


@pytest.mark.parametrize("durable", [False, True])
def test_terminal_decision_is_immutable_idempotent_and_survives_restart(tmp_path, durable):
    store = DurableJsonRuntimeObjectStore(tmp_path / "state.json") if durable else InMemoryRuntimeObjectStore()
    result = select(store=store)
    with pytest.raises(TypeError):
        result["selectedModelRef"]["version"] = "2.0.0"
    detached = result.as_dict()
    detached["candidates"].reverse()
    assert result["candidates"][0]["name"] == "preferred"
    with pytest.raises(ImmutableRuntimeObjectError):
        store.update_status(result["id"], "FAILED")
    store.update_status(result["id"], "SUCCEEDED", changes={"selectedModelRef": ref_record(DEFAULT)})
    assert store.get(result["id"])["selectedModelRef"] == ref_record(PREFERRED)
    if durable:
        store = DurableJsonRuntimeObjectStore(tmp_path / "state.json")
    assert select(store=store).as_dict() == result.as_dict()


def test_replay_reuses_source_choice_and_override_creates_new_evidence():
    store = InMemoryRuntimeObjectStore()
    source = select(store=store)
    replay = select(source_decision=source.as_dict())
    assert replay["selectionReason"] == "REPLAY_REUSED"
    assert replay["sourceDecisionId"] == source["id"]
    assert replay["id"] != source["id"]
    changed = resources(constraints={"requiredCapabilities": ["toolCalling"]})
    with pytest.raises(ModelSelectionError, match="without explicit override"):
        select(changed, source_decision=source.as_dict())
    override = select(changed, source_decision=source.as_dict(), override=True)
    assert dict(override["selectedModelRef"]) == ref_record(DEFAULT)
    assert override["sourceDecisionId"] == source["id"]
    assert store.get(source["id"]) == source.as_dict()


def test_replay_service_collects_selection_refs_and_resolver_uses_recorded_choice():
    store = InMemoryRuntimeObjectStore()
    source = select(store=store)
    corr = correlation()
    workflow_ref = ResourceRef("Workflow", "pipeline", "1.0.0")
    values = resources(change=lambda v: v.update({workflow_ref: resource_data(workflow_ref, {})}))
    store.create({"id": corr["workflowExecutionId"], "kind": "WorkflowExecution", "status": "SUCCEEDED",
        "repositoryRevision": "a"*40, "taskExecutionIds": [], "workflowRef": ref_record(workflow_ref),
        "provenance": {"actor": "test", "resourceRefs": [ref_record(workflow_ref)]}}, deterministic_key="wf")
    replay = ExecutionReplayService(store).replay(corr["workflowExecutionId"], timestamp=NOW)
    assert replay["replayProvenance"]["modelSelectionDecisions"] == [{"taskRef": ref_record(TASK_REF), "sourceDecisionId": source["id"]}]
    assert ref_record(POLICY) in replay["replayProvenance"]["resourceRefs"]
    resolved = resolve_agent(TASK_REF, AGENT_REF, values,
        correlation={**corr, "workflowExecutionId": replay["id"], "taskExecutionId": "taskexecution-abcdef123456"},
        resolved_at=NOW, store=store, workflow_execution=replay)
    assert store.get(resolved["modelSelectionDecisionId"])["selectionReason"] == "REPLAY_REUSED"
    override = ExecutionReplayService(store).replay(corr["workflowExecutionId"], overrides=["ModelSelectionPolicy:coding:2.0.0"])
    assert override["replayProvenance"]["overrides"][0]["version"] == "2.0.0"


def write_bundle(tmp_path, values):
    directories = {"Workspace": "", "Agent": "agents", "Task": "tasks", "Model": "models",
        "ModelSelectionPolicy": "model-selection", "Prompt": "prompts", "Tool": "tools", "Policy": "policies"}
    for item in values.resources:
        data = deepcopy(item.data)
        if item.kind == "Task":
            data["spec"]["inputContextTokenBudget"] = 1000
            data["spec"]["outputs"] = {"type": "object", "additionalProperties": False,
                "properties": {"summary": {"type": "string"}}, "required": ["summary"]}
        if item.kind == "Agent":
            data["spec"].pop("outputSchema", None)
        path = tmp_path / ".ai" / directories[item.kind] / ("workspace.yaml" if item.kind == "Workspace" else item.name+".yaml")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")


def test_loader_discovers_policies_and_preserves_declared_candidate_order(tmp_path):
    write_bundle(tmp_path, resources())
    loaded = ResourceLoader(tmp_path).load()
    assert loaded.get(POLICY).data["spec"]["candidates"] == [ref_record(PREFERRED), ref_record(DEFAULT)]
    assert POLICY in loaded.get(AGENT_REF).references
    assert select(loaded)["status"] == "SUCCEEDED"


@pytest.mark.parametrize("change", [
    lambda v: v[POLICY]["spec"]["candidates"].append(ref_record(PREFERRED)),
    lambda v: v[POLICY]["spec"].update(candidates=[]),
    lambda v: v[POLICY]["spec"]["candidates"][0].update(version="latest"),
    lambda v: v[POLICY]["spec"].update(candidates=[ref_record(PREFERRED)]),
    lambda v: v[POLICY]["spec"].update(constraints={"maxCostUsd": 1}) or [v[r]["spec"].pop("pricing") for r in (PREFERRED, DEFAULT)],
    lambda v: v[PREFERRED]["spec"]["capabilities"].update(maxOutputTokens=2000),
    lambda v: v[PREFERRED]["spec"]["pricing"].update(effectiveAt="not-a-date"),
])
def test_loader_rejects_invalid_selection_contracts(tmp_path, change):
    write_bundle(tmp_path, resources(change=change))
    with pytest.raises(ResourceValidationError):
        ResourceLoader(tmp_path).load()


def test_composition_rejects_unregistered_candidates_even_if_not_first():
    values = resources(change=lambda v: v[DEFAULT]["spec"].update(provider="anthropic"))
    with pytest.raises(ModelSelectionError, match="no configured provider"):
        validate_selection_providers(values, ("openai",))
    validate_selection_providers(values, ("openai", "anthropic"))


def test_existing_models_and_agents_without_policy_keep_static_resolution():
    resolved = resolve_agent(TASK_REF, AGENT_REF, collection(), correlation=correlation(), resolved_at=NOW)
    assert dict(resolved["modelRef"]) == ref_record(DEFAULT)
    assert "modelSelectionDecisionId" not in resolved


def test_decision_fixture_and_policy_fixture_are_schema_valid():
    from aep.model_selection import _validator

    root = Path(__file__).parents[1]
    policy = json.loads((root / "fixtures/resources/valid/model-selection-policy.json").read_text())
    assert list(_validator("resources", "modelselectionpolicy").iter_errors(policy)) == []
    decision = json.loads((root / "fixtures/runtime/valid/modelselectiondecision.json").read_text())
    assert ModelSelectionDecision.from_mapping(decision)["status"] == "SUCCEEDED"


def test_handler_persists_selection_before_dispatch_and_uses_selected_configuration():
    from aep.resource_loader import ResourceCollection
    from aep.model_invocation import ModelResponse, ModelUsage
    from test_analyze_issue import (resource_collection, resource, setup_handler,
        VALID_ANALYSIS, TASK_EXECUTION_ID)

    base, task = resource_collection()
    agent = base.by_kind("Agent")[0]
    agent.data["spec"]["modelSelectionRef"] = ref_record(POLICY)
    preferred = resource("Model", "preferred", {"provider": "local", "model": "selected-slug"})
    policy = resource("ModelSelectionPolicy", "coding", {"strategy": "DECLARED_ORDER",
        "candidates": [ref_record(preferred), agent.data["spec"]["modelRef"]],
        "constraints": {"maxOutputTokens": 100}})
    bundle = ResourceCollection(base.workspace, (*base.resources, preferred, policy))
    store, handler, task, adapter = setup_handler(
        ModelResponse(output=VALID_ANALYSIS, usage=ModelUsage(10, 5), latency_ms=1),
        resource_set=(bundle, task))
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert result.succeeded
    resolved = store.get(store.get(TASK_EXECUTION_ID)["resolvedAgentId"])
    decision = store.get(resolved["modelSelectionDecisionId"])
    assert decision["selectedModelRef"] == ref_record(preferred)
    assert adapter.requests[0].configuration.model == "selected-slug"
    assert adapter.requests[0].configuration.token_limit == 100


def test_optional_metadata_remains_optional_for_unconstrained_policy():
    values = resources(change=lambda v: v[PREFERRED]["spec"].pop("capabilities"))
    assert select(values, input_tokens=100)["status"] == "SUCCEEDED"


def test_replay_rejects_drift_in_selected_model_snapshot():
    source = select().as_dict()
    changed = resources(change=lambda v: v[PREFERRED]["spec"].update(model="changed-under-same-version"))
    with pytest.raises(ModelSelectionError, match="pinned evidence"):
        select(changed, source_decision=source)


def test_missing_reference_and_malformed_metadata_fail_at_load(tmp_path):
    from aep.resource_loader import MissingResourceReferenceError

    values = resources(change=lambda v: v[POLICY]["spec"]["candidates"][0].update(name="missing"))
    write_bundle(tmp_path, values)
    with pytest.raises(MissingResourceReferenceError):
        ResourceLoader(tmp_path).load()


@pytest.mark.parametrize("invalid", [float("inf"), float("nan")])
def test_nonfinite_cost_constraints_are_rejected(invalid):
    with pytest.raises(ModelSelectionError):
        intersect_constraints([{"maxCostUsd": invalid}])


def test_monetary_ceiling_covers_configured_retry_attempts():
    values = resources(constraints={"maxCostUsd": 0.0003, "maxInputTokens": 100},
        change=lambda v: v[PREFERRED]["spec"].update(retryPolicy={"maxAttempts": 2}))
    result = select(values)
    assert dict(result["selectedModelRef"]) == ref_record(DEFAULT)
    assert result["rejectedCandidates"][0]["reason"] == "COST_LIMIT_EXCEEDED"


def test_loader_validates_strict_output_for_nondefault_openai_candidate(tmp_path):
    values = resources(change=lambda v: v[DEFAULT]["spec"].update(provider="local"))
    write_bundle(tmp_path, values)
    path = tmp_path / ".ai/tasks/analyze-issue.yaml"
    data = json.loads(path.read_text())
    data["spec"]["outputs"] = {"type": "object"}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ResourceValidationError, match="spec.outputs"):
        ResourceLoader(tmp_path).load()


def test_supplied_budget_snapshot_is_immutable_evidence_only():
    snapshot = {"scopeId": "workflow-budget", "remaining": {"maxModelInvocations": 0}}
    result = select(budget_snapshot=snapshot)
    snapshot["remaining"]["maxModelInvocations"] = 10
    assert result["budgetSnapshot"]["remaining"]["maxModelInvocations"] == 0
    # AEP-081 records the snapshot; AEP-083 owns candidate budget admission.
    assert result["status"] == "SUCCEEDED"


def test_resume_rejects_resource_content_drift_without_rewriting_decision():
    store = InMemoryRuntimeObjectStore()
    source = select(store=store)
    changed = resources(change=lambda v: v[PREFERRED]["spec"].update(model="drifted"))
    with pytest.raises(ModelSelectionError, match="pinned evidence"):
        select(changed, store=store)
    assert store.get(source["id"]) == source.as_dict()


def test_replay_fails_closed_when_resolved_agent_loses_selection_evidence():
    from aep.execution_replay import ReplayError
    from test_execution_replay import _store

    store, root = _store()
    store.create({"id": "resolved-missing", "kind": "ResolvedAgent",
        "workflowExecutionId": root["id"], "modelSelectionDecisionId": "missing-decision",
        "modelRef": ref_record(PREFERRED)}, deterministic_key="resolved-missing")
    with pytest.raises(ReplayError, match="selection decision is missing"):
        ExecutionReplayService(store).replay(root["id"])


def test_execution_selection_constraints_cannot_be_replaced_after_binding():
    store = InMemoryRuntimeObjectStore()
    store.create({"id": "workflow-constraints", "kind": "WorkflowExecution", "status": "RUNNING",
        "modelSelectionConstraints": {"allowedProviders": ["openai"]}}, deterministic_key="constraints")
    with pytest.raises(ValueError, match="protected fields"):
        store.update_status("workflow-constraints", "RUNNING", changes={
            "modelSelectionConstraints": {"allowedProviders": ["openai", "local"]}})
