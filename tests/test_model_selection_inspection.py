from copy import deepcopy
import json
from pathlib import Path

import pytest

from aep.inspection_cli import ExecutionInspector, InspectionError, main, _human
from test_inspection_cli import _records, _checkpoint


ROOT = Path(__file__).parents[1]
PRIVATE = "PRIVATE_PROVIDER_PROMPT_SOURCE_CREDENTIAL"


def records(*, reason="BUDGET_CONSTRAINED", reported="vendor/actual", cost=0.25, fidelity="EXACT"):
    values = _records()
    workflow, task, context = values[:3]
    choice = json.loads((ROOT / "fixtures/runtime/valid/modelselectiondecision-budget-constrained.json").read_text(encoding="utf-8"))
    choice.update(id="selection-1", taskExecutionId=task["id"], traceId=task["traceId"], selectionReason=reason)
    choice["provenance"].update(workflowExecutionId=workflow["id"], taskExecutionId=task["id"])
    task["taskRef"] = deepcopy(choice["taskRef"])
    choice["selectedModelSnapshot"]["spec"].update(provider="openrouter", model="vendor/requested",
        providerRouting={"endpoint": "chosen-endpoint"}, parameters={"opaque": PRIVATE})
    choice["selectedModelSnapshot"]["metadata"]["description"] = PRIVATE
    rule = {"value": 4, "scope": "Workflow", "resourceRef": workflow["workflowRef"]}
    limits = {"maxModelInvocations": rule, "maxInputTokens": dict(rule, value=100),
        "maxOutputTokens": dict(rule, value=100), "maxElapsedMs": dict(rule, value=1000),
        "maxCostUsd": dict(rule, value=1)}
    consumption = {"modelInvocations": 2, "reservedModelInvocations": 1, "inputTokens": 10,
        "reservedInputTokens": 5, "outputTokens": 5, "reservedOutputTokens": 2, "elapsedMs": 20,
        "costUsd": 0.25, "reservedCostUsd": 0.1, "costStatus": "EXACT"}
    workflow["executionBudget"] = {"limits": limits}
    workflow["budgetConsumption"] = {"workflow": consumption}
    task.update(contextPackageId=context["id"], resolvedAgentId="resolved-1", agentInvocationIds=["agent-1"],
        executionBudget={"scopes": {s: limits for s in ("workflow", "task", "agent")}},
        budgetConsumption={s: consumption for s in ("workflow", "task", "agent")},
        modelAdmission={"modelSelectionDecisionId": choice["id"], "resolvedAgentId": "resolved-1",
            "reserved": {"modelInvocations": 2, "inputTokens": 10, "outputTokens": 5, "costUsd": .1},
            "reservation": {"decision": {"allowed": True, "reason": "BUDGET_ALLOWED"}}})
    resolved = {"id": "resolved-1", "kind": "ResolvedAgent", "traceId": task["traceId"],
        "taskExecutionId": task["id"], "provenance": {"workflowExecutionId": workflow["id"]},
        "modelSelectionDecisionId": choice["id"], "modelRef": choice["selectedModelRef"]}
    agent = {"id": "agent-1", "kind": "AgentInvocation", "traceId": task["traceId"],
        "taskExecutionId": task["id"], "provenance": {"workflowExecutionId": workflow["id"]},
        "resolvedAgentId": resolved["id"], "contextPackageId": context["id"], "status": "SUCCEEDED",
        "modelInvocationIds": ["model-1"], "modelSelectionDecisionId": choice["id"], "output": PRIVATE}
    model = {"id": "model-1", "kind": "ModelInvocation", "traceId": task["traceId"],
        "provenance": {"workflowExecutionId": workflow["id"], "taskExecutionId": task["id"]},
        "agentInvocationId": agent["id"], "modelSelectionDecisionId": choice["id"], "status": "SUCCEEDED",
        "modelRef": choice["selectedModelRef"], "modelConfiguration": {
            "provider": "openrouter", "model": "vendor/requested", "tokenLimit": 50,
            "providerRouting": {"endpoint": "chosen-endpoint"}, "retryPolicy": {"maxAttempts": 2},
            "parameters": {"opaque": PRIVATE}},
        "providerMetadata": {"provider": "openrouter", "providerModel": reported,
            "inferenceProvider": "Actual Provider", "attemptCount": 2,
            "opaque": PRIVATE, "error": {"detail": PRIVATE}, "request": {"opaque": PRIVATE},
            "attempts": [{"attempt": 1, "code": "unavailable", "response": PRIVATE},
                         {"attempt": 2, "code": "completed", "promptBody": PRIVATE}]},
        "tokenUsage": {"input": 10, "output": 5}, "costSource": fidelity,
        "effectiveOutputTokenLimit": 25, "effectiveProviderAttemptLimit": 2,
        "budgetCharge": {"invocationCount": 2, "inputTokens": 10, "outputTokens": 5,
            "costUsd": cost, "costStatus": fidelity, "opaque": PRIVATE},
        "providerRequest": PRIVATE, "providerResponse": PRIVATE}
    if cost is not None:
        model["cost"] = cost
    return [*values, choice, resolved, agent, model]


