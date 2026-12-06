"""Contract/identity tests only: fixtures do not execute an outcome verifier."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from aep.generated_artifact_store import (
    ImmutableGeneratedArtifactError,
    InMemoryGeneratedArtifactStore,
)
from aep.intent_contracts import (
    AUTHORITATIVE_TYPES,
    ContractAuthority,
    IntentContractError,
    IntentContracts,
    canonical_bytes,
    content_digest,
    validate_payload,
)


ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "fixtures/runtime/intent-grounded/v1"
SCHEMAS = ROOT / "schemas/runtime/intent-grounded/v1"
SCENARIOS = ["replacement-shared-outcomes", "absence-no-insertion",
             "unsupported-verification", "ambiguous-interpretation"]


def load(name):
    return json.loads((FIXTURES / (name + ".json")).read_text(encoding="utf-8"))


def setup(name="replacement-shared-outcomes"):
    fixture = load(name)
    data = fixture["authority"]
    authority = ContractAuthority(
        **dict(data, policy_refs=tuple(data["policy_refs"]),
               supported_verifiers=frozenset(tuple(v) for v in data["supported_verifiers"])),
        issuers={kind: frozenset({"verifier" if kind == "VERIFICATION_EVIDENCE" else "controller"})
                 for kind in AUTHORITATIVE_TYPES},
    )
    store = InMemoryGeneratedArtifactStore()
    contracts = IntentContracts(store, authority)
    for entry in fixture["artifacts"]:
        if entry.get("legacy"):
            store.publish(entry["metadata"], entry["payload"])
        else:
            contracts.publish(entry["metadata"], entry["payload"])
    return fixture, store, contracts


def entry(fixture, name):
    return deepcopy(next(e for e in fixture["artifacts"] if e["name"] == name))


def reference(metadata, payload):
    return {"artifactId": metadata["id"], "contentDigest": content_digest(payload),
            "contractType": payload["contractType"], "schemaVersion": payload["schemaVersion"]}


@pytest.mark.parametrize("name", SCENARIOS)
def test_linked_positive_fixtures_publish_and_read_exact_versions(name):
    fixture, store, contracts = setup(name)
    assert content_digest(fixture["request"].encode("utf-8")) == contracts.authority.request_digest
    for criterion in entry(fixture, "intent")["payload"]["criteria"]:
        assert criterion["source"]["quote"] in fixture["request"]
    for item in fixture["artifacts"]:
        metadata = store.get(item["metadata"]["id"])
        assert metadata["contentAddress"] == content_digest(item["payload"])
        if not item.get("legacy"):
            assert contracts.read(fixture["references"][item["name"]]) == item["payload"]
            assert contracts.publish(item["metadata"], item["payload"]) == metadata


def test_public_schema_wrappers_resolve_and_validate_all_positive_payloads():
    registry = Registry()
    for path in SCHEMAS.glob("*.json"):
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
    for name in SCENARIOS:
        for item in load(name)["artifacts"]:
            if item.get("legacy"):
                continue
            filename = item["payload"]["contractType"].lower().replace("_", "-") + ".schema.json"
            schema = json.loads((SCHEMAS / filename).read_text())
            Draft202012Validator(schema, registry=registry).validate(item["payload"])


@pytest.mark.parametrize("path", sorted((FIXTURES / "invalid").glob("*.json")), ids=lambda p: p.stem)
def test_negative_schema_fixtures(path):
    with pytest.raises(IntentContractError):
        validate_payload(json.loads(path.read_text()))


@pytest.mark.parametrize("case", load("rejected-bindings"), ids=lambda c: c["name"])
def test_negative_semantic_fixtures_are_schema_valid_and_rejected(case):
    _, _, contracts = setup()
    validate_payload(case["payload"])
    with pytest.raises(IntentContractError, match=case["expectedCode"]):
        contracts.publish(case["metadata"], case["payload"])
    assert contracts.store.get(case["metadata"]["id"]) is None


def test_exact_byte_identity_matches_store_and_known_sha256():
    assert canonical_bytes({"b": 2, "a": 1}) == b'{"a":1,"b":2}'
    assert content_digest({"b": 2, "a": 1}) == (
        "sha256:43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777"
    )
    assert content_digest({"a": 1, "b": 2}) == content_digest({"b": 2, "a": 1})
    assert content_digest({"a": [1, 2]}) != content_digest({"a": [2, 1]})
    assert content_digest(b"text\r\n") != content_digest(b"text\n")
    assert content_digest({"quote": "> example"}) != content_digest({"quote": "example"})
    assert content_digest({"s": "\u00e9"}) != content_digest({"s": "e\u0301"})
    with pytest.raises(ValueError):
        canonical_bytes({"bad": float("nan")})


def test_absence_has_no_insertion_binding_and_one_operation_can_cover_many_criteria():
    absent = load("absence-no-insertion")
    assert entry(absent, "candidate")["payload"]["changes"][0]["operation"] == "DELETE"
    assert entry(absent, "plan")["payload"]["assertions"][0]["kind"] == "ABSENCE"
    shared = load("replacement-shared-outcomes")
    assert len(entry(shared, "candidate")["payload"]["changes"]) == 1
    assert len(entry(shared, "plan")["payload"]["assertions"][1]["criterionIds"]) == 2
    assert "insertions" not in canonical_bytes(entry(shared, "plan")["payload"]).decode()


def test_unknown_and_review_routing_do_not_change_runtime_statuses():
    fixture, _, contracts = setup("unsupported-verification")
    result = entry(fixture, "results")
    result["payload"]["routing"] = "CONTINUE"
    with pytest.raises(IntentContractError, match="INVALID_ACCEPTANCE_ROUTING"):
        contracts.validate(result["metadata"], result["payload"])
    definitions = json.loads((ROOT / "schemas/runtime/v1/runtime-definitions.schema.json").read_text())
    assert "UNKNOWN" not in definitions["$defs"]["status"]["enum"]
    assert "REVIEW_REQUIRED" not in definitions["$defs"]["status"]["enum"]


def test_ambiguity_cannot_be_pass_even_with_passing_verifier_evidence():
    fixture, _, contracts = setup("ambiguous-interpretation")
    result = entry(fixture, "results")
    result["payload"]["results"][1]["status"] = "PASS"
    result["payload"]["results"][1]["evidence"] = [fixture["references"]["verification"]]
    with pytest.raises(IntentContractError, match="AMBIGUOUS_REQUIREMENT"):
        contracts.validate(result["metadata"], result["payload"])


def test_no_verifier_capabilities_enabled_by_default():
    fixture, store, contracts = setup()
    restricted = IntentContracts(store, replace(contracts.authority, supported_verifiers=frozenset()))
    with pytest.raises(IntentContractError, match="UNSUPPORTED_VERIFIER"):
        restricted.read(fixture["references"]["verification"])


def test_plan_proposal_cannot_be_used_as_scope_authority():
    fixture, _, contracts = setup()
    candidate = entry(fixture, "candidate")
    candidate["payload"]["grant"] = fixture["references"]["plan"]
    with pytest.raises(IntentContractError, match="REFERENCE_TYPE_MISMATCH"):
        contracts.validate(candidate["metadata"], candidate["payload"])


def test_immutable_amendments_keep_original_version_readable():
    fixture, store, contracts = setup()
    original = entry(fixture, "intent")
    amended = deepcopy(original)
    amended["metadata"]["id"] = "generatedartifact-abcdef123456"
    amended["payload"]["parentIntent"] = fixture["references"]["intent"]
    amended["payload"]["amendmentReason"] = "Clarify the interpretation."
    amended["payload"]["criteria"][0]["interpretation"] = "Remove the obsolete wording while preserving the section."
    metadata = contracts.publish(amended["metadata"], amended["payload"])
    assert contracts.read(fixture["references"]["intent"]) == original["payload"]
    assert contracts.read(reference(metadata, amended["payload"])) == amended["payload"]
    assert store.get_content(original["metadata"]["id"]) == canonical_bytes(original["payload"])
    with pytest.raises(ImmutableGeneratedArtifactError):
        contracts.publish(original["metadata"], amended["payload"])
    amended["payload"]["criteria"][0]["source"]["quote"] = "Rewritten original request."
    with pytest.raises(IntentContractError, match="IMMUTABLE_SOURCE_VIOLATION"):
        contracts.validate(amended["metadata"], amended["payload"])


@pytest.mark.parametrize("path", ["../secret", "/tmp/x", "C:/secret", "a\\b", "a/../b", "a//b", "a/", "a\x00b"])
def test_paths_are_portable_repository_relative_identifiers(path):
    fixture = load("replacement-shared-outcomes")
    payload = entry(fixture, "context")["payload"]
    payload["targets"][0]["path"] = path
    with pytest.raises(IntentContractError, match="SCHEMA_INVALID"):
        validate_payload(payload)


def test_reference_ownership_is_checked_from_persisted_metadata():
    fixture, store, contracts = setup()
    other = IntentContracts(store, replace(contracts.authority, workflow_execution_id="workflowexecution-abcdef123456"))
    with pytest.raises(IntentContractError, match="CROSS_EXECUTION_EVIDENCE"):
        other.read(fixture["references"]["plan"])


def test_followup_attempts_share_limits_and_cannot_reset_lineage():
    fixture, _, contracts = setup()
    proposal = entry(fixture, "followup")
    proposal["payload"]["limits"]["context"] += 1
    with pytest.raises(IntentContractError, match="ATTEMPT_LIMIT_BINDING_MISMATCH"):
        contracts.validate(proposal["metadata"], proposal["payload"])
    proposal = entry(fixture, "followup")
    proposal["metadata"]["id"] = "generatedartifact-abcdef123456"
    proposal["payload"]["parentProposal"] = fixture["references"]["followup"]
    proposal["payload"]["attempt"] = 2
    second = contracts.publish(proposal["metadata"], proposal["payload"])
    second_ref = reference(second, proposal["payload"])
    proposal["metadata"]["id"] = "generatedartifact-abcdef123457"
    proposal["payload"]["parentProposal"] = second_ref
    proposal["payload"]["attempt"] = 3
    with pytest.raises(IntentContractError, match="ATTEMPTS_EXHAUSTED"):
        contracts.validate(proposal["metadata"], proposal["payload"])


@pytest.mark.parametrize("reason", ["POLICY_DENIED", "INVALID_CONFIGURATION", "ATTEMPTS_EXHAUSTED"])
def test_noncorrectable_feedback_cannot_be_automatically_retried(reason):
    fixture, _, contracts = setup()
    feedback = entry(fixture, "feedback")
    feedback["payload"].update(reason=reason, routing="CORRECT")
    with pytest.raises(IntentContractError, match="INVALID_FEEDBACK_ROUTING"):
        contracts.validate(feedback["metadata"], feedback["payload"])


def test_legacy_artifact_content_remains_uninterpreted():
    fixture, store, _ = setup()
    item = entry(fixture, "raw-report")
    assert json.loads(store.get_content(item["metadata"]["id"])) == item["payload"]


def test_unknown_fields_rejected_in_nested_objects():
    payload = entry(load("replacement-shared-outcomes"), "intent")["payload"]
    payload["criteria"][0]["source"]["selfApproved"] = True
    with pytest.raises(IntentContractError, match="SCHEMA_INVALID"):
        validate_payload(payload)


@pytest.mark.parametrize("mutation,code", [
    (lambda p: p["changes"][0].update(preimageDigest="sha256:" + "0" * 64), "CANDIDATE_SCOPE_MISMATCH"),
    (lambda p: p["changes"][0].update(path="secrets.txt"), "CANDIDATE_SCOPE_MISMATCH"),
    (lambda p: p["changes"][0]["spans"][0].update(endByte=100), "CANDIDATE_SCOPE_MISMATCH"),
    (lambda p: p["changes"][0].update(operation="REWRITE_FILE"), "CANDIDATE_SCOPE_MISMATCH"),
    (lambda p: p["changes"][0].update(postimageDigest=None), "INVALID_POSTIMAGE_BINDING"),
])
def test_candidate_declarations_must_bind_exact_granted_units(mutation, code):
    fixture, _, contracts = setup()
    candidate = entry(fixture, "candidate")
    mutation(candidate["payload"])
    with pytest.raises(IntentContractError, match=code):
        contracts.validate(candidate["metadata"], candidate["payload"])


def test_changed_candidate_invalidates_otherwise_valid_verification():
    fixture, _, contracts = setup()
    candidate = entry(fixture, "candidate")
    candidate["metadata"]["id"] = "generatedartifact-abcdef123456"
    candidate["payload"]["treeDigest"] = content_digest(b"changed candidate tree")
    metadata = contracts.publish(candidate["metadata"], candidate["payload"])
    result = entry(fixture, "results")
    result["payload"]["candidate"] = reference(metadata, candidate["payload"])
    with pytest.raises(IntentContractError, match="CANDIDATE_BINDING_MISMATCH"):
        contracts.validate(result["metadata"], result["payload"])


def test_multiple_scopes_in_one_file_cannot_claim_different_preimages():
    fixture, _, contracts = setup()
    context = entry(fixture, "context")
    target = deepcopy(context["payload"]["targets"][0])
    target.update(id="another-section", preimageDigest="sha256:" + "0" * 64)
    context["payload"]["targets"].append(target)
    with pytest.raises(IntentContractError, match="MIXED_PREIMAGES"):
        contracts.validate(context["metadata"], context["payload"])


def test_explicit_absent_file_grounding_and_create_grant():
    fixture, _, contracts = setup()
    context = entry(fixture, "context")
    context["metadata"]["id"] = "generatedartifact-abcdef123450"
    target = context["payload"]["targets"][0]
    target.update(unitKind="ABSENT_FILE", selector=None, preimageDigest=None, span=None)
    context_ref = reference(contracts.publish(context["metadata"], context["payload"]), context["payload"])
    plan = entry(fixture, "plan")
    plan["metadata"]["id"] = "generatedartifact-abcdef123451"
    plan["payload"]["context"] = context_ref
    plan_ref = reference(contracts.publish(plan["metadata"], plan["payload"]), plan["payload"])
    grant = entry(fixture, "grant")
    grant["metadata"]["id"] = "generatedartifact-abcdef123452"
    grant["payload"].update(context=context_ref, plan=plan_ref)
    grant["payload"]["units"][0].update(preimageDigest=None, span=None, operations=["CREATE"])
    contracts.publish(grant["metadata"], grant["payload"])
    grant["payload"]["units"][0]["operations"] = ["REPLACE"]
    with pytest.raises(IntentContractError, match="INVALID_ABSENCE_BINDING"):
        contracts.validate(grant["metadata"], grant["payload"])


@pytest.mark.parametrize("kind,response", [
    ("CANDIDATE", lambda f: {"kind": "CANDIDATE", "candidate": f["references"]["candidate"]}),
    ("SCOPE", lambda f: {"kind": "SCOPE", "context": f["references"]["context"], "targetIds": ["readme-body"], "operations": ["REPLACE"], "reason": "Request authorization."}),
    ("CLARIFICATION", lambda f: {"kind": "CLARIFICATION", "criterionIds": ["AC-PRESENT"], "questions": ["Which wording is required?"]}),
])
def test_typed_followup_variants_are_proposals(kind, response):
    fixture, _, contracts = setup()
    proposal = entry(fixture, "followup")
    proposal["payload"].update(response=response(fixture), feedback=None)
    contracts.validate(proposal["metadata"], proposal["payload"])
    assert proposal["payload"]["limits"][kind.lower()] > 0


def test_duplicate_criterion_id_with_different_prose_is_rejected():
    fixture, _, contracts = setup()
    intent = entry(fixture, "intent")
    intent["payload"]["criteria"][1]["id"] = intent["payload"]["criteria"][0]["id"]
    with pytest.raises(IntentContractError, match="DUPLICATE_IDENTITY"):
        contracts.validate(intent["metadata"], intent["payload"])


def test_unknown_verifier_cannot_masquerade_as_supported_evidence():
    fixture, _, contracts = setup()
    evidence = entry(fixture, "verification")
    evidence["payload"]["verifier"]["name"] = "model-says-pass"
    with pytest.raises(IntentContractError, match="UNSUPPORTED_VERIFIER"):
        contracts.validate(evidence["metadata"], evidence["payload"])


def test_fail_requires_real_contradicting_evidence():
    fixture, _, contracts = setup()
    result = entry(fixture, "results")
    result["payload"]["results"][0]["status"] = "FAIL"
    result["payload"]["routing"] = "BLOCKED"
    with pytest.raises(IntentContractError, match="UNPROVEN_FAIL"):
        contracts.validate(result["metadata"], result["payload"])
    evidence = entry(fixture, "verification")
    evidence["metadata"]["id"] = "generatedartifact-abcdef123456"
    evidence["payload"]["outcome"] = "FAIL"
    evidence["payload"]["assertionIds"] = ["A-ABSENT"]
    metadata = contracts.publish(evidence["metadata"], evidence["payload"])
    result["payload"]["results"][0]["evidence"] = [reference(metadata, evidence["payload"])]
    contracts.validate(result["metadata"], result["payload"])


def test_existing_file_cannot_receive_creation_authority():
    fixture, _, contracts = setup()
    grant = entry(fixture, "grant")
    grant["payload"]["units"][0]["operations"] = ["CREATE"]
    with pytest.raises(IntentContractError, match="INVALID_ABSENCE_BINDING"):
        contracts.validate(grant["metadata"], grant["payload"])


def test_policy_bindings_must_match_resolved_controller_policy():
    fixture, _, contracts = setup()
    grant = entry(fixture, "grant")
    grant["payload"]["policyRefs"][0]["version"] = "2.0.0"
    with pytest.raises(IntentContractError, match="POLICY_BINDING_MISMATCH"):
        contracts.validate(grant["metadata"], grant["payload"])


def test_stale_approval_binding_is_rejected():
    fixture, _, contracts = setup()
    decision = entry(fixture, "decision")
    decision["payload"]["approvals"] = [{"approvalId": "approval-abcdef123456", "artifactRequestDigest": "sha256:" + "0" * 64}]
    with pytest.raises(IntentContractError, match="ACTION_BINDING_MISMATCH"):
        contracts.validate(decision["metadata"], decision["payload"])


@pytest.mark.parametrize("raw,code", [
    (b'{"schemaVersion":"1.0.0","schemaVersion":"2.0.0"}', "INVALID_ARTIFACT_JSON"),
    (b'{ "schemaVersion": "1.0.0" }', "NONCANONICAL_ARTIFACT"),
])
def test_historical_new_mode_reads_reject_ambiguous_json(raw, code):
    fixture, store, contracts = setup()
    original = entry(fixture, "intent")
    original["metadata"]["id"] = "generatedartifact-abcdef123456"
    metadata = store.publish(original["metadata"], raw)
    ref = dict(fixture["references"]["intent"], artifactId=metadata["id"], contentDigest=metadata["contentAddress"])
    with pytest.raises(IntentContractError, match=code):
        contracts.read(ref)


def test_aggregate_followup_ceiling_is_independent_of_per_kind_ceiling():
    fixture, _, contracts = setup()
    proposal = entry(fixture, "followup")
    proposal["payload"]["attempt"] = proposal["payload"]["limits"]["total"] + 1
    with pytest.raises(IntentContractError, match="ATTEMPTS_EXHAUSTED"):
        contracts.validate(proposal["metadata"], proposal["payload"])


@pytest.mark.parametrize("decision", ["DENY", "REQUIRE_APPROVAL"])
def test_denied_or_pending_decisions_cannot_route_to_continue(decision):
    fixture, _, contracts = setup()
    item = entry(fixture, "decision")
    item["payload"]["decision"] = decision
    with pytest.raises(IntentContractError, match="INVALID_DECISION_ROUTING"):
        contracts.validate(item["metadata"], item["payload"])


def publish_variant(contracts, item, number):
    item["metadata"]["id"] = f"generatedartifact-{number:012x}"
    return reference(contracts.publish(item["metadata"], item["payload"]), item["payload"])


def candidate_with_two_scopes():
    fixture, _, contracts = setup()
    context = entry(fixture, "context")
    first = context["payload"]["targets"][0]
    first["span"]["endByte"] = 8
    second = deepcopy(first)
    second.update(id="readme-second", selector="Second section", span={"startByte": 8, "endByte": 19})
    context["payload"]["targets"].append(second)
    context_ref = publish_variant(contracts, context, 200)
    plan = entry(fixture, "plan")
    plan["payload"]["context"] = context_ref
    plan_ref = publish_variant(contracts, plan, 201)
    grant = entry(fixture, "grant")
    grant["payload"].update(context=context_ref, plan=plan_ref)
    grant["payload"]["units"] = [
        {"groundingId": target["id"], "path": target["path"], "preimageDigest": target["preimageDigest"],
         "span": target["span"], "operations": [operation]}
        for target, operation in zip(context["payload"]["targets"], ["REPLACE", "DELETE"])
    ]
    grant_ref = publish_variant(contracts, grant, 202)
    candidate = entry(fixture, "candidate")
    candidate["payload"].update(plan=plan_ref, grant=grant_ref)
    first_change = candidate["payload"]["changes"][0]
    first_change["spans"] = [{"startByte": 0, "endByte": 8}]
    second_change = deepcopy(first_change)
    second_change.update(operation="DELETE", spans=[{"startByte": 8, "endByte": 19}])
    candidate["payload"]["changes"].append(second_change)
    return contracts, candidate


def test_same_file_can_have_different_operations_in_distinct_granted_regions():
    contracts, candidate = candidate_with_two_scopes()
    ref = publish_variant(contracts, candidate, 203)
    assert contracts.read(ref)["changes"] == candidate["payload"]["changes"]


@pytest.mark.parametrize("field", ["preimageDigest", "postimageDigest"])
def test_same_file_operations_require_consistent_file_identities(field):
    contracts, candidate = candidate_with_two_scopes()
    candidate["payload"]["changes"][1][field] = content_digest(b"inconsistent file")
    with pytest.raises(IntentContractError, match="CANDIDATE_FILE_IDENTITY_MISMATCH"):
        contracts.validate(candidate["metadata"], candidate["payload"])


@pytest.mark.parametrize("mutation", [
    lambda change: change.update(operation="REPLACE"),
    lambda change: change.update(spans=[{"startByte": 7, "endByte": 19}]),
])
def test_each_same_file_operation_still_requires_its_own_granted_scope(mutation):
    contracts, candidate = candidate_with_two_scopes()
    mutation(candidate["payload"]["changes"][1])
    with pytest.raises(IntentContractError, match="CANDIDATE_SCOPE_MISMATCH"):
        contracts.validate(candidate["metadata"], candidate["payload"])


@pytest.mark.parametrize("extra_outcome", ["PASS", "UNKNOWN"])
@pytest.mark.parametrize("failure_applies", [True, False])
def test_fail_aggregates_applicable_contradictions_without_discarding_mixed_evidence(extra_outcome, failure_applies):
    fixture, _, contracts = setup()
    plan = entry(fixture, "plan")
    extra_assertion = deepcopy(plan["payload"]["assertions"][1])
    extra_assertion.update(id="A-SAFE", criterionIds=["AC-ABSENT"], expected="Unrelated content preserved.")
    plan["payload"]["assertions"].append(extra_assertion)
    plan_ref = publish_variant(contracts, plan, 200)
    grant = entry(fixture, "grant")
    grant["payload"]["plan"] = plan_ref
    grant_ref = publish_variant(contracts, grant, 201)
    candidate = entry(fixture, "candidate")
    candidate["payload"].update(plan=plan_ref, grant=grant_ref)
    candidate_ref = publish_variant(contracts, candidate, 202)
    evidence_refs = []
    for number, (ids, outcome) in enumerate([
        (["A-SAFE"], extra_outcome),
        (["A-ABSENT"] if failure_applies else ["A-PRESENT"], "FAIL"),
        (["A-PRESENT"], "PASS"),
    ], start=203):
        evidence = entry(fixture, "verification")
        evidence["payload"].update(plan=plan_ref, candidate=candidate_ref, assertionIds=ids, outcome=outcome)
        evidence_refs.append(publish_variant(contracts, evidence, number))
    result = entry(fixture, "results")
    result["payload"].update(plan=plan_ref, candidate=candidate_ref, routing="BLOCKED")
    result["payload"]["results"][0].update(status="FAIL", assertionIds=["A-ABSENT", "A-SAFE"], evidence=evidence_refs[:2])
    for other in result["payload"]["results"][1:]:
        other["evidence"] = evidence_refs[2:]
    if failure_applies:
        ref = publish_variant(contracts, result, 206)
        assert contracts.read(ref)["results"][0]["status"] == "FAIL"
        result["payload"]["results"][0]["status"] = "PASS"
        with pytest.raises(IntentContractError, match="UNPROVEN_PASS"):
            contracts.validate(result["metadata"], result["payload"])
    else:
        with pytest.raises(IntentContractError, match="UNPROVEN_FAIL"):
            contracts.validate(result["metadata"], result["payload"])


@pytest.mark.parametrize("criterion_ids", [[], ["AC-ABSENT"], ["UNKNOWN-CRITERION"]])
def test_verification_feedback_and_followups_resolve_original_intent(criterion_ids):
    fixture, _, contracts = setup()
    feedback = entry(fixture, "feedback")
    feedback["payload"].update(subject=fixture["references"]["verification"], category="CLARIFICATION",
                               reason="UNSUPPORTED_VERIFICATION", routing="REVIEW_REQUIRED", criterionIds=criterion_ids)
    if criterion_ids == ["UNKNOWN-CRITERION"]:
        with pytest.raises(IntentContractError, match="UNKNOWN_CRITERION"):
            contracts.validate(feedback["metadata"], feedback["payload"])
        return
    feedback_ref = publish_variant(contracts, feedback, 200)
    proposal = entry(fixture, "followup")
    proposal["payload"].update(feedback=feedback_ref, response={"kind": "CLARIFICATION",
        "criterionIds": ["AC-ABSENT"], "questions": ["Which verification is required?"]})
    proposal_ref = publish_variant(contracts, proposal, 201)
    assert contracts.read(proposal_ref)["feedback"] == feedback_ref
    # Valid feedback for one intent cannot authorize a response for its amendment.
    intent = entry(fixture, "intent")
    intent["payload"].update(parentIntent=fixture["references"]["intent"], amendmentReason="Clarify interpretation.")
    intent["payload"]["criteria"][0]["interpretation"] = "Amended interpretation."
    amended_ref = publish_variant(contracts, intent, 202)
    proposal["payload"]["intent"] = amended_ref
    with pytest.raises(IntentContractError, match="INTENT_BINDING_MISMATCH"):
        contracts.validate(proposal["metadata"], proposal["payload"])


def test_full_hundred_attempt_lineage_can_be_published_and_read():
    fixture, store, original = setup()
    limits = dict(original.authority.followup_limits, context=100, total=100)
    contracts = IntentContracts(store, replace(original.authority, followup_limits=limits))
    parent = None
    for attempt in range(1, 101):
        item = entry(fixture, "followup")
        item["metadata"]["id"] = f"generatedartifact-{1000 + attempt:012x}"
        item["payload"].update(limits=limits, feedback=None, attempt=attempt, parentProposal=parent)
        # Seed immutable history; the public API validates the entire lineage on
        # the final publication and again when it is read.
        metadata = (contracts if attempt == 100 else store).publish(item["metadata"], item["payload"])
        parent = reference(metadata, item["payload"])
    assert contracts.read(parent)["attempt"] == 100
    wrong_type = dict(parent, contractType="INTENT_CONTRACT")
    with pytest.raises(IntentContractError, match="REFERENCE_TYPE_MISMATCH"):
        contracts.read(wrong_type)


def test_uncached_reference_descent_still_has_a_depth_limit():
    fixture, store, contracts = setup()
    parent = fixture["references"]["intent"]
    for number in range(100):
        item = entry(fixture, "intent")
        item["metadata"]["id"] = f"generatedartifact-{1000 + number:012x}"
        item["payload"].update(parentIntent=parent, amendmentReason="Clarify interpretation.")
        metadata = store.publish(item["metadata"], item["payload"])
        parent = reference(metadata, item["payload"])
    with pytest.raises(IntentContractError, match="EVIDENCE_LIMIT_EXCEEDED"):
        contracts.read(parent)


@pytest.mark.parametrize("provenance_revision", [None, "a" * 40, "b" * 40])
def test_raw_verification_revision_provenance_cannot_conflict(provenance_revision):
    fixture, store, contracts = setup()
    report = entry(fixture, "raw-report")
    report["metadata"]["id"] = "generatedartifact-abcdef123456"
    if provenance_revision is None:
        report["metadata"]["provenance"].pop("repositoryRevision")
    else:
        report["metadata"]["provenance"]["repositoryRevision"] = provenance_revision
    raw_metadata = store.publish(report["metadata"], report["payload"])
    evidence = entry(fixture, "verification")
    evidence["metadata"]["id"] = "generatedartifact-abcdef123457"
    evidence["payload"]["evidence"] = [{"artifactId": raw_metadata["id"], "contentDigest": raw_metadata["contentAddress"]}]
    if provenance_revision == "b" * 40:
        with pytest.raises(IntentContractError, match="REVISION_MISMATCH"):
            contracts.publish(evidence["metadata"], evidence["payload"])
        metadata = store.publish(evidence["metadata"], evidence["payload"])
        with pytest.raises(IntentContractError, match="REVISION_MISMATCH"):
            contracts.read(reference(metadata, evidence["payload"]))
    else:
        ref = publish_variant(contracts, evidence, 200)
        assert contracts.read(ref)["outcome"] == "PASS"
