"""Trusted context negotiation and immutable scope grants (AEP-088).

The controller resolves source-backed restrictions, materializes read-only
context through the Context Builder/grounding boundary and issues immutable
``SCOPE_GRANT`` payloads through the versioned intent contracts. Agents only
submit typed ``FOLLOWUP_PROPOSAL`` payloads; they never call providers, create
Tasks, or widen their own grants.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from aep.approval import approval_digest
from aep.intent_contracts import (
    IntentContracts,
    content_digest,
    validate_payload,
)


APPROVED = "APPROVED"
DENIED = "DENIED"
INCOMPLETE = "INCOMPLETE"
REVIEW = "REVIEW"

GRANT_OPERATIONS = (
    "INSERT", "REPLACE", "DELETE", "CREATE", "REWRITE_FILE", "DELETE_FILE",
)
_V2_OPERATION_CLASSES = {
    "CREATE_FILE": frozenset({"CREATE"}),
    "UPDATE_FILE": frozenset({"INSERT", "REPLACE", "DELETE", "REWRITE_FILE"}),
    "DELETE_FILE": frozenset({"DELETE_FILE"}),
}
_DEFAULT_CONTEXT_CONFIG = {
    "maxTargets": 128,
    "maxFileBytes": 262_144,
    "maxTotalBytes": 1_048_576,
}


class ScopeGrantError(ValueError):
    """Malformed or untrusted scope/context request."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ConstraintBounds:
    """Resolved hard edit ceiling from v1 or v2 intent constraints."""

    allowed_paths: frozenset[str] | None = None
    forbidden_paths: frozenset[str] = frozenset()
    allowed_operations: frozenset[str] | None = None
    forbidden_operations: frozenset[str] = frozenset()
    review_reasons: tuple[str, ...] = ()

    def permits_path(self, path: str) -> bool:
        if path in self.forbidden_paths:
            return False
        return self.allowed_paths is None or path in self.allowed_paths

    def permits_operations(self, operations: Iterable[str]) -> bool:
        values = set(operations)
        if values & self.forbidden_operations:
            return False
        return self.allowed_operations is None or values <= self.allowed_operations


def _intersect_optional(current: frozenset[str] | None, incoming: frozenset[str]) -> frozenset[str]:
    return incoming if current is None else current & incoming


