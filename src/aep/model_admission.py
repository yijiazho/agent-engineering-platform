"""Atomic candidate selection and admission into the existing execution ledger."""

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict
from typing import Any

from aep.agent_resolver import AgentResolutionError, ResolvedAgent, resolve_agent
from aep.execution_budgets import (
    BudgetReservation, ExecutionBudgetExceeded, TaskBudget, TaskBudgetManager, _estimate_cost,
)
from aep.model_selection import select_model
from aep.resource_loader import ResourceCollection, ResourceRef
from aep.runtime_store import RuntimeObjectStore


def resolve_agent_with_budget(
    task_ref: ResourceRef, agent_ref: ResourceRef, resources: ResourceCollection, *,
    correlation: Mapping[str, Any], resolved_at: str, store: RuntimeObjectStore,
    workflow_execution: Mapping[str, Any], input_tokens: int | None = None,
    validate_resolved: Callable[[Mapping[str, Any]], None] | None = None,
    invocation_output_schema: Mapping[str, Any] | None = None,
) -> tuple[ResolvedAgent, TaskBudget | None]:
    """Return a pinned Agent and its already admitted budget, without dispatching.

    Candidate plans use the same immutable ledger snapshot. Only the winning
    plan is written. Decisions, reservations, and the recovery link share one
    store transaction and, for durable stores, one checkpoint.
    A trusted invocation schema is bound before persistence, after validation of
    the declared Agent contract. Recovery requires the same bound schema.
    """
    task = resources.get(task_ref)
    agent = resources.get(agent_ref)
    task_id = correlation["taskExecutionId"]
    workflow_id = workflow_execution["id"]
    estimated = max(1, input_tokens or 0)

    def bind_schema(resolved, *, existing=False):
        record = resolved.as_dict()
        declared = record
        if existing and invocation_output_schema is not None:
            declared = {**record, "outputSchema": deepcopy(agent.data["spec"].get(
                "outputSchema", task.data["spec"].get("outputs")))}
        if validate_resolved is not None:
            validate_resolved(declared)
        if invocation_output_schema is not None:
            projected = deepcopy(dict(invocation_output_schema))
            if existing and record["outputSchema"] != projected:
                raise AgentResolutionError("TaskExecution already has a different invocation outputSchema")
            record["outputSchema"] = projected
        return ResolvedAgent.from_mapping(record)

    if "modelSelectionRef" not in agent.data["spec"]:
        resolved = resolve_agent(task_ref, agent_ref, resources, correlation=correlation,
            resolved_at=resolved_at, store=store, workflow_execution=workflow_execution,
            input_tokens=input_tokens)
        resolved = bind_schema(resolved)
        model = resources.get(ResourceRef.from_mapping(dict(resolved["modelRef"])))
        budget = TaskBudgetManager(store, resources, lambda: resolved_at).prepare(
            workflow_execution=workflow_execution, task_execution=store.get(task_id),
            task=task, agent=agent, model=model)
        return resolved, budget

    def operation(view):
        workflow = view.get(workflow_id)
        execution = view.get(task_id)
        manager = TaskBudgetManager(view, resources, lambda: resolved_at)
        prior = execution.get("modelAdmission")
        if prior is not None:
            if execution.get("modelAdmissionRejection") is not None:
                return ExecutionBudgetExceeded(execution["modelAdmissionRejection"])
            if "blockedDecision" in prior:
                return ExecutionBudgetExceeded(prior["blockedDecision"])
            resolved = ResolvedAgent.from_mapping(view.get(prior["resolvedAgentId"]))
            resolved = bind_schema(resolved, existing=True)
            # Recheck pinned inputs without reserving again or changing evidence.
            decision = view.get(prior["modelSelectionDecisionId"])
            select_model(resources, task=task, agent=agent,
                workflow=resources.get(ResourceRef.from_mapping(dict(workflow["workflowRef"]))),
                correlation=correlation, created_at=resolved_at, input_tokens=input_tokens,
                execution_constraints=workflow.get("modelSelectionConstraints"), source_decision=decision)
            model = resources.get(ResourceRef.from_mapping(dict(resolved["modelRef"])))
            budget = manager.prepare(workflow_execution=workflow, task_execution=execution,
                                     task=task, agent=agent, model=model, require_pinned_pricing=True)
            if budget is not None:
                _restore_reservation(budget, prior["reservation"], prior["reserved"])
            return resolved, budget

        winning: dict[str, Any] = {}
        denials = []
        snapshot = {"consumption": workflow.get("budgetConsumption", {})}

        def admit(model, output_tokens):
            budget = manager.prepare(workflow_execution=workflow, task_execution=execution,
                                     task=task, agent=agent, model=model, initialize=False, require_pinned_pricing=True)
            if budget is None:
                winning.update(model=model, budget=None)
                return None
            spec = model.data["spec"]
            caps = spec.get("capabilities", {})
            bounds = [v for v in (output_tokens, spec.get("tokenLimit"), caps.get("maxOutputTokens")) if v is not None]
            if "contextWindow" in caps:
                bounds.append(caps["contextWindow"] - estimated)
            output = min(bounds) if bounds else None
            try:
                reservation = budget.plan(estimated_input_tokens=estimated,
                    configured_output_token_limit=output,
                    configured_provider_attempts=spec.get("retryPolicy", {}).get("maxAttempts", 1),
                    timestamp=resolved_at, ledger=(workflow, execution))
            except ExecutionBudgetExceeded as error:
                denial = {**error.decision, "minimumRequirement": {
                    "inputTokens": estimated, "outputTokens": 1, "providerAttempts": 1,
                    "costUsd": _estimate_cost(budget.resolved.model_pricing, estimated, 1)
                    if budget.resolved.model_pricing is not None else None}}
                denials.append(denial)
                return denial
            winning.update(model=model, budget=budget, reservation=reservation)
            snapshot["allowance"] = {"modelRef": dict(kind=model.kind, name=model.name, version=model.version),
                "configuredOutputTokenLimit": output_tokens,
                "configuredProviderAttempts": spec.get("retryPolicy", {}).get("maxAttempts", 1),
                "effectiveOutputTokenLimit": reservation.effective_output_token_limit,
                "effectiveProviderAttemptLimit": reservation.max_provider_attempts,
                "estimatedInputTokens": reservation.estimated_input_tokens,
                "reservedOutputTokens": reservation.reserved_output_tokens,
                "reservedCostUsd": reservation.reserved_cost_usd}
            return None

        try:
            resolved = resolve_agent(task_ref, agent_ref, resources, correlation=correlation,
                resolved_at=resolved_at, store=view, workflow_execution=workflow,
                input_tokens=input_tokens,
                budget_snapshot=snapshot,
                admit_candidate=admit)
        except AgentResolutionError as error:
            if not denials or "decision" not in error.details:
                return error
            selection = error.details["decision"]
            blocked = {**denials[-1], "budgetReason": denials[-1]["reason"],
                       "reason": selection["selectionReason"],
                       "message": selection["selectionReason"],
                       "modelSelectionDecisionId": selection["id"]}
            view.update_status(task_id, "RUNNING", expected_status="RUNNING", updated_at=resolved_at,
                changes={"budgetDecision": blocked, "modelAdmission": {"blockedDecision": blocked}})
            return ExecutionBudgetExceeded(blocked)

        resolved = bind_schema(resolved)
        budget = winning["budget"]
        admission = {"resolvedAgentId": resolved["id"],
                     "modelSelectionDecisionId": resolved["modelSelectionDecisionId"]}
        if budget is not None:
            manager._initialize_evidence(workflow, execution, budget.resolved, resolved_at)
            changes = budget._planned_changes
            view.mutate_execution_budget(workflow_id, task_id,
                mutate=lambda w, t: changes, updated_at=resolved_at)
            admission.update(reservation=asdict(winning["reservation"]), reserved=budget._reservation)
            _restore_reservation(budget, admission["reservation"], admission["reserved"])
        view.create(resolved.as_dict(), deterministic_key=f"resolved-agent:{task_id}")
        view.update_status(task_id, "RUNNING", expected_status="RUNNING", updated_at=resolved_at,
                           changes={"modelAdmission": admission})
        return resolved, budget

    result = store.model_admission(operation)
    if isinstance(result, Exception):
        raise result
    resolved, budget = result
    if budget is not None:
        budget._store = store
    return resolved, budget


def _restore_reservation(budget, reservation, reserved):
    budget._selection_reservation = BudgetReservation(**reservation)
    budget._reservation = dict(reserved)
