"""AEP-088: trusted context negotiation and immutable scope grants."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
from aep.intent_contracts import (
    AUTHORITATIVE_TYPES,
    ContractAuthority,
    IntentContractError,
    IntentContracts,
    content_digest,
)
from aep.intent_interpretation import freeze, request_sources
from aep.intent_planning import artifact_reference
from aep.scope_grants import (
    APPROVED,
    DENIED,
    INCOMPLETE,
    REVIEW,
    ContextNegotiationService,
    ScopeGrantService,
    ScopePolicy,
    authorize_operation,
    resolve_constraint_bounds,
)


ROOT = Path(__file__).parents[1]
V1_FIXTURE = ROOT / "fixtures/runtime/intent-grounded/v1/replacement-shared-outcomes.json"
V2_FIXTURE = ROOT / "fixtures/intent-interpretation/issue-and-proposal.json"
V2_RESOURCES = ROOT / "fixtures/intent-interpretation/resources.json"
REVISION = "a" * 40
WORKFLOW = "workflowexecution-aaaaaaaaaaaa"
TASK = "taskexecution-bbbbbbbbbbbb"


def _v1_setup():
    fixture = json.loads(V1_FIXTURE.read_text(encoding="utf-8"))
    data = fixture["authority"]
    issuers: dict[str, set[str]] = {}
    for entry in fixture["artifacts"]:
        if entry.get("legacy"):
            continue
        kind = entry["payload"]["contractType"]
        issuers.setdefault(kind, set()).add(entry["metadata"]["provenance"]["actor"])
    for kind in AUTHORITATIVE_TYPES:
        issuers.setdefault(kind, set()).add("scope-grant-controller")
    authority = ContractAuthority(
        **dict(data, policy_refs=tuple(data["policy_refs"]),
               supported_verifiers=frozenset(tuple(v) for v in data["supported_verifiers"])),
        issuers={kind: frozenset(actors) for kind, actors in issuers.items()},
    )
    store = InMemoryGeneratedArtifactStore()
    contracts = IntentContracts(store, authority)
    for entry in fixture["artifacts"]:
        if entry.get("legacy"):
            store.publish(entry["metadata"], entry["payload"])
        else:
            contracts.publish(entry["metadata"], entry["payload"])
    return fixture, store, contracts


def _v2_config():
    return next(
        record["spec"]["intentPlanning"]["constraints"]
        for record in json.loads(V2_RESOURCES.read_text(encoding="utf-8"))
        if record["kind"] == "Task"
    )


def _v2_metadata(payload, suffix="a"):
    return {
        "apiVersion": "aep.dev/v1alpha1", "kind": "GeneratedArtifact",
        "id": "generatedartifact-" + suffix * 24,
        "traceId": "trace-fixture", "createdAt": "2026-12-17T00:00:00Z",
        "updatedAt": "2026-12-17T00:00:00Z",
        "taskExecutionId": payload["taskExecutionId"],
        "artifactType": payload["contractType"],
        "repositoryRevision": REVISION,
        "provenance": {
            "actor": "controller",
            "workflowExecutionId": WORKFLOW,
            "taskExecutionId": payload["taskExecutionId"],
            "repositoryRevision": REVISION, "resourceRefs": [],
        },
        "mediaType": "application/json",
    }


def _v2_setup(*, constraints_change=None, targets=None, plan_change=None):
    data = json.loads(V2_FIXTURE.read_text(encoding="utf-8"))
    if constraints_change is not None:
        constraints_change(data["analysis"])
    if plan_change is not None:
        plan_change(data["plan"])
    request = request_sources(data["event"])
    intent = freeze(
        data["analysis"], request,
        workflow_id=WORKFLOW, task_id=TASK, revision=REVISION,
        event_id=data["event"]["id"], platform_constraints=_v2_config(),
    )
    policy = {"kind": "Policy", "name": "intent-safety", "version": "1.0.0"}
    authority = ContractAuthority(
        workflow_execution_id=WORKFLOW, repository_revision=REVISION,
        event_id=data["event"]["id"], request_digest=request["requestDigest"],
        issuers={
            kind: frozenset({"controller", "scope-grant-controller"})
            for kind in AUTHORITATIVE_TYPES
        },
        interpretation_constraints=_v2_config(),
        interpretation_sources=tuple(request["sources"]),
        policy_refs=(policy,),
        followup_limits=_followup_limits(),
    )
    store = InMemoryGeneratedArtifactStore()
    contracts = IntentContracts(store, authority)
    saved_intent = contracts.publish(_v2_metadata(intent, "1"), intent)
    intent_ref = artifact_reference(saved_intent, intent)
    preimage = content_digest(b"README contents\n")
    context = {
        "schemaVersion": "2.0.0", "contractType": "GROUNDED_CONTEXT",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": TASK,
        "repositoryRevision": REVISION, "intent": intent_ref,
        "snapshotDigest": content_digest({"revision": REVISION}),
        "targets": targets if targets is not None else [
            {"id": "target-readme", "path": "README.md", "unitKind": "FILE",
             "selector": None, "preimageDigest": preimage,
             "span": {"startByte": 0, "endByte": 17}, "complete": True,
             "sourceId": "repository-reader"},
            {"id": "target-dependency", "path": "src/dependency.py", "unitKind": "FILE",
             "selector": None, "preimageDigest": content_digest(b"dependency\n"),
             "span": {"startByte": 0, "endByte": 12}, "complete": True,
             "sourceId": "repository-reader"},
        ],
        "relevance": [], "omissions": [],
    }
    saved_context = contracts.publish(_v2_metadata(context, "2"), context)
    context_ref = artifact_reference(saved_context, context)
    plan = {
        "schemaVersion": "2.0.0", "contractType": "OUTCOME_PLAN",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": TASK,
        "repositoryRevision": REVISION, "intent": intent_ref,
        "context": context_ref, "proposal": data["plan"],
    }
    saved_plan = contracts.publish(_v2_metadata(plan, "3"), plan)
    plan_ref = artifact_reference(saved_plan, plan)
    return contracts, store, authority, intent_ref, plan_ref, context_ref, preimage


def test_v1_default_grant_binds_plan_context_and_authorizes_only_granted_span():
    fixture, store, contracts = _v1_setup()
    refs = fixture["references"]
    service = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z", trace_id="trace-grant"
    )

    decision = service.grant(
        intent_reference=refs["intent"], plan_reference=refs["plan"],
        context_reference=refs["context"],
    )

    assert decision["status"] == APPROVED
    grant = contracts.read(decision["grant"])
    assert grant["plan"] == refs["plan"]
    assert grant["context"] == refs["context"]
    unit = grant["units"][0]
    assert unit["path"] == "README.md"
    assert unit["operations"] == ["INSERT", "REPLACE", "DELETE"]
    assert authorize_operation(
        grant, path="README.md", operation="REPLACE",
        preimage_digest=unit["preimageDigest"],
        span={"startByte": 0, "endByte": 10},
    )
    assert not authorize_operation(
        grant, path="README.md", operation="REPLACE",
        preimage_digest=unit["preimageDigest"],
        span={"startByte": 0, "endByte": 20},
    )
    assert not authorize_operation(
        grant, path="src/other.py", operation="REPLACE",
        preimage_digest=unit["preimageDigest"],
        span={"startByte": 0, "endByte": 5},
    )
    assert not authorize_operation(
        grant, path="README.md", operation="REPLACE",
        preimage_digest="sha256:" + "0" * 64,
        span={"startByte": 0, "endByte": 5},
    )
    # Omitting the observed preimage must not bypass stale-content detection.
    assert not authorize_operation(
        grant, path="README.md", operation="REPLACE",
        preimage_digest=None,
        span={"startByte": 0, "endByte": 5},
    )
    assert not authorize_operation(
        grant, path="README.md", operation="DELETE_FILE",
        preimage_digest=None,
    )
    assert store.get(decision["grant"]["artifactId"]) is not None


def test_v1_grant_denies_user_forbidden_operation_and_policy_path():
    fixture, _, contracts = _v1_setup()
    refs = fixture["references"]
    service = ScopeGrantService(contracts, timestamp="2026-12-20T00:00:00Z")

    forbidden_op = service.grant(
        intent_reference=refs["intent"], plan_reference=refs["plan"],
        context_reference=refs["context"],
        unit_requests=[{"groundingId": "readme-body", "operations": ["REWRITE_FILE"]}],
    )
    assert forbidden_op["status"] == DENIED
    assert forbidden_op["code"] in {
        "USER_RESTRICTION_VIOLATION", "WHOLE_FILE_AUTHORITY_REQUIRED"
    }

    denied = ScopeGrantService(
        contracts, policy=ScopePolicy(forbidden_paths=frozenset({"README.md"})),
        timestamp="2026-12-20T00:00:00Z",
    ).grant(
        intent_reference=refs["intent"], plan_reference=refs["plan"],
        context_reference=refs["context"],
    )
    assert denied["status"] == DENIED and denied["code"] == "POLICY_DENIED"


def test_v2_path_constraint_narrows_grant_and_keeps_dependency_read_only():
    contracts, _, _, intent_ref, plan_ref, context_ref, preimage = _v2_setup()
    bounds = resolve_constraint_bounds(contracts.read(intent_ref))
    assert bounds.allowed_paths == frozenset({"README.md"})
    service = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z", trace_id="trace-grant"
    )

    decision = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )

    assert decision["status"] == APPROVED
    grant = contracts.read(decision["grant"])
    assert [unit["path"] for unit in grant["units"]] == ["README.md"]
    assert authorize_operation(
        grant, path="README.md", operation="INSERT",
        preimage_digest=preimage, span={"startByte": 0, "endByte": 5},
    )
    assert not authorize_operation(
        grant, path="src/dependency.py", operation="INSERT",
        preimage_digest=content_digest(b"dependency\n"),
        span={"startByte": 0, "endByte": 5},
    )
    # A dependency target was grounded as read-only context; requesting it
    # explicitly is denied by the user's path restriction.
    denied = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "target-dependency", "operations": ["INSERT"]}],
    )
    assert denied["status"] == DENIED
    assert denied["code"] == "USER_RESTRICTION_VIOLATION"


def test_v2_ambiguous_or_semantic_constraint_routes_to_review():
    def ambiguous(analysis):
        analysis["constraints"][0]["ambiguities"].append("Which README section?")

    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup(
        constraints_change=ambiguous
    )
    decision = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert decision["status"] == REVIEW
    assert decision["code"] == "AMBIGUOUS_INTENT"

    def semantic(analysis):
        analysis["constraints"][0]["kind"] = "SEMANTIC"

    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup(
        constraints_change=semantic
    )
    decision = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert decision["status"] == REVIEW
    assert "SEMANTIC_CONSTRAINT" in decision["details"]["reasons"]


def test_approval_binding_blocks_until_bound_and_is_not_reused_by_superseding_grant():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()
    approval_id = "approval-aaaaaaaaaaaa"
    seen: list[tuple[str, tuple[str, ...]]] = []

    def resolver(digest, required):
        seen.append((digest, required))
        return ()

    service = ScopeGrantService(
        contracts,
        policy=ScopePolicy(required_approval_ids=(approval_id,)),
        approval_resolver=resolver,
        timestamp="2026-12-20T00:00:00Z",
    )
    pending = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert pending["status"] == REVIEW and pending["code"] == "APPROVAL_REQUIRED"
    assert pending["approvalDigest"].startswith("sha256:")

    approved_ids: dict[str, tuple[str, ...]] = {}
    def approve(digest, required):
        approved_ids.setdefault(digest, tuple(required))
        return required

    service = ScopeGrantService(
        contracts,
        policy=ScopePolicy(required_approval_ids=(approval_id,)),
        approval_resolver=approve,
        timestamp="2026-12-20T00:00:00Z",
    )
    first = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert first["status"] == APPROVED
    first_grant = contracts.read(first["grant"])
    first_digest = first["approvalDigest"]

    # Expansion creates a new immutable grant with lineage; an approval bound to
    # the old action digest cannot satisfy the superseding grant.
    stale_only = ScopeGrantService(
        contracts,
        policy=ScopePolicy(required_approval_ids=(approval_id,)),
        approval_resolver=lambda digest, required: required if digest == first_digest else (),
        timestamp="2026-12-20T01:00:00Z",
    )
    expanded = stale_only.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "target-readme",
                        "operations": ["INSERT", "REPLACE"]}],
        supersedes=first["grant"],
    )
    assert expanded["status"] == REVIEW and expanded["code"] == "APPROVAL_REQUIRED"
    assert expanded["approvalDigest"] != first_digest

    renewed = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "target-readme",
                        "operations": ["INSERT", "REPLACE"]}],
        supersedes=first["grant"],
    )
    assert renewed["status"] == APPROVED
    superseding = contracts.read(renewed["grant"])
    assert superseding["supersedes"] == first["grant"]
    assert superseding["units"][0]["operations"] == ["INSERT", "REPLACE"]
    assert contracts.read(first["grant"]) == first_grant


def test_missing_edit_context_is_incomplete_not_guessed():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()

    missing = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "unknown-target", "operations": ["INSERT"]}],
    )
    assert missing["status"] == INCOMPLETE
    assert missing["code"] == "UNGROUNDED_TARGET"


def test_context_negotiation_materializes_read_only_context_and_preserves_omissions():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()
    calls: list[tuple[tuple[str, ...], str, str]] = []

    ids = {"README.md": "target-readme", "src/dependency.py": "target-dependency"}

    def materializer(paths, revision, snapshot):
        calls.append((tuple(paths), revision, snapshot))
        return {
            "targets": [{"id": ids[path], "path": path, "unitKind": "FILE",
                         "selector": None, "preimageDigest": content_digest(path.encode()),
                         "span": {"startByte": 0, "endByte": 1}, "complete": True,
                         "sourceId": "repository-reader"} for path in paths],
            "units": [{"targetId": ids[path], "text": "read-only source for " + path}
                      for path in paths],
            "omissions": [], "snapshotDigest": content_digest({"revision": revision}),
        }

    service = ContextNegotiationService(
        contracts, materializer=materializer, snapshot="snap-1",
    )
    proposal = _context_followup(contracts, intent_ref, ["README.md"])
    decision = service.negotiate(proposal)
    assert decision["status"] == APPROVED
    assert decision["context"]["readOnly"] is True
    assert decision["context"]["targets"][0]["path"] == "README.md"
    assert decision["context"]["units"] == [
        {"targetId": "target-readme", "text": "read-only source for README.md"}
    ]
    assert calls and calls[0][1] == REVISION and calls[0][2] == "snap-1"

    def missing_materializer(paths, revision, snapshot):
        return {"targets": [], "omissions": [{"path": "README.md", "reason": "UNRESOLVED"}],
                "snapshotDigest": content_digest({"revision": revision})}

    missing = _context_followup(contracts, intent_ref, ["README.md"], suffix="b")
    incomplete = ContextNegotiationService(
        contracts, materializer=missing_materializer, snapshot="snap-1",
    ).negotiate(missing)
    assert incomplete["status"] == INCOMPLETE
    assert incomplete["details"]["omissions"] == [{"path": "README.md", "reason": "UNRESOLVED"}]

    # "Only README.md may change" restricts edits, not read-only discovery:
    # a dependency may be materialized as read-only context when Policy allows.
    dependency = _context_followup(contracts, intent_ref, ["src/dependency.py"], suffix="c")
    read_only = service.negotiate(dependency)
    assert read_only["status"] == APPROVED
    assert read_only["context"]["readOnly"] is True
    assert read_only["context"]["targets"][0]["path"] == "src/dependency.py"


def test_context_negotiation_respects_budget_and_policy():
    contracts, _, _, intent_ref, _, _, _ = _v2_setup()
    proposal = _context_followup(contracts, intent_ref, ["README.md"])
    materialized = lambda paths, revision, snapshot: {
        "targets": [], "omissions": [], "snapshotDigest": content_digest({"r": revision}),
    }
    exhausted = ContextNegotiationService(
        contracts, materializer=materialized, budget_check=lambda kind, count: False,
        snapshot="s",
    ).negotiate(proposal)
    assert exhausted["status"] == INCOMPLETE and exhausted["code"] == "BUDGET_EXHAUSTED"

    denied = ContextNegotiationService(
        contracts, materializer=materialized,
        policy=ScopePolicy(forbidden_paths=frozenset({"README.md"})), snapshot="s",
    ).negotiate(proposal)
    assert denied["status"] == DENIED and denied["code"] == "POLICY_DENIED"


def test_agent_request_cannot_widen_grant_or_choose_unsupported_kind():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()
    proposal = _scope_followup(contracts, intent_ref, context_ref, ["target-dependency"], ["INSERT"])
    decision = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z"
    ).resolve_scope_followup(proposal, plan_reference=plan_ref)
    assert decision["status"] == DENIED
    assert decision["code"] == "USER_RESTRICTION_VIOLATION"

    # A context request cannot be used through the scope interface.
    context_request = _context_followup(contracts, intent_ref, ["README.md"])
    unsupported = ScopeGrantService(contracts).resolve_scope_followup(
        context_request, plan_reference=plan_ref
    )
    assert unsupported["status"] == DENIED
    assert unsupported["code"] == "UNSUPPORTED_REQUEST_KIND"


def _followup_limits():
    return {
        "candidate": 1, "context": 1, "scope": 1, "clarification": 1,
        "total": 4, "budgetLedgerId": "execution-budget-1",
        "configurationRefs": [{"kind": "Workflow", "name": "intent-example", "version": "1.0.0"}],
    }


def _context_followup(contracts, intent_ref, paths, *, suffix="a"):
    proposal = {
        "schemaVersion": "2.0.0", "contractType": "FOLLOWUP_PROPOSAL",
        "workflowExecutionId": contracts.authority.workflow_execution_id,
        "taskExecutionId": TASK, "repositoryRevision": REVISION,
        "intent": intent_ref, "feedback": None, "parentProposal": None,
        "attempt": 1, "limits": _followup_limits(),
        "response": {"kind": "CONTEXT", "paths": paths, "reason": "Need read-only context."},
    }
    metadata = _v2_metadata(proposal, suffix)
    saved = contracts.publish(metadata, proposal)
    return artifact_reference(saved, proposal)


def _scope_followup(contracts, intent_ref, context_ref, target_ids, operations, *, suffix="d", extra=None):
    proposal = {
        "schemaVersion": "2.0.0", "contractType": "FOLLOWUP_PROPOSAL",
        "workflowExecutionId": contracts.authority.workflow_execution_id,
        "taskExecutionId": TASK, "repositoryRevision": REVISION,
        "intent": intent_ref, "feedback": None, "parentProposal": None,
        "attempt": 1,
        "limits": _followup_limits(),
        "response": {
            "kind": "SCOPE", "targetIds": target_ids, "operations": operations,
            "reason": "Need bounded edit authority.", "context": context_ref,
        },
    }
    if extra:
        proposal.update(extra)
    metadata = _v2_metadata(proposal, suffix)
    saved = contracts.publish(metadata, proposal)
    return artifact_reference(saved, proposal)


def test_absent_file_and_section_units_enforce_operation_classes():
    targets = [{
        "id": "target-new", "path": "README.md", "unitKind": "ABSENT_FILE",
        "selector": None, "preimageDigest": None, "span": None,
        "complete": True, "sourceId": "repository-reader",
    }]
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup(targets=targets)
    service = ScopeGrantService(contracts, timestamp="2026-12-20T00:00:00Z")

    created = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert created["status"] == APPROVED
    grant = contracts.read(created["grant"])
    assert grant["units"][0]["operations"] == ["CREATE"]
    assert authorize_operation(grant, path="README.md", operation="CREATE")
    assert not authorize_operation(grant, path="README.md", operation="REPLACE",
                                  preimage_digest=None, span={"startByte": 0, "endByte": 1})

    invalid = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "target-new", "operations": ["CREATE", "REPLACE"]}],
    )
    assert invalid["status"] == DENIED
    assert invalid["code"] == "INVALID_ABSENCE_BINDING"


def test_ambiguous_selector_and_mixed_snapshots_are_rejected():
    contracts, _, _, intent_ref, _, _, _ = _v2_setup()
    proposal = _context_followup(contracts, intent_ref, ["README.md"])

    ambiguous_materializer = lambda paths, revision, snapshot: {
        "targets": [], "omissions": [{"path": "README.md", "reason": "AMBIGUOUS"}],
        "snapshotDigest": content_digest({"revision": revision}),
    }
    decision = ContextNegotiationService(
        contracts, materializer=ambiguous_materializer, snapshot="s",
    ).negotiate(proposal)
    assert decision["status"] == REVIEW
    assert decision["code"] == "AMBIGUOUS_CONTEXT"

    mixed_targets = [
        {"id": "target-one", "path": "README.md", "unitKind": "FILE",
         "selector": None, "preimageDigest": content_digest(b"one"),
         "span": {"startByte": 0, "endByte": 1}, "complete": True,
         "sourceId": "repository-reader"},
        {"id": "target-two", "path": "README.md", "unitKind": "FILE",
         "selector": None, "preimageDigest": content_digest(b"two"),
         "span": {"startByte": 0, "endByte": 1}, "complete": True,
         "sourceId": "repository-reader"},
    ]
    mixed_contracts, mixed_store, authority, mixed_intent, _, _, _ = _v2_setup()
    with pytest.raises(IntentContractError, match="MIXED_PREIMAGES"):
        # Publishing the mixed-preimage context under a fresh id is rejected by
        # the trusted contract boundary before any grant can bind it.
        payload = {
            "schemaVersion": "2.0.0", "contractType": "GROUNDED_CONTEXT",
            "workflowExecutionId": WORKFLOW, "taskExecutionId": "taskexecution-cccccccccccc",
            "repositoryRevision": REVISION, "intent": mixed_intent,
            "snapshotDigest": content_digest({"revision": REVISION}),
            "targets": mixed_targets, "relevance": [], "omissions": [],
        }
        metadata = _v2_metadata(payload, "9")
        mixed_contracts.publish(metadata, payload)


def test_agent_cannot_self_approve_or_supply_grant_approval_ids():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()
    approval_id = "approval-aaaaaaaaaaaa"
    # An Agent payload cannot carry approval fields (closed schema).
    with pytest.raises(IntentContractError, match="SCHEMA_INVALID"):
        _scope_followup(
            contracts, intent_ref, context_ref, ["target-readme"], ["INSERT"],
            extra={"requiredApprovalIds": [approval_id]}, suffix="e",
        )
    # Required approvals come only from the controller-owned Policy. Without a
    # bound approval the grant is REVIEW, never APPROVED.
    service = ScopeGrantService(
        contracts, policy=ScopePolicy(required_approval_ids=(approval_id,)),
        timestamp="2026-12-20T00:00:00Z",
    )
    decision = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert decision["status"] == REVIEW
    assert decision["code"] == "APPROVAL_REQUIRED"
    assert decision["grant"] is None


def test_context_negotiation_rejects_materialized_paths_outside_the_request():
    contracts, _, _, intent_ref, _, _, _ = _v2_setup()
    proposal = _context_followup(contracts, intent_ref, ["README.md"])

    def extra(paths, revision, snapshot):
        return {
            "targets": [{"id": "target-extra", "path": "src/dependency.py",
                         "unitKind": "FILE", "selector": None,
                         "preimageDigest": content_digest(b"dependency\n"),
                         "span": {"startByte": 0, "endByte": 1}, "complete": True,
                         "sourceId": "repository-reader"}],
            "omissions": [], "snapshotDigest": content_digest({"revision": revision}),
        }

    decision = ContextNegotiationService(
        contracts, materializer=extra, snapshot="s",
    ).negotiate(proposal)
    assert decision["status"] == INCOMPLETE
    assert decision["code"] == "UNREQUESTED_CONTEXT"


def test_explicit_scope_request_cannot_grant_v1_read_only_target():
    fixture, _, contracts = _v1_setup()
    refs = fixture["references"]
    plan = deepcopy(contracts.read(refs["plan"]))
    plan["readOnlyTargetIds"] = ["readme-body"]
    metadata = {
        "apiVersion": "aep.dev/v1alpha1", "kind": "GeneratedArtifact",
        "id": "generatedartifact-" + "f" * 24,
        "traceId": plan["traceId"] if "traceId" in plan else "trace-fixture",
        "createdAt": "2026-12-20T00:00:00Z", "updatedAt": "2026-12-20T00:00:00Z",
        "taskExecutionId": plan["taskExecutionId"],
        "artifactType": "OUTCOME_PLAN",
        "repositoryRevision": contracts.authority.repository_revision,
        "provenance": {
            "actor": "controller",
            "workflowExecutionId": contracts.authority.workflow_execution_id,
            "taskExecutionId": plan["taskExecutionId"],
            "repositoryRevision": contracts.authority.repository_revision,
            "resourceRefs": [],
        },
        "mediaType": "application/json",
    }
    saved = contracts.publish(metadata, plan)
    read_only_plan = artifact_reference(saved, plan)

    decision = ScopeGrantService(contracts, timestamp="2026-12-20T00:00:00Z").grant(
        intent_reference=refs["intent"], plan_reference=read_only_plan,
        context_reference=refs["context"],
        unit_requests=[{"groundingId": "readme-body", "operations": ["REPLACE"]}],
    )
    assert decision["status"] == DENIED
    assert decision["code"] == "READ_ONLY_TARGET"


def test_repeated_identical_grant_reuses_immutable_publication():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()
    service = ScopeGrantService(contracts, timestamp="2026-12-20T00:00:00Z")
    first = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    second = service.grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert first["status"] == second["status"] == APPROVED
    assert first["grant"] == second["grant"]
    # Even without an explicit timestamp a retry returns the same publication.
    repeat = ScopeGrantService(contracts).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert repeat["status"] == APPROVED
    assert repeat["grant"] == first["grant"]


def test_v2_followup_rejects_unsupported_or_unverifiable_feedback_reference():
    contracts, _, _, intent_ref, _, _, _ = _v2_setup()
    proposal = {
        "schemaVersion": "2.0.0", "contractType": "FOLLOWUP_PROPOSAL",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": TASK,
        "repositoryRevision": REVISION, "intent": intent_ref,
        "feedback": {
            "artifactId": "generatedartifact-" + "e" * 24,
            "contentDigest": content_digest({"feedback": "missing"}),
            "contractType": "EXECUTION_FEEDBACK", "schemaVersion": "2.0.0",
        },
        "parentProposal": None, "attempt": 1, "limits": _followup_limits(),
        "response": {"kind": "CONTEXT", "paths": ["README.md"], "reason": "Need context."},
    }
    with pytest.raises(IntentContractError, match="UNSUPPORTED_FEEDBACK"):
        contracts.publish(_v2_metadata(proposal, "8"), proposal)


def test_v2_followup_parent_must_be_same_intent_followup_proposal():
    contracts, _, _, intent_ref, _, context_ref, _ = _v2_setup()
    # A non-followup artifact (the grounded context) is rejected before
    # accessing attempt fields.
    wrong_type = {
        "schemaVersion": "2.0.0", "contractType": "FOLLOWUP_PROPOSAL",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": TASK,
        "repositoryRevision": REVISION, "intent": intent_ref,
        "feedback": None, "parentProposal": context_ref, "attempt": 2,
        "limits": _followup_limits(),
        "response": {"kind": "CONTEXT", "paths": ["README.md"], "reason": "More context."},
    }
    with pytest.raises(IntentContractError, match="REFERENCE_TYPE_MISMATCH"):
        contracts.publish(_v2_metadata(wrong_type, "6"), wrong_type)

    # A genuine follow-up proposal for a different intent cannot be a parent.
    original_intent = contracts.read(intent_ref)
    other_intent = deepcopy(original_intent)
    other_intent["taskExecutionId"] = "taskexecution-cccccccccccc"
    other_saved = contracts.publish(_v2_metadata(other_intent, "7"), other_intent)
    other_ref = artifact_reference(other_saved, other_intent)
    other_parent = {
        "schemaVersion": "2.0.0", "contractType": "FOLLOWUP_PROPOSAL",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": "taskexecution-cccccccccccc",
        "repositoryRevision": REVISION, "intent": other_ref,
        "feedback": None, "parentProposal": None, "attempt": 1,
        "limits": _followup_limits(),
        "response": {"kind": "CONTEXT", "paths": ["README.md"], "reason": "Need context."},
    }
    parent_saved = contracts.publish(_v2_metadata(other_parent, "8"), other_parent)
    child = {
        "schemaVersion": "2.0.0", "contractType": "FOLLOWUP_PROPOSAL",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": TASK,
        "repositoryRevision": REVISION, "intent": intent_ref,
        "feedback": None, "parentProposal": artifact_reference(parent_saved, other_parent),
        "attempt": 2, "limits": _followup_limits(),
        "response": {"kind": "CONTEXT", "paths": ["README.md"], "reason": "More context."},
    }
    with pytest.raises(IntentContractError, match="INTENT_BINDING_MISMATCH"):
        contracts.publish(_v2_metadata(child, "9"), child)


def test_plan_review_routing_prevents_grant_issuance_and_publication():
    def needs_review(plan):
        plan["ambiguities"] = ["Choose a strategy before editing."]

    contracts, _, _, intent_ref, plan_ref, context_ref, preimage = _v2_setup(
        plan_change=needs_review
    )
    decision = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert decision["status"] == REVIEW
    assert decision["code"] == "PLAN_REVIEW_REQUIRED"
    assert decision["grant"] is None

    forged = {
        "schemaVersion": "2.0.0", "contractType": "SCOPE_GRANT",
        "workflowExecutionId": WORKFLOW, "taskExecutionId": TASK,
        "repositoryRevision": REVISION, "intent": intent_ref,
        "plan": plan_ref, "context": context_ref,
        "units": [{"groundingId": "target-readme", "path": "README.md",
                   "preimageDigest": preimage,
                   "span": {"startByte": 0, "endByte": 17},
                   "operations": ["INSERT"]}],
        "policyRefs": [{"kind": "Policy", "name": "intent-safety", "version": "1.0.0"}],
        "requiredApprovalIds": [], "supersedes": None,
    }
    with pytest.raises(IntentContractError, match="PLAN_REVIEW_REQUIRED"):
        contracts.publish(_v2_metadata(forged, "5"), forged)


def test_superseding_grant_validates_historical_policy_authority_and_chain():
    contracts, _, _, intent_ref, plan_ref, context_ref, _ = _v2_setup()
    first = ScopeGrantService(
        contracts, timestamp="2026-12-20T00:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref
    )
    assert first["status"] == APPROVED

    policy_v2 = ({"kind": "Policy", "name": "intent-safety", "version": "2.0.0"},)
    second_contracts = IntentContracts(
        contracts.store, replace(contracts.authority, policy_refs=policy_v2)
    )
    second = ScopeGrantService(
        second_contracts, timestamp="2026-12-20T01:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "target-readme", "operations": ["INSERT", "REPLACE"]}],
        supersedes=first["grant"],
    )
    assert second["status"] == APPROVED
    payload = second_contracts.read(second["grant"])
    assert payload["policyRefs"] == [{"kind": "Policy", "name": "intent-safety", "version": "2.0.0"}]
    assert payload["supersedes"] == first["grant"]
    # Historical grant remains readable under its recorded Policy authority.
    assert contracts.read_historical_grant(first["grant"])["policyRefs"] == [
        {"kind": "Policy", "name": "intent-safety", "version": "1.0.0"}
    ]

    policy_v3 = ({"kind": "Policy", "name": "intent-safety", "version": "3.0.0"},)
    third_contracts = IntentContracts(
        contracts.store, replace(contracts.authority, policy_refs=policy_v3)
    )
    third = ScopeGrantService(
        third_contracts, timestamp="2026-12-20T02:00:00Z"
    ).grant(
        intent_reference=intent_ref, plan_reference=plan_ref, context_reference=context_ref,
        unit_requests=[{"groundingId": "target-readme", "operations": ["INSERT"]}],
        supersedes=second["grant"],
    )
    assert third["status"] == APPROVED
    chain = third_contracts.read(third["grant"])
    assert chain["supersedes"] == second["grant"]
    assert chain["policyRefs"] == [{"kind": "Policy", "name": "intent-safety", "version": "3.0.0"}]