def resolve_constraint_bounds(intent: Mapping[str, Any]) -> ConstraintBounds:
    """Resolve path/operation restrictions separately from semantic outcomes.

    Semantic constraints and any recorded ambiguity never widen authority and
    are reported as review reasons. This function does not read the repository.
    """

    version = intent.get("schemaVersion")
    review: list[str] = []
    allowed_paths: frozenset[str] | None = None
    forbidden_paths: set[str] = set()
    allowed_operations: frozenset[str] | None = None
    forbidden_operations: set[str] = set()
    if version == "2.0.0":
        if intent.get("ambiguities"):
            review.append("AMBIGUOUS_INTENT")
        assessment = intent.get("assessment")
        if isinstance(assessment, Mapping) and assessment.get("routing") == "REVIEW_REQUIRED":
            review.append("REVIEW_REQUIRED_INTENT")
        for constraint in intent.get("constraints", ()):
            if not isinstance(constraint, Mapping):
                review.append("MALFORMED_CONSTRAINT")
                continue
            if constraint.get("ambiguities"):
                review.append("AMBIGUOUS_CONSTRAINT")
            kind = constraint.get("kind")
            if kind == "SEMANTIC":
                review.append("SEMANTIC_CONSTRAINT")
            elif kind == "PATH_SET":
                paths = frozenset(str(item) for item in constraint.get("paths", ()) if isinstance(item, str))
                if not paths:
                    review.append("AMBIGUOUS_CONSTRAINT")
                else:
                    allowed_paths = _intersect_optional(allowed_paths, paths)
            elif kind == "OPERATIONS":
                mapped: set[str] = set()
                for operation in constraint.get("operations", ()):
                    mapped.update(_V2_OPERATION_CLASSES.get(str(operation), ()))
                if not mapped:
                    review.append("AMBIGUOUS_CONSTRAINT")
                else:
                    allowed_operations = _intersect_optional(
                        allowed_operations, frozenset(mapped)
                    )
            else:
                review.append("UNKNOWN_CONSTRAINT")
        if any(
            requirement.get("ambiguities")
            for field in ("requirements", "constraints")
            for requirement in intent.get(field, ())
            if isinstance(requirement, Mapping)
        ):
            review.append("AMBIGUOUS_INTENT")
    elif version == "1.0.0":
        constraints = intent.get("constraints") or {}
        if not isinstance(constraints, Mapping):
            raise ScopeGrantError("MALFORMED_CONSTRAINT")
        if constraints.get("allowedPaths") is not None:
            allowed_paths = frozenset(str(item) for item in constraints["allowedPaths"])
        forbidden_paths.update(str(item) for item in constraints.get("forbiddenPaths", ()))
        forbidden_operations.update(str(item) for item in constraints.get("forbiddenOperations", ()))
        if any(criterion.get("ambiguities") for criterion in intent.get("criteria", ()) if isinstance(criterion, Mapping)):
            review.append("AMBIGUOUS_INTENT")
    else:
        raise ScopeGrantError("UNSUPPORTED_CONTRACT_VERSION")
    return ConstraintBounds(
        allowed_paths=allowed_paths,
        forbidden_paths=frozenset(forbidden_paths),
        allowed_operations=allowed_operations,
        forbidden_operations=frozenset(forbidden_operations),
        review_reasons=tuple(sorted(set(review))),
    )


@dataclass(frozen=True)
class ScopePolicy:
    """Controller-owned Policy intersection for grants and context requests."""

    allowed_paths: frozenset[str] | None = None
    forbidden_paths: frozenset[str] = frozenset()
    allowed_operations: frozenset[str] | None = None
    required_approval_ids: tuple[str, ...] = ()
    reason: str | None = None

    def denies_path(self, path: str) -> bool:
        if path in self.forbidden_paths:
            return True
        return self.allowed_paths is not None and path not in self.allowed_paths

    def denies_operations(self, operations: Iterable[str]) -> bool:
        values = set(operations)
        return self.allowed_operations is not None and not values <= self.allowed_operations


def artifact_reference(metadata: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "artifactId": metadata["id"],
        "contentDigest": content_digest(payload),
        "contractType": payload["contractType"],
        "schemaVersion": payload["schemaVersion"],
    }


def _decision(
    status: str,
    code: str,
    reason: str,
    *,
    grant: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    approval_digest_value: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "decision": status,
        "code": code,
        "reason": reason,
        "grant": dict(grant) if grant is not None else None,
        "context": dict(context) if context is not None else None,
        "approvalDigest": approval_digest_value,
        "details": dict(details or {}),
    }