def inspector(values):
    return ExecutionInspector({item["id"]: item for item in values})


@pytest.mark.parametrize("object_id,kind", [("task-1", "TaskExecution"), ("agent-1", None), ("wf-1", "WorkflowExecution")])
def test_show_adds_selection_and_preserves_budget_and_authored_order(object_id, kind):
    report = inspector(records()).show(object_id, kind)
    selection = report["tasks"][0]["modelSelection"] if object_id == "wf-1" else report["modelSelection"]
    assert selection["state"] == "RECORDED"
    choice = selection["decisions"][0]
    assert [c["name"] for c in choice["candidates"]] == ["preferred", "default-reasoning"]
    assert choice["selectionReason"] == "BUDGET_CONSTRAINED"
    assert choice["pricingIdentity"]["modelRef"] == choice["selectedModelRef"]
    budget = report["budget"] if object_id == "wf-1" else report["budget"]["workflow"]
    assert budget["reserved"]["maxModelInvocations"] == 1
    assert budget["remaining"]["maxModelInvocations"] == 1
    text = _human(report)
    assert "BUDGET_CONSTRAINED" in text and "reserved=1" in text


@pytest.mark.parametrize("reason,constraint", [("CAPABILITY_MISSING", "reasoning"),
    ("CONTEXT_WINDOW_TOO_SMALL", "contextWindow"), ("PROVIDER_DISALLOWED", "provider"),
    ("PRICE_UNAVAILABLE", "pricing"), ("BUDGET_INSUFFICIENT", "maxCostUsd")])
def test_each_rejected_constraint_class_is_rendered(reason, constraint):
    values = records()
    choice = next(v for v in values if v["kind"] == "ModelSelectionDecision")
    choice["rejectedCandidates"][0].update(reason=reason, constraint=constraint)
    output = inspector(values).show("task-1", "TaskExecution")["modelSelection"]["decisions"][0]
    assert output["rejectedCandidates"][0]["reason"] == reason
    assert output["rejectedCandidates"][0]["constraint"] == constraint
    assert reason in _human({"modelSelection": {"state": "RECORDED", "decisions": [output]}})


def test_persisted_constraints_and_rate_hints_are_safe_and_preserved():
    values = records()
    choice = next(v for v in values if v["kind"] == "ModelSelectionDecision")
    choice["constraints"] = {"requiredCapabilities": ["reasoning"], "minContextWindow": 5000, "opaque": PRIVATE}
    values[-1]["providerMetadata"].update(limitTokens=1000, remainingTokens=500, rateLimitScope="MODEL")
    values[-1]["providerMetadata"]["attempts"][0].update(reservedTokens=50, resetTokensMs=1000)
    result = inspector(values).show("task-1", "TaskExecution")["modelSelection"]["decisions"][0]
    assert result["constraints"] == {"requiredCapabilities": ["reasoning"], "minContextWindow": 5000}
    evidence = result["modelInvocations"][0]["providerEvidence"]
    assert evidence["limitTokens"] == 1000 and evidence["remainingTokens"] == 500
    assert evidence["attempts"][0]["reservedTokens"] == 50
    assert evidence["attempts"][0]["resetTokensMs"] == 1000
    assert PRIVATE not in json.dumps(result)


