"""AEP-095: protocol integrity, semantic uncertainty and immutable v2 identities."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from aep.intent_interpretation import MODE, VERSION, analyze, freeze, request_sources, schema, validate_plan
from aep.intent_contracts import AUTHORITATIVE_TYPES, ContractAuthority, IntentContracts, IntentContractError, content_digest, validate_payload
from aep.intent_planning import artifact_reference
from aep.generated_artifact_store import InMemoryGeneratedArtifactStore
from aep.provider_schema import validate_openai_strict_schema, project_openai_strict_schema

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "fixtures/intent-interpretation"
REVISION = "a" * 40
WORKFLOW = "workflowexecution-aaaaaaaaaaaa"
TASK = "taskexecution-bbbbbbbbbbbb"


def fixture():
    return json.loads((FIXTURES / "issue-and-proposal.json").read_text(encoding="utf-8"))


def config():
    return next(r["spec"]["intentPlanning"]["constraints"] for r in json.loads((FIXTURES / "resources.json").read_text(encoding="utf-8")) if r["kind"] == "Task")


def frozen(data=None, parent=None, reason=None):
    data = data or fixture()
    return freeze(data["analysis"], request_sources(data["event"]), workflow_id=WORKFLOW, task_id=TASK,
        revision=REVISION, event_id=data["event"]["id"], platform_constraints=config(), parent=parent, amendment_reason=reason)


def codes(report):
    return {f["code"] for f in report["findings"]}


def test_source_manifest_includes_title_and_body_with_exact_character_spans():
    data = fixture()
    request = request_sources(data["event"])
    assert {s["field"] for s in request["sources"]} == {"title", "body"}
    for source in request["sources"]:
        assert data["event"]["issue"][source["field"]][source["start"]:source["end"]] == source["quote"]
    other = deepcopy(data["event"])
    other["issue"]["title"] += "!"
    assert request_sources(other)["requestDigest"] != request["requestDigest"]


def test_requirements_constraints_and_optional_checks_have_separate_frozen_ids():
    data = fixture()
    before = deepcopy(data)
    report = analyze(data["analysis"], request_sources(data["event"]))
    assert report["proposalValid"] and report["satisfaction"] == "UNKNOWN"
    intent = frozen(data)
    validate_payload(intent)
    assert len(intent["requirements"]) == len(intent["constraints"]) == len(intent["supplementaryChecks"]) == 1
    assert len(intent["requirements"][0]["sources"]) == 2
    assert intent["constraints"][0]["resolution"] == "PROPOSED"
    assert intent["platformConstraints"] == config()
    assert intent["supplementaryChecks"][0]["mandatory"] is False
    assert data == before


def test_identity_does_not_depend_on_summary_or_proposed_implementation():
    a, b = fixture(), fixture()
    b["analysis"]["requirements"][0].update(description="Explain how to inspect the replay.", interpretation="An equivalent paraphrase.", targets=[])
    assert frozen(a)["requirements"][0]["id"] == frozen(b)["requirements"][0]["id"]


def test_analysis_cannot_freeze_more_obligations_than_the_planner_can_cover():
    data = fixture()
    proposal = data["analysis"]
    original = deepcopy(proposal["requirements"][0])
    for i in range(127):
        requirement = deepcopy(original)
        requirement.update(localId=f"extra-{i}", sources=[requirement["sources"][0]])
        proposal["requirements"].append(requirement)
        proposal["sourceCoverage"][0]["itemIds"].append(requirement["localId"])
    Draft202012Validator(schema("analysisProposal")).validate(proposal)
    assert "PROPOSAL_LIMIT_EXCEEDED" in codes(analyze(proposal, request_sources(data["event"])))


@pytest.mark.parametrize("change,code,disposition", [
    (lambda p: p["sourceCoverage"].pop(), "SOURCE_COVERAGE_MISMATCH", "REPAIR"),
    (lambda p: p["sourceCoverage"][0].update(itemIds=[]), "UNOWNED_CRITERION", "REPAIR"),
    (lambda p: p["requirements"][0]["sources"][0].update(quote="Fabricated"), "SOURCE_BINDING_MISMATCH", "BLOCK"),
    (lambda p: p["constraints"][0].update(localId="example"), "DUPLICATE_IDENTITY", "REPAIR"),
    (lambda p: p["supplementaryChecks"][0]["relatedRequirementIds"].append("unknown"), "UNKNOWN_CRITERION_ID", "REPAIR"),
    (lambda p: p["constraints"][0]["ambiguities"].append("Which README?"), "AMBIGUOUS_INTENT", "REVIEW"),
    (lambda p: p["constraints"][0].update(paths=["guessed.md"]), "AMBIGUOUS_INTENT", "REVIEW"),
    (lambda p: p.update(extra="unexpected"), "INVALID_SCHEMA", "REPAIR"),
])
def test_structured_findings_preserve_distinct_failure_and_review_dispositions(change, code, disposition):
    data = fixture()
    change(data["analysis"])
    report = analyze(data["analysis"], request_sources(data["event"]))
    assert code in codes(report)
    matched = next(f for f in report["findings"] if f["code"] == code)
    assert matched["location"].startswith("/") and matched["explanation"]
    assert matched["disposition"] == disposition
    assert report["proposalValid"] == (disposition == "REVIEW")
    assert report["satisfaction"] == "UNKNOWN"


def test_plan_accepts_paraphrases_and_many_to_many_decomposition():
    data, intent = fixture(), frozen()
    one = data["plan"]
    assert validate_plan(one, intent)["proposalValid"]
    two = deepcopy(one)
    two["strategy"] = "Explain the same outcome using another organization."
    two["steps"].append({**two["steps"][0], "id": "second-step", "summary": "A different decomposition."})
    for coverage in two["coverage"]:
        coverage["stepIds"].append("second-step")
    assert validate_plan(two, intent)["proposalValid"]


@pytest.mark.parametrize("reference", ["diffcheck", "check", "invented-requirement"])
def test_optional_check_cannot_become_a_user_obligation(reference):
    intent, proposal = frozen(), fixture()["plan"]
    if reference == "check":
        reference = intent["supplementaryChecks"][0]["id"]
    proposal["steps"][0]["obligationIds"].append(reference)
    report = validate_plan(proposal, intent)
    assert "UNKNOWN_CRITERION_ID" in codes(report)
    assert not report["proposalValid"]


def test_missing_verification_is_unknown_review_and_safe_planning_can_continue():
    proposal, intent = fixture()["plan"], frozen()
    proposal["coverage"][0].update(disposition="UNKNOWN", verificationStrategy=None, reason="No implementation is configured.")
    report = validate_plan(proposal, intent)
    assert report["proposalValid"] and report["routing"] == "REVIEW_REQUIRED"
    assert "UNSUPPORTED_VERIFICATION" in codes(report)
    assert report["satisfaction"] == "UNKNOWN"


@pytest.mark.parametrize("code,route", [("POLICY_DENIED", "BLOCKED"), ("SCOPE_DENIED", "BLOCKED"),
    ("PROVENANCE_DENIED", "BLOCKED"), ("UNSUPPORTED_VERIFICATION", "REVIEW_REQUIRED"), ("AMBIGUOUS_INTENT", "REVIEW_REQUIRED")])
def test_denials_and_uncertainty_cannot_be_downgraded_to_repair(code, route):
    from aep.intent_interpretation import finding, summary
    assert summary("ANALYSIS", [finding(code, "/", disposition="REPAIR")])["routing"] == route


def test_dropping_a_frozen_constraint_is_a_coverage_error():
    proposal = fixture()["plan"]
    proposal["coverage"].pop()
    report = validate_plan(proposal, frozen())
    assert "UNOWNED_CRITERION" in codes(report)
    assert not report["proposalValid"]


def exact_fixture():
    data = fixture()
    old_sources = request_sources(data["event"])["sources"]
    data["event"]["issue"]["title"] = 'Include exactly: "Hello, replay!"'
    sources = request_sources(data["event"])["sources"]
    mapping = {old["id"]: new for old, new in zip(old_sources, sources)}
    def citation(source):
        return {"sourceId": source["id"], "start": 0, "end": len(source["quote"]), "quote": source["quote"]}
    for field in ("requirements", "constraints"):
        for item in data["analysis"][field]:
            item["sources"] = [citation(mapping[r["sourceId"]]) for r in item["sources"]]
    for record in data["analysis"]["sourceCoverage"]:
        record["sourceId"] = mapping[record["sourceId"]]["id"]
    source = sources[0]
    start = source["quote"].index("Hello, replay!")
    literal = {"sourceId": source["id"], "start": start, "end": start + len("Hello, replay!"), "quote": "Hello, replay!"}
    data["analysis"]["requirements"][0]["literal"] = {"mode": "EXACT_BYTES", "value": "Hello, replay!", "source": literal}
    return data


def test_exact_literal_stays_exact_while_examples_do_not_create_literal_bindings():
    data = exact_fixture()
    intent = frozen(data)
    proposal = fixture()["plan"]
    ids = [r["id"] for f in ("requirements", "constraints") for r in intent[f]]
    proposal["steps"][0]["obligationIds"] = ids
    for index, coverage in enumerate(proposal["coverage"]):
        coverage["obligationId"] = ids[index]
    proposal["supplementaryCheckIds"] = []
    proposal["literalBindings"] = [{"requirementId": ids[0], "value": "Hello, replay!"}]
    assert validate_plan(proposal, intent)["proposalValid"]
    proposal["literalBindings"][0]["value"] += " altered"
    assert "LITERAL_BINDING_MISMATCH" in codes(validate_plan(proposal, intent))
    example = deepcopy(intent)
    example["requirements"][0]["literal"]["mode"] = "EXAMPLE"
    assert "LITERAL_BINDING_MISMATCH" in codes(validate_plan(proposal, example))


@pytest.mark.parametrize("name", ["analysisProposal", "planProposal"])
def test_versioned_provider_schemas_and_reference_projection(name):
    value = schema(name)
    validate_openai_strict_schema(value)
    if name == "planProposal":
        value = schema(name, frozen())
        validate_openai_strict_schema(value)
        projected = project_openai_strict_schema(value)
        allowed = projected["$defs"]["coverage"]["properties"]["obligationId"]["enum"]
        assert set(allowed) == {r["id"] for f in ("requirements", "constraints") for r in frozen()[f]}
        assert not set(allowed) & {c["id"] for c in frozen()["supplementaryChecks"]}


def test_public_v2_schema_wrappers_resolve_and_validate_the_frozen_contract():
    from referencing import Registry, Resource
    directory = ROOT / "schemas/runtime/intent-planning/v2"
    registry = Registry()
    for path in directory.glob("*.json"):
        value = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(value)
        registry = registry.with_resource(value["$id"], Resource.from_contents(value))
    wrapper = json.loads((directory / "intent-contract.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(wrapper, registry=registry).validate(frozen())


def contracts():
    request = request_sources(fixture()["event"])
    authority = ContractAuthority(workflow_execution_id=WORKFLOW, repository_revision=REVISION,
        event_id=fixture()["event"]["id"], request_digest=request["requestDigest"],
        issuers={kind: frozenset({"controller"}) for kind in AUTHORITATIVE_TYPES}, interpretation_constraints=config(),
        interpretation_sources=tuple(request["sources"]))
    return IntentContracts(InMemoryGeneratedArtifactStore(), authority)


def metadata(payload, suffix="a"):
    return {"apiVersion": "aep.dev/v1alpha1", "kind": "GeneratedArtifact", "id": "generatedartifact-" + suffix * 24,
        "traceId": "trace-fixture", "createdAt": "2026-12-17T00:00:00Z", "updatedAt": "2026-12-17T00:00:00Z",
        "taskExecutionId": payload["taskExecutionId"], "artifactType": payload["contractType"], "repositoryRevision": REVISION,
        "provenance": {"actor": "controller", "workflowExecutionId": WORKFLOW, "taskExecutionId": payload["taskExecutionId"],
                       "repositoryRevision": REVISION, "resourceRefs": []}, "mediaType": "application/json"}


def test_v2_contracts_publish_and_read_exact_versions_without_legacy_reinterpretation():
    service, payload = contracts(), frozen()
    meta = service.publish(metadata(payload), payload)
    reference = artifact_reference(meta, payload)
    assert service.read(reference) == payload
    with pytest.raises(IntentContractError):
        service.read({**reference, "schemaVersion": "1.0.0"})
    with pytest.raises(IntentContractError, match="IDENTITY_MANIFEST"):
        corrupt = deepcopy(payload)
        rid = corrupt["requirements"][0]["id"]
        corrupt = json.loads(json.dumps(corrupt).replace(rid, "requirement-forged"))
        service.publish(metadata(corrupt, "b"), corrupt)


def test_amendments_retain_parent_and_require_explicit_controller_reason():
    service, parent = contracts(), frozen()
    saved = service.publish(metadata(parent), parent)
    reference = artifact_reference(saved, parent)
    with pytest.raises(IntentContractError, match="AMENDMENT_LINEAGE_REQUIRED"):
        frozen(parent=reference)
    data = fixture()
    data["analysis"]["requirements"][0]["interpretation"] = "Clarified interpretation retaining source and obligations."
    amended = frozen(data, parent=reference, reason="Operator accepted clarification.")
    saved_amendment = service.publish(metadata(amended, "b"), amended)
    assert service.read(artifact_reference(saved_amendment, amended))["parentIntent"] == reference
    assert service.read(reference) == parent


def test_explicit_amendment_can_bind_new_request_bytes_without_rewriting_parent():
    service, parent = contracts(), frozen()
    saved = service.publish(metadata(parent), parent)
    reference = artifact_reference(saved, parent)
    data = exact_fixture()
    request = request_sources(data["event"])
    child_service = IntentContracts(service.store, replace(service.authority,
        request_digest=request["requestDigest"], interpretation_sources=tuple(request["sources"])))
    child = frozen(data, parent=reference, reason="Controller accepted a new clarification source.")
    child_meta = child_service.publish(metadata(child, "b"), child)
    assert child_service.read(artifact_reference(child_meta, child))["parentIntent"] == reference
    assert service.read(reference) == parent


def test_forged_source_manifest_and_broadened_platform_scope_are_blocked():
    service = contracts()
    payload = frozen()
    payload["sources"][0]["quote"] = "invented"
    with pytest.raises(IntentContractError, match="SOURCE_BINDING_MISMATCH"):
        service.publish(metadata(payload), payload)
    payload = frozen()
    payload["platformConstraints"]["allowedPaths"] = ["src/runtime.py"]
    with pytest.raises(IntentContractError, match="SCOPE_DENIED"):
        service.publish(metadata(payload), payload)


def setup(tmp_path, data=None, **kwargs):
    import test_intent_planning as original
    resources = json.loads((FIXTURES / "resources.json").read_text(encoding="utf-8"))
    mutation = kwargs.pop("mutate_resources", None)
    def mutate(values):
        values[:] = deepcopy(resources)
        if mutation:
            mutation(values)
    kwargs.setdefault("workflow_version", "2.0.0")
    return original.setup(tmp_path, data=data or fixture(), mutate_resources=mutate, **kwargs)


def test_real_two_task_route_freezes_and_consumes_identities_without_grants(tmp_path):
    from test_intent_planning import step, payloads, git
    run = setup(tmp_path, duplicate=True)
    step(run)
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    assert len(run.adapter.requests) == 2
    intent = payloads(run, "INTENT_CONTRACT")[0]
    assert intent["schemaVersion"] == VERSION and len(intent["requirements"]) == 1
    assert intent["constraints"][0]["resolution"] == "PROPOSED"
    assert intent["supplementaryChecks"][0]["mandatory"] is False
    assert len(payloads(run, "OUTCOME_PLAN")) == 1
    reports = payloads(run, "EVALUATION_REPORT")
    assert all(r["summary"]["satisfaction"] == "UNKNOWN" for r in reports)
    assert not payloads(run, "SCOPE_GRANT") and not payloads(run, "REQUIREMENT_RESULTS")
    assert git(run.root, "status", "--porcelain") == ""
    tasks = [t for t in run.store.list_by_workflow_execution(run.workflow["id"]) if t.get("kind") == "TaskExecution"]
    resolved = run.store.get(tasks[1]["resolvedAgentId"])
    assert set(resolved["outputSchema"]["$defs"]["coverage"]["properties"]["obligationId"]["enum"]) == {
        r["id"] for field in ("requirements", "constraints") for r in intent[field]}


def test_model_selection_planner_persists_projected_schema_before_dispatch(tmp_path):
    from test_intent_planning import step, payloads
    def selection(values):
        model = next(r for r in values if r["kind"] == "Model")
        policy_ref = {"kind": "ModelSelectionPolicy", "name": "intent-selection", "version": "1.0.0"}
        values.append({"apiVersion": "aep.dev/v1alpha1", "kind": "ModelSelectionPolicy",
            "metadata": {"name": policy_ref["name"], "version": policy_ref["version"]},
            "spec": {"strategy": "DECLARED_ORDER", "candidates": [
                {"kind": "Model", "name": model["metadata"]["name"], "version": model["metadata"]["version"]}]}})
        for agent in (r for r in values if r["kind"] == "Agent"):
            agent["spec"]["modelSelectionRef"] = policy_ref
    run = setup(tmp_path, mutate_resources=selection, duplicate=True)
    step(run)
    intent = payloads(run, "INTENT_CONTRACT")[0]
    invoke = run.adapter.invoke
    def verify_before_dispatch(request):
        planner = next(t for t in run.store.list_by_workflow_execution(run.workflow["id"])
                       if t.get("kind") == "TaskExecution" and t["taskRef"]["name"] == "build-implementation-plan")
        saved = run.store.get(planner["modelAdmission"]["resolvedAgentId"])
        assert saved["outputSchema"] == schema("planProposal", intent)
        return invoke(request)
    run.adapter.invoke = verify_before_dispatch
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    assert len(run.adapter.requests) == 2
    assert len(payloads(run, "OUTCOME_PLAN")) == 1


@pytest.mark.parametrize("invalid", ["schema", "unknown", "unowned", "source"])
def test_failed_proposals_preserve_inspectable_non_authorizing_attempts(tmp_path, invalid):
    from test_intent_planning import step, payloads
    data = fixture()
    if invalid == "schema": data["analysis"] = {"invalid": "original response"}
    elif invalid == "source": data["analysis"]["requirements"][0]["sources"][0]["quote"] = "Fabricated source"
    elif invalid == "unknown": data["plan"]["coverage"][0]["obligationId"] = "diffcheck"
    else: data["plan"]["coverage"].pop()
    run = setup(tmp_path, data)
    step(run)
    if invalid in {"unknown", "unowned"}: step(run)
    assert not run.results[-1].succeeded
    reports = payloads(run, "EVALUATION_REPORT")
    failure = reports[-1]
    assert not failure["summary"]["proposalValid"]
    assert failure["rawProposal"] == data["analysis" if invalid in {"schema", "source"} else "plan"]
    assert not failure["intent"] and not failure["plan"]
    assert not payloads(run, "OUTCOME_PLAN")
    from aep.inspection_cli import ExecutionInspector
    record = next(m for m in run.store.list_by_workflow_execution(run.workflow["id"])
                  if m.get("kind") == "GeneratedArtifact" and m.get("interpretationSummary", {}).get("proposalValid") is False)
    assert ExecutionInspector({}).safe_output(record)["interpretationSummary"]["findings"]
    assert ExecutionInspector({}).safe_output(failure)["rawProposal"] == "[REDACTED]"


def test_uncertainty_completes_planning_with_review_and_unchanged_budget(tmp_path):
    from test_intent_planning import step, payloads
    data = fixture()
    data["analysis"]["constraints"][0]["ambiguities"] = ["The requested scope needs confirmation."]
    data["plan"]["coverage"][0]["verificationStrategy"] = None
    run = setup(tmp_path, data)
    step(run)
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    assert all(r["summary"]["routing"] == "REVIEW_REQUIRED" for r in payloads(run, "EVALUATION_REPORT"))
    assert run.store.get(run.workflow["id"])["budgetConsumption"]["workflow"]["modelInvocations"] == 2


def test_exact_replay_rebuild_retains_frozen_ids_and_source_evidence(tmp_path):
    from test_intent_planning import step, payloads, NOW
    run = setup(tmp_path)
    step(run)
    step(run)
    source = run.store.update_status(run.workflow["id"], "SUCCEEDED", expected_status="RUNNING", updated_at=NOW)
    original = deepcopy(dict(source))
    historical = payloads(run, "INTENT_CONTRACT")[0]
    replay = setup(run.root.parent, replay_from=run)
    step(replay)
    step(replay)
    assert all(result.succeeded for result in replay.results), replay.results
    assert run.store.get(source["id"]) == original
    intents = payloads(replay, "INTENT_CONTRACT")
    assert intents[0]["requirements"] == historical["requirements"]
    assert intents[0]["constraints"] == historical["constraints"]
    assert intents[0]["sources"] == historical["sources"]


def test_mixed_contract_versions_and_downstream_execution_are_rejected(tmp_path):
    from aep.task_dag import InvalidWorkflowGraphError
    def mutate(values):
        next(r for r in values if r["kind"] == "Task" and r["metadata"]["name"] == "build-implementation-plan")["spec"]["executionContract"] = "intent-grounded/v1"
    with pytest.raises(InvalidWorkflowGraphError, match="isolated"):
        setup(tmp_path, mutate_resources=mutate)


def test_schema_pass_cannot_make_a_failed_analysis_invocation_authoritative(tmp_path):
    from test_intent_planning import step, payloads
    run = setup(tmp_path)
    step(run)
    task = next(t for t in run.store.list_by_workflow_execution(run.workflow["id"]) if t.get("kind") == "TaskExecution")
    invocation_id = task["agentInvocationIds"][0]
    # Simulate inconsistent persisted evidence while leaving its schema
    # Evaluation PASS intact. The planner must not dispatch another Model.
    run.store._objects[invocation_id]["status"] = "FAILED"
    step(run)
    assert not run.results[-1].succeeded
    assert len(run.adapter.requests) == 1
    assert not payloads(run, "OUTCOME_PLAN")


def reordered_uncertain_analysis(fields):
    from aep.intent_contracts import canonical_bytes
    data = fixture()
    proposal = data["analysis"]
    anchors = deepcopy(proposal["requirements"][0]["sources"])
    for field in fields:
        original = proposal[field][0]
        original["ambiguities"] = ["This interpretation needs review."]
        extra = deepcopy(original)
        extra["localId"] = "second-" + field
        extra["sources"] = [deepcopy(anchors[0 if field == "requirements" else 1])]
        if field == "requirements":
            extra["targets"] = []
        proposal[field].append(extra)
        owner = next(c for c in proposal["sourceCoverage"] if c["sourceId"] == extra["sources"][0]["sourceId"])
        role = "REQUIREMENT" if field == "requirements" else "CONSTRAINT"
        if role not in owner["roles"]:
            owner["roles"].append(role)
        owner["itemIds"].append(extra["localId"])
        proposal[field].sort(key=lambda item: canonical_bytes({"sources": item["sources"]}), reverse=True)
    return data


@pytest.mark.parametrize("fields", [("requirements",), ("constraints",), ("requirements", "constraints")])
def test_uncertain_assessment_round_trips_after_source_sort(fields):
    from aep.intent_contracts import canonical_bytes
    data = reordered_uncertain_analysis(fields)
    intent = frozen(data)
    service = contracts()
    saved = service.publish(metadata(intent), intent)
    assert service.read(artifact_reference(saved, intent)) == intent
    assert intent["assessment"]["routing"] == "REVIEW_REQUIRED"
    locations = {item["id"]: f"/{field}/{index}" for field in fields for index, item in enumerate(intent[field])}
    for f in intent["assessment"]["findings"]:
        if f["reference"] in locations:
            assert f["location"] == locations[f["reference"]]
    ascending = deepcopy(data)
    for field in fields:
        ascending["analysis"][field].sort(key=lambda item: canonical_bytes({"sources": item["sources"]}))
    assert frozen(ascending) == intent


def test_reordered_uncertain_analysis_publishes_review_evidence_in_real_handler(tmp_path):
    from test_intent_planning import step, payloads
    run = setup(tmp_path, reordered_uncertain_analysis(("requirements", "constraints")))
    step(run)
    assert run.results[0].succeeded, run.results[0]
    assert len(run.adapter.requests) == 1
    assert payloads(run, "INTENT_CONTRACT")[0]["assessment"]["routing"] == "REVIEW_REQUIRED"
    assert payloads(run, "EVALUATION_REPORT")[0]["summary"]["routing"] == "REVIEW_REQUIRED"


@pytest.mark.parametrize("missing", ["REQUIREMENT", "CONSTRAINT"])
def test_each_declared_source_role_requires_its_own_owner(missing):
    data = fixture()
    proposal = data["analysis"]
    if missing == "CONSTRAINT":
        reference = deepcopy(proposal["constraints"][0]["sources"][0])
        proposal["constraints"] = []
        proposal["requirements"][0]["sources"].append(reference)
        coverage = next(c for c in proposal["sourceCoverage"] if c["sourceId"] == reference["sourceId"])
        coverage.update(roles=["REQUIREMENT", "CONSTRAINT"], itemIds=[proposal["requirements"][0]["localId"]])
    else:
        proposal["constraints"][0]["sources"].extend(deepcopy(proposal["requirements"][0]["sources"]))
        proposal["requirements"] = []
        proposal["supplementaryChecks"] = []
        for coverage in proposal["sourceCoverage"]:
            if "REQUIREMENT" in coverage["roles"]:
                coverage.update(roles=["REQUIREMENT", "CONSTRAINT"], itemIds=[proposal["constraints"][0]["localId"]])
    Draft202012Validator(schema("analysisProposal")).validate(proposal)
    report = analyze(proposal, request_sources(data["event"]))
    assert not report["proposalValid"]
    assert "UNOWNED_CRITERION" in codes(report)
    with pytest.raises(IntentContractError, match="UNOWNED_CRITERION"):
        frozen(data)


@pytest.mark.parametrize("disposition", ["PLANNED", "UNKNOWN"])
def test_requirement_without_steps_must_retain_unknown_review(disposition):
    data = fixture()
    proposal = data["plan"]
    proposal["steps"] = []
    for coverage in proposal["coverage"]:
        coverage["stepIds"] = []
    proposal["coverage"][0]["disposition"] = disposition
    report = validate_plan(proposal, frozen(data))
    if disposition == "PLANNED":
        assert not report["proposalValid"]
        assert "UNOWNED_CRITERION" in codes(report)
    else:
        assert report["proposalValid"] and report["routing"] == "REVIEW_REQUIRED"


def test_global_constraint_does_not_require_an_implementation_step():
    data = fixture()
    cid = frozen(data)["constraints"][0]["id"]
    data["plan"]["steps"][0]["obligationIds"].remove(cid)
    data["plan"]["coverage"][1]["stepIds"] = []
    assert validate_plan(data["plan"], frozen(data))["proposalValid"]


@pytest.mark.parametrize("disposition", ["PLANNED", "UNKNOWN"])
def test_step_less_plan_has_correct_handler_evidence(tmp_path, disposition):
    from test_intent_planning import step, payloads
    data = fixture()
    data["plan"]["steps"] = []
    for coverage in data["plan"]["coverage"]:
        coverage["stepIds"] = []
    data["plan"]["coverage"][0]["disposition"] = disposition
    run = setup(tmp_path, data)
    step(run)
    step(run)
    assert run.results[-1].succeeded == (disposition == "UNKNOWN")
    report = payloads(run, "EVALUATION_REPORT")[-1]
    if disposition == "PLANNED":
        assert not payloads(run, "OUTCOME_PLAN")
        assert "UNOWNED_CRITERION" in codes(report["summary"])
    else:
        assert len(payloads(run, "OUTCOME_PLAN")) == 1
        assert report["summary"]["routing"] == "REVIEW_REQUIRED"