def _ordered_units(units: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    order = {name: index for index, name in enumerate(GRANT_OPERATIONS)}
    result = []
    for unit in sorted(units, key=lambda item: (item["groundingId"], item["path"])):
        operations = sorted(set(unit["operations"]), key=lambda name: order.get(name, 99))
        result.append({
            "groundingId": unit["groundingId"],
            "path": unit["path"],
            "preimageDigest": unit["preimageDigest"],
            "span": dict(unit["span"]) if unit.get("span") is not None else None,
            "operations": operations,
        })
    return result


def _policy_refs(contracts: IntentContracts) -> list[dict[str, str]]:
    return sorted(
        (dict(item) for item in contracts.authority.policy_refs),
        key=lambda item: (str(item.get("name", "")), str(item.get("version", ""))),
    )


class ContextNegotiationService:
    """Validate and materialize typed read-only context requests."""

    def __init__(
        self,
        contracts: IntentContracts,
        *,
        policy: ScopePolicy | None = None,
        snapshot: str | None = None,
        knowledge: Any = None,
        reader: Any = None,
        materializer: Callable[[Sequence[str], str, str], Mapping[str, Any]] | None = None,
        config: Mapping[str, Any] | None = None,
        budget_check: Callable[[str, int], bool] | None = None,
    ) -> None:
        self.contracts = contracts
        self.policy = policy or ScopePolicy()
        self.snapshot = snapshot
        self.knowledge = knowledge
        self.reader = reader
        self.materializer = materializer
        self.config = {**_DEFAULT_CONTEXT_CONFIG, **dict(config or {})}
        self.budget_check = budget_check

    def negotiate(self, proposal_reference: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve one published CONTEXT follow-up into read-only context."""

        proposal = self.contracts.read(proposal_reference)
        if proposal.get("contractType") != "FOLLOWUP_PROPOSAL":
            raise ScopeGrantError("REFERENCE_TYPE_MISMATCH")
        response = proposal["response"]
        if response.get("kind") != "CONTEXT":
            return _decision(DENIED, "UNSUPPORTED_REQUEST_KIND",
                             "context negotiation accepts only CONTEXT follow-ups")
        intent = self.contracts.read(proposal["intent"])
        return self._negotiate_response(proposal, intent, response)

    def _negotiate_response(
        self, proposal: Mapping[str, Any], intent: Mapping[str, Any],
        response: Mapping[str, Any],
    ) -> dict[str, Any]:
        bounds = resolve_constraint_bounds(intent)
        if bounds.review_reasons:
            return _decision(REVIEW, "AMBIGUOUS_INTENT",
                             "intent restrictions require review before context expansion",
                             details={"reasons": list(bounds.review_reasons)})
        paths = list(dict.fromkeys(str(path) for path in response.get("paths", ())))
        if not paths:
            return _decision(INCOMPLETE, "NO_PATHS",
                             "context request did not identify any path")
        if len(paths) > int(self.config["maxTargets"]):
            return _decision(INCOMPLETE, "LIMIT_EXCEEDED",
                             "context request exceeds the configured path limit",
                             details={"requested": len(paths),
                                      "limit": int(self.config["maxTargets"])})
        for path in paths:
            # Changed-path restrictions limit edits, not read-only context
            # discovery. Disclosure is bounded by resolved Policy and the
            # Context Builder's trusted reader.
            if self.policy.denies_path(path):
                return _decision(DENIED, "POLICY_DENIED",
                                 "requested path is denied by resolved Policy",
                                 details={"path": path})
        if self.budget_check is not None and not self.budget_check("context", len(paths)):
            return _decision(INCOMPLETE, "BUDGET_EXHAUSTED",
                             "context expansion has no remaining budget")
        materialized = self._materialize(paths)
        omissions = list(materialized.get("omissions", ()))
        targets = list(materialized.get("targets", ()))
        if omissions:
            ambiguous = any(item.get("reason") == "AMBIGUOUS" for item in omissions)
            return _decision(
                REVIEW if ambiguous else INCOMPLETE,
                "AMBIGUOUS_CONTEXT" if ambiguous else "CONTEXT_INCOMPLETE",
                "context request could not be materialized completely",
                details={"omissions": omissions},
            )
        if not targets:
            return _decision(INCOMPLETE, "CONTEXT_INCOMPLETE",
                             "context request produced no grounded targets")
        requested = set(paths)
        if any(str(target.get("path")) not in requested for target in targets):
            return _decision(INCOMPLETE, "UNREQUESTED_CONTEXT",
                             "materialized context exceeds the requested paths")
        context = {
            "intent": proposal["intent"],
            "repositoryRevision": self.contracts.authority.repository_revision,
            "snapshotDigest": materialized["snapshotDigest"],
            "targets": targets,
            # Preserve bounded source units returned by grounding so a
            # successful CONTEXT decision actually delivers the requested
            # read-only repository contents to its caller.
            "units": [dict(unit) for unit in materialized.get("units", ())],
            "omissions": [],
            "readOnly": True,
        }
        return _decision(
            APPROVED, "CONTEXT_AVAILABLE",
            "read-only context materialized at the pinned revision and snapshot",
            context=context,
            details={
                "readOnlyPaths": [target["path"] for target in targets],
                "snapshotDigest": materialized["snapshotDigest"],
            },
        )

    def _materialize(self, paths: Sequence[str]) -> Mapping[str, Any]:
        revision = self.contracts.authority.repository_revision
        snapshot = self.snapshot or ""
        if self.materializer is not None:
            return self.materializer(paths, revision, snapshot)
        if self.knowledge is None or self.reader is None:
            raise ScopeGrantError("CONTEXT_READER_UNAVAILABLE")
        from aep.intent_grounding import materialize_grounding
        requests = [
            {"path": path, "kind": "FILE", "selector": None} for path in paths
        ]
        return materialize_grounding(
            self.knowledge, self.reader, revision, snapshot, self.config, requests
        )


class ScopeGrantService:
    """Issue immutable scope grants and authorize operations against them."""

    def __init__(
        self,
        contracts: IntentContracts,
        *,
        policy: ScopePolicy | None = None,
        approval_resolver: Callable[[str, tuple[str, ...]], Iterable[str]] | None = None,
        max_units: int = 128,
        timestamp: str | None = None,
        trace_id: str | None = None,
        actor: str = "scope-grant-controller",
    ) -> None:
        self.contracts = contracts
        self.policy = policy or ScopePolicy()
        self.approval_resolver = approval_resolver
        self.max_units = max_units
        self.timestamp = timestamp
        self.trace_id = trace_id
        self.actor = actor

    def resolve_scope_followup(
        self,
        proposal_reference: Mapping[str, Any],
        *,
        plan_reference: Mapping[str, Any],
        supersedes: Mapping[str, Any] | None = None,
        task_execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a published SCOPE follow-up against the plan and context."""

        proposal = self.contracts.read(proposal_reference)
        if proposal.get("contractType") != "FOLLOWUP_PROPOSAL":
            raise ScopeGrantError("REFERENCE_TYPE_MISMATCH")
        response = proposal["response"]
        if response.get("kind") != "SCOPE":
            return _decision(DENIED, "UNSUPPORTED_REQUEST_KIND",
                             "scope negotiation accepts only SCOPE follow-ups")
        units = [
            {"groundingId": target_id, "operations": list(response["operations"])}
            for target_id in response["targetIds"]
        ]
        return self.grant(
            intent_reference=proposal["intent"],
            plan_reference=plan_reference,
            context_reference=response["context"],
            unit_requests=units,
            supersedes=supersedes,
            task_execution_id=task_execution_id,
        )

    def grant(
        self,
        *,
        intent_reference: Mapping[str, Any],
        plan_reference: Mapping[str, Any],
        context_reference: Mapping[str, Any],
        unit_requests: Sequence[Mapping[str, Any]] | None = None,
        supersedes: Mapping[str, Any] | None = None,
        task_execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and publish one immutable SCOPE_GRANT or return a decision."""

        intent = self.contracts.read(intent_reference)
        plan = self.contracts.read(plan_reference)
        context = self.contracts.read(context_reference)
        if plan.get("contractType") != "OUTCOME_PLAN":
            raise ScopeGrantError("REFERENCE_TYPE_MISMATCH")
        if context.get("contractType") != "GROUNDED_CONTEXT":
            raise ScopeGrantError("REFERENCE_TYPE_MISMATCH")
        if plan.get("intent") != intent_reference or context.get("intent") != intent_reference:
            raise ScopeGrantError("INTENT_BINDING_MISMATCH")
        if plan.get("context") is not None and plan["context"] != context_reference:
            raise ScopeGrantError("CONTEXT_BINDING_MISMATCH")
        authority = self.contracts.authority
        if not authority.policy_refs:
            return _decision(DENIED, "POLICY_DENIED",
                             "a resolved Policy reference is required before issuing a grant")
        bounds = resolve_constraint_bounds(intent)
        if bounds.review_reasons:
            return _decision(
                REVIEW, "AMBIGUOUS_INTENT",
                "intent restrictions require review before a grant can be issued",
                details={"reasons": list(bounds.review_reasons)},
            )
        if intent["schemaVersion"] == "2.0.0":
            from aep.intent_interpretation import validate_plan
            plan_report = validate_plan(plan["proposal"], intent)
            if not plan_report.get("proposalValid"):
                return _decision(
                    REVIEW, "INVALID_PLAN",
                    "the outcome plan is not valid for this intent",
                    details={"findings": [item.get("code") for item in plan_report.get("findings", ())]},
                )
            if plan_report.get("routing") == "REVIEW_REQUIRED":
                return _decision(
                    REVIEW, "PLAN_REVIEW_REQUIRED",
                    "the outcome plan requires review before edit authority can be issued",
                    details={"findings": [item.get("code") for item in plan_report.get("findings", ())]},
                )
        targets = {target["id"]: target for target in context["targets"]}
        requests = (
            [dict(item) for item in unit_requests]
            if unit_requests is not None
            else self._default_unit_requests(intent, plan, context, bounds)
        )
        if not requests:
            return _decision(INCOMPLETE, "MISSING_EDIT_CONTEXT",
                             "no grounded editable target was requested")
        if len(requests) > self.max_units:
            return _decision(INCOMPLETE, "LIMIT_EXCEEDED",
                             "grant unit request exceeds the configured limit",
                             details={"requested": len(requests), "limit": self.max_units})
        units = []
        seen_targets = set()
        read_only_targets = set(plan.get("readOnlyTargetIds", ())) if intent["schemaVersion"] == "1.0.0" else set()
        for request in requests:
            grounding_id = request.get("groundingId")
            if not isinstance(grounding_id, str) or grounding_id in seen_targets:
                return _decision(DENIED, "INVALID_UNIT_REQUEST",
                                 "grant units must reference one unique grounded target each")
            seen_targets.add(grounding_id)
            if grounding_id in read_only_targets:
                return _decision(DENIED, "READ_ONLY_TARGET",
                                 "a read-only planning target cannot receive edit authority",
                                 details={"groundingId": grounding_id})
            target = targets.get(grounding_id)
            if target is None:
                return _decision(INCOMPLETE, "UNGROUNDED_TARGET",
                                 "requested edit target is not grounded at this revision",
                                 details={"groundingId": grounding_id})
            operations = [str(item) for item in request.get("operations", ())]
            if not operations or any(item not in GRANT_OPERATIONS for item in operations):
                return _decision(DENIED, "INVALID_OPERATION",
                                 "grant unit requires bounded operation classes",
                                 details={"groundingId": grounding_id})
            if len(set(operations)) != len(operations):
                operations = list(dict.fromkeys(operations))
            path = target["path"]
            preimage = target.get("preimageDigest")
            if preimage is None and operations != ["CREATE"]:
                return _decision(DENIED, "INVALID_ABSENCE_BINDING",
                                 "an absent file permits CREATE only",
                                 details={"groundingId": grounding_id})
            if preimage is not None and "CREATE" in operations:
                return _decision(DENIED, "INVALID_ABSENCE_BINDING",
                                 "an existing target cannot use CREATE",
                                 details={"groundingId": grounding_id})
            if set(operations) & {"REWRITE_FILE", "DELETE_FILE"} and target.get("unitKind") != "FILE":
                return _decision(DENIED, "WHOLE_FILE_AUTHORITY_REQUIRED",
                                 "whole-file rewrite or deletion requires an explicit FILE unit",
                                 details={"groundingId": grounding_id})
            if not bounds.permits_path(path):
                return _decision(DENIED, "USER_RESTRICTION_VIOLATION",
                                 "requested target is outside the user's path restriction",
                                 details={"path": path})
            if not bounds.permits_operations(operations):
                return _decision(DENIED, "USER_RESTRICTION_VIOLATION",
                                 "requested operation is restricted by the user",
                                 details={"path": path, "operations": operations})
            if self.policy.denies_path(path):
                return _decision(DENIED, "POLICY_DENIED",
                                 "requested target is denied by resolved Policy",
                                 details={"path": path})
            if self.policy.denies_operations(operations):
                return _decision(DENIED, "POLICY_DENIED",
                                 "requested operation is denied by resolved Policy",
                                 details={"path": path, "operations": operations})
            units.append({
                "groundingId": grounding_id,
                "path": path,
                "preimageDigest": preimage,
                "span": target.get("span"),
                "operations": operations,
            })
        ordered = _ordered_units(units)
        if supersedes is not None:
            previous = self.contracts.read_historical_grant(supersedes)
            if previous.get("contractType") != "SCOPE_GRANT" or previous.get("intent") != intent_reference:
                raise ScopeGrantError("INTENT_BINDING_MISMATCH")
        task_id = task_execution_id or intent["taskExecutionId"]
        payload: dict[str, Any] = {
            "schemaVersion": "2.0.0" if intent["schemaVersion"] == "2.0.0" else "1.0.0",
            "contractType": "SCOPE_GRANT",
            "workflowExecutionId": authority.workflow_execution_id,
            "taskExecutionId": task_id,
            "repositoryRevision": authority.repository_revision,
            "intent": dict(intent_reference),
            "plan": dict(plan_reference),
            "context": dict(context_reference),
            "units": ordered,
            "policyRefs": _policy_refs(self.contracts),
            "requiredApprovalIds": sorted(set(self.policy.required_approval_ids)),
            "supersedes": dict(supersedes) if supersedes is not None else None,
        }
        validate_payload(payload)
        digest = self.approval_digest_for(payload)
        required = list(payload["requiredApprovalIds"])
        if required:
            satisfied: set[str] = set()
            if self.approval_resolver is not None:
                satisfied = set(self.approval_resolver(digest, tuple(required)))
            if not set(required).issubset(satisfied):
                return _decision(
                    REVIEW, "APPROVAL_REQUIRED",
                    "the grant requires an approval bound to its exact action digest",
                    approval_digest_value=digest,
                    details={
                        "requiredApprovalIds": required,
                        "satisfiedApprovalIds": sorted(satisfied & set(required)),
                    },
                )
        artifact_id = "generatedartifact-" + content_digest(payload)[7:31]
        existing = self.contracts.store.get(artifact_id)
        if existing is not None:
            # Repeating an identical grant request (or replaying it) returns
            # the already-issued immutable publication instead of publishing
            # new metadata with a different timestamp.
            reference = artifact_reference(existing, payload)
            self.contracts.read(reference)
            published = existing
        else:
            metadata = self._metadata(payload, artifact_id)
            published = self.contracts.publish(metadata, payload)
            reference = artifact_reference(published, payload)
        return _decision(
            APPROVED, "GRANT_ISSUED",
            "immutable scope grant validated and published",
            grant=reference,
            approval_digest_value=digest,
            details={
                "artifactType": payload["contractType"],
                "units": len(payload["units"]),
                "supersedes": payload["supersedes"],
            },
        )

    def _default_unit_requests(
        self, intent: Mapping[str, Any], plan: Mapping[str, Any], context: Mapping[str, Any],
        bounds: ConstraintBounds,
    ) -> list[dict[str, Any]]:
        targets = {target["id"]: target for target in context["targets"]}
        if intent["schemaVersion"] == "1.0.0":
            read_only = set(plan.get("readOnlyTargetIds", ()))
            requested_ids = sorted({
                target_id
                for assertion in plan.get("assertions", ())
                for target_id in assertion.get("targetIds", ())
                if target_id not in read_only
            })
        else:
            # A v2 outcome plan does not enumerate edit target IDs. Only
            # grounded targets on an explicitly restricted path set may become
            # editable without an explicit controller-approved unit request;
            # every other grounded target remains read-only context.
            restricted = bounds.allowed_paths
            requested_ids = sorted(
                target_id
                for target_id, target in targets.items()
                if restricted is not None and target["path"] in restricted
            ) if restricted is not None else []
        requests = []
        for target_id in requested_ids:
            target = targets.get(target_id)
            if target is None:
                requests.append({"groundingId": target_id, "operations": []})
                continue
            if target.get("preimageDigest") is None:
                operations = ["CREATE"]
            else:
                operations = ["INSERT", "REPLACE", "DELETE"]
            requests.append({"groundingId": target_id, "operations": operations})
        return requests

    def _metadata(self, payload: Mapping[str, Any], artifact_id: str) -> dict[str, Any]:
        authority = self.contracts.authority
        timestamp = self.timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return {
            "apiVersion": "aep.dev/v1alpha1",
            "kind": "GeneratedArtifact",
            "id": artifact_id,
            "traceId": self.trace_id or "trace-scope-grant",
            "createdAt": timestamp,
            "updatedAt": timestamp,
            "taskExecutionId": payload["taskExecutionId"],
            "artifactType": payload["contractType"],
            "repositoryRevision": authority.repository_revision,
            "mediaType": "application/json",
            "provenance": {
                "actor": self.actor,
                "workflowExecutionId": authority.workflow_execution_id,
                "taskExecutionId": payload["taskExecutionId"],
                "repositoryRevision": authority.repository_revision,
                "resourceRefs": [dict(item) for item in payload["policyRefs"]],
            },
        }

    @staticmethod
    def approval_digest_for(grant: Mapping[str, Any]) -> str:
        return approval_digest(
            action="APPLY_SCOPE_GRANT",
            target={"workflowExecutionId": grant["workflowExecutionId"],
                    "units": grant["units"]},
            repository_revision=grant["repositoryRevision"],
            artifact_digests={
                "intent": grant["intent"]["contentDigest"],
                "plan": grant["plan"]["contentDigest"],
                "context": grant["context"]["contentDigest"],
                "grant": content_digest(grant),
            },
        )


def authorize_operation(
    grant: Mapping[str, Any],
    *,
    path: str,
    operation: str,
    preimage_digest: str | None = None,
    span: Mapping[str, int] | None = None,
) -> bool:
    """Authoritative Tool/edit-boundary check against one immutable grant.

    This does not verify the resulting diff; AEP-089/AEP-090 still independently
    derive changed paths/spans and prove preservation.
    """

    if grant.get("contractType") != "SCOPE_GRANT":
        return False
    if operation not in GRANT_OPERATIONS:
        return False
    for unit in grant.get("units", ()):
        if unit.get("path") != path or operation not in unit.get("operations", ()):
            continue
        if unit.get("preimageDigest") is None:
            if operation != "CREATE" or preimage_digest is not None:
                continue
        elif preimage_digest != unit["preimageDigest"]:
            # Existing-file operations require the exact observed preimage;
            # omitting it must never bypass stale-content detection.
            continue
        if operation in {"INSERT", "REPLACE", "DELETE"}:
            if span is None:
                continue
            unit_span = unit.get("span")
            if unit_span is not None and not (
                unit_span["startByte"] <= span["startByte"] <= span["endByte"] <= unit_span["endByte"]
            ):
                continue
        return True
    return False