def test_explain_links_retry_usage_and_reconciliation_and_actual_identity():
    report = inspector(records()).explain("wf-1")
    choice = report["modelSelections"][0]["decisions"][0]
    assert [c["stage"] for c in choice["causalChain"]] == ["SELECTION", "ADMISSION", "MODEL_INVOCATION", "PROVIDER_USAGE", "RECONCILIATION"]
    model = choice["modelInvocations"][0]
    assert model["identity"] == {"requestedModel": "vendor/requested", "gateway": "openrouter",
        "configuredInferenceEndpoint": "chosen-endpoint", "reportedModel": "vendor/actual",
        "reportedModelState": "REPORTED", "reportedProvider": "Actual Provider",
        "reportedProviderState": "REPORTED", "modelDivergence": True}
    assert [a["attempt"] for a in model["providerEvidence"]["attempts"]] == [1, 2]
    assert model["tokenUsage"] == {"input": 10, "output": 5}
    assert model["reconciliation"]["invocationCount"] == 2
    assert model["configuredBounds"]["tokenLimit"] == 50
    assert model["effectiveOutputTokenLimit"] == 25
    assert "Reconciliation:" in _human(report)


@pytest.mark.parametrize("fidelity", ["EXACT", "CONFIGURED", "ESTIMATED", "UNAVAILABLE"])
def test_cost_fidelity_and_missing_identity_are_explicit(fidelity):
    values = records(reported=None, cost=None if fidelity == "UNAVAILABLE" else 0, fidelity=fidelity)
    values[-1]["providerMetadata"].pop("inferenceProvider")
    model = inspector(values).show("task-1", "TaskExecution")["modelSelection"]["decisions"][0]["modelInvocations"][0]
    assert model["cost"] == {"amount": None if fidelity == "UNAVAILABLE" else 0, "fidelity": fidelity}
    assert model["identity"]["modelDivergence"] is None
    assert model["identity"]["reportedProviderState"] == "UNAVAILABLE"


@pytest.mark.parametrize("reason", ["MODEL_SELECTION_NO_ELIGIBLE_CANDIDATE", "BUDGET_INSUFFICIENT", "BUDGET_INSUFFICIENT_FOR_ALL_CANDIDATES"])
def test_failed_selection_without_a_resolved_agent_is_still_discoverable(reason):
    values = records(reason=reason)
    values = [v for v in values if v["kind"] not in {"AgentInvocation", "ModelInvocation", "ResolvedAgent"}]
    task = values[1]
    for field in ("resolvedAgentId", "agentInvocationIds", "modelAdmission"):
        task.pop(field, None)
    task["status"] = "FAILED"
    values[0]["status"] = "FAILED"
    choice = next(v for v in values if v["kind"] == "ModelSelectionDecision")
    choice.update(status="FAILED", selectedModelRef=None, selectedModelSnapshot=None, pricingIdentity=None)
    report = inspector(values).explain("wf-1")
    assert report["reason"] == reason
    assert report["outcome"] == "MODEL_SELECTION_BLOCKED"
    assert not report["modelSelections"][0]["decisions"][0]["modelInvocations"]


def test_historical_records_report_not_recorded_without_inventing_selection():
    report = inspector(_records()).show("task-1", "TaskExecution")
    assert report["modelSelection"] == {"state": "NOT_RECORDED", "decisions": [],
        "ledger": {"workflowExecutionId": "wf-1", "sourceExecutionId": None}}
    assert "NOT_RECORDED" in _human(report)


def test_replay_lineage_and_resume_are_read_only_and_machine_output_is_identical(tmp_path, capsys):
    values = records(reason="REPLAY_REUSED")
    next(v for v in values if v["kind"] == "ModelSelectionDecision")["sourceDecisionId"] = "source-choice"
    values[0]["sourceExecutionId"] = "source-execution"
    state = _checkpoint(tmp_path, values)
    original = state.read_bytes()
    args = ["--state-file", str(state), "--output", "json", "executions", "show", "wf-1"]
    assert main(args) == 0
    first = capsys.readouterr().out
    assert main(args) == 0
    assert capsys.readouterr().out == first
    choice = json.loads(first)["modelSelections"][0]["decisions"][0]
    assert choice["sourceDecisionId"] == "source-choice"
    assert json.loads(first)["modelSelections"][0]["ledger"] == {
        "workflowExecutionId": "wf-1", "sourceExecutionId": "source-execution"}
    assert state.read_bytes() == original


@pytest.mark.parametrize("mode", ["resume", "replay"])
def test_inspection_uses_the_current_ledger_without_reset_or_source_consumption(mode):
    values = records()
    if mode == "replay":
        source = deepcopy(values[0])
        source.update(id="source-execution", traceId="source-trace", taskExecutionIds=[])
        source["budgetConsumption"]["workflow"]["costUsd"] = 900
        source["privateBody"] = PRIVATE
        values[0]["sourceExecutionId"] = source["id"]
        choice = next(v for v in values if v["kind"] == "ModelSelectionDecision")
        choice.update(sourceDecisionId="source-choice", selectionReason="REPLAY_REUSED")
        values.append(source)
    view = inspector(values)
    first = view.execution("wf-1")
    assert view.execution("wf-1") == first
    assert first["budget"]["consumed"]["maxCostUsd"] == 0.25
    assert PRIVATE not in json.dumps(first)


def test_unsafe_debug_is_explicit_and_historical_empty_execution_is_not_recorded(tmp_path, capsys):
    state = _checkpoint(tmp_path, records())
    assert main(["--state-file", str(state), "--output", "json", "--unsafe-debug", "invocations", "show", "model-1"]) == 0
    assert PRIVATE in capsys.readouterr().out
    values = _records()
    values[0]["taskExecutionIds"] = []
    view = inspector([values[0]])
    assert view.execution("wf-1")["modelSelectionState"] == "NOT_RECORDED"
    assert "NOT_RECORDED" in _human(view.execution("wf-1"))


def test_documented_two_agent_checkpoint_is_valid_and_uses_no_live_resources(monkeypatch):
    from aep.model_selection import _validator
    from aep.resource_loader import ResourceLoader
    import aep.model_selection as selector
    data = json.loads((ROOT / "fixtures/inspection/model-selection.json").read_text(encoding="utf-8"))["objects"]
    for value in data.values():
        _validator("runtime", value["kind"].lower()).validate(value)
    def unavailable(*args, **kwargs):
        raise AssertionError("inspection must use persisted evidence only")
    monkeypatch.setattr(ResourceLoader, "load", unavailable)
    monkeypatch.setattr(selector, "select_model", unavailable)
    view = ExecutionInspector(data)
    report = view.execution("workflowexecution-084000000001")
    choices = [item["decisions"][0] for item in report["modelSelections"]]
    assert [item["selectedModelRef"]["name"] for item in choices] == ["router-efficient", "router-coding"]
    assert [item["policyRef"]["name"] for item in choices] == ["issue-analyzer-models", "planner-models"]
    assert view.explain("workflowexecution-084000000001")["modelSelections"] == report["modelSelections"]
    assert report == ExecutionInspector(dict(reversed(list(data.items())))).execution("workflowexecution-084000000001")


@pytest.mark.parametrize("command", [["executions", "show", "wf-1"], ["tasks", "show", "task-1"],
    ["invocations", "show", "agent-1"], ["invocations", "show", "model-1"], ["explain", "wf-1"]])
@pytest.mark.parametrize("output", ["json", "human"])
def test_default_output_drops_private_snapshot_and_provider_data(tmp_path, capsys, command, output):
    state = _checkpoint(tmp_path, records())
    assert main(["--state-file", str(state), "--output", output, *command]) == 0
    assert PRIVATE not in capsys.readouterr().out


@pytest.mark.parametrize("corrupt", ["owner", "decision", "model", "missing", "task", "snapshot", "pricing"])
def test_cross_execution_or_inconsistent_links_fail_closed(corrupt):
    values = records()
    if corrupt == "owner":
        next(v for v in values if v["kind"] == "ModelSelectionDecision")["provenance"]["workflowExecutionId"] = "other"
    elif corrupt == "decision":
        values[-2]["modelSelectionDecisionId"] = "other"
    elif corrupt == "model":
        values[-1]["modelRef"] = {"kind": "Model", "name": "wrong", "version": "1.0.0"}
    elif corrupt == "task":
        next(v for v in values if v["kind"] == "ModelSelectionDecision")["taskRef"]["version"] = "2.0.0"
    elif corrupt == "snapshot":
        next(v for v in values if v["kind"] == "ModelSelectionDecision")["selectedModelSnapshot"]["metadata"]["name"] = "wrong"
    elif corrupt == "pricing":
        next(v for v in values if v["kind"] == "ModelSelectionDecision")["pricingIdentity"]["modelRef"] = {"kind": "Model", "name": "wrong", "version": "1.0.0"}
    else:
        values = [v for v in values if v["kind"] != "ModelSelectionDecision"]
    with pytest.raises(InspectionError, match="reference|binding"):
        inspector(values).show("task-1", "TaskExecution")


@pytest.mark.parametrize("object_id", ["model-1", "task-1", "agent-1", "wf-1", "explain"])
def test_reconciliation_preserves_configured_rules_and_provenance(object_id):
    from aep.execution_budgets import BudgetLimit, summarize_limits

    values = records()
    dimensions = {"maxModelInvocations": 4, "maxInputTokens": 100,
                  "maxOutputTokens": 100, "maxElapsedMs": 1000, "maxCostUsd": 1.0}
    remaining = {}
    for scope, kind in (("workflow", "Workflow"), ("task", "Task"), ("agent", "Agent")):
        ref = {"kind": kind, "name": scope + "-budget", "version": "1.0.0"}
        limits = {name: BudgetLimit(name, amount, kind, ref) for name, amount in dimensions.items()}
        remaining[scope] = summarize_limits(limits, {"modelInvocations": 1, "inputTokens": 10,
            "outputTokens": 5, "elapsedMs": 20, "costUsd": .25, "reservedCostUsd": .1})
    values[-1]["budgetCharge"]["remaining"] = deepcopy(remaining)
    # Unknown nested data must still be excluded from the safe projection.
    for section in values[-1]["budgetCharge"]["remaining"].values():
        section["configured"]["maxCostUsd"]["opaque"] = PRIVATE
        section["configured"]["maxCostUsd"]["resourceRef"]["opaque"] = PRIVATE
        section["consumed"]["opaque"] = PRIVATE
    view = inspector(values)
    report = view.explain("wf-1") if object_id == "explain" else view.show(object_id, {"task-1": "TaskExecution", "wf-1": "WorkflowExecution"}.get(object_id))
    if object_id == "model-1":
        charges = [report["budgetCharge"], report["modelEvidence"]["reconciliation"]]
    else:
        selection = report["modelSelections"][0] if object_id in {"wf-1", "explain"} else report["modelSelection"]
        choice = selection["decisions"][0]
        charges = [choice["modelInvocations"][0]["reconciliation"], choice["causalChain"][-1]["charge"]]
    for projected in charges:
        assert projected["remaining"] == remaining
    assert PRIVATE not in json.dumps(report)


def admission_checkpoint():
    values = [v for v in records() if v["id"] not in {"agent-1", "model-1"}]
    task = next(v for v in values if v["id"] == "task-1")
    task.pop("resolvedAgentId")
    task["agentInvocationIds"] = []
    task["status"] = "RUNNING"
    return values


@pytest.mark.parametrize("command", [["tasks", "show", "task-1"],
    ["executions", "show", "wf-1"], ["explain", "wf-1"]])
def test_admission_checkpoint_before_task_attachment_is_inspectable(tmp_path, capsys, command):
    values = admission_checkpoint()
    state = _checkpoint(tmp_path, values)
    before = state.read_bytes()
    args = ["--state-file", str(state), "--output", "json", *command]
    assert main(args) == 0
    first = capsys.readouterr().out
    report = json.loads(first)
    selection = report["modelSelection"] if command[0] == "tasks" else report["modelSelections"][0]
    assert selection["state"] == "RECORDED"
    assert selection["decisions"][0]["id"] == "selection-1"
    assert selection["decisions"][0]["admission"]["reservation"]["costUsd"] == .1
    assert selection["decisions"][0]["modelInvocations"] == []
    assert main(args) == 0
    assert capsys.readouterr().out == first
    assert state.read_bytes() == before


@pytest.mark.parametrize("corruption", ["missing", "kind", "owner", "decision", "conflicting-links"])
@pytest.mark.parametrize("operation", ["task", "workflow", "explain"])
def test_admission_only_reference_is_validated(corruption, operation):
    values = admission_checkpoint()
    task = next(v for v in values if v["id"] == "task-1")
    resolved = next(v for v in values if v["id"] == "resolved-1")
    if corruption == "missing":
        values.remove(resolved)
    elif corruption == "kind":
        resolved["kind"] = "ContextPackage"
    elif corruption == "owner":
        resolved["provenance"]["workflowExecutionId"] = "other"
    elif corruption == "decision":
        resolved["modelSelectionDecisionId"] = "other"
    else:
        task["resolvedAgentId"] = "other"
        values.append(dict(deepcopy(resolved), id="other"))
    view = inspector(values)
    with pytest.raises(InspectionError) as error:
        if operation == "task":
            view.show("task-1", "TaskExecution")
        elif operation == "workflow":
            view.execution("wf-1")
        else:
            view.explain("wf-1")
    assert error.value.code == "RUNTIME_REFERENCE_MALFORMED"
