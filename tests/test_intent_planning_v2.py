"""Versioned outcome/target bindings and uncertainty through the real handlers."""

from copy import deepcopy

import pytest

from aep.context_identity import context_identity
from aep.intent_grounding import target_id
from aep.intent_planning import PAIRED_MODE, proposal_schema
from aep.provider_schema import validate_openai_strict_schema
from aep.task_dag import InvalidWorkflowGraphError
from test_intent_planning import paired_fixture, payloads, reanchor, setup, step


def paired_targets():
    data = paired_fixture()
    lines = data["event"]["issue"]["body"].splitlines(keepends=True)
    lines[0] = "Remove `Obsolete sentence.` from Overview and show `Updated wording` in Keep of `README.md`.\n"
    data["event"]["issue"]["body"] = "".join(lines)
    reanchor(data)
    record = data["analysis"]["interpretations"][0]
    record["targets"].append({"path": "README.md", "kind": "MARKDOWN_SECTION", "selector": "Keep"})
    record["outcomes"].append({"kind": "PRESENCE", "expected": "Updated wording", "targetIndexes": [1]})
    cid = record["sourceId"].replace("source-", "criterion-")
    data["plan"]["assertions"] = [
        {"criterionIds": [cid], "targetIds": [target_id(record["targets"][i])],
         "kind": o["kind"], "expected": o["expected"]}
        for i, o in enumerate(record["outcomes"])
    ] + data["plan"]["assertions"][1:]
    return data


@pytest.mark.parametrize("schema", ["analysisProposal", "planProposal"])
def test_v2_provider_schemas_remain_strict(schema):
    validate_openai_strict_schema(proposal_schema(schema, PAIRED_MODE))


@pytest.mark.parametrize("mutation", ["correct", "swapped", "overbroad", "missing_pair", "split", "combined"])
def test_outcome_target_pairs_are_complete_and_cannot_be_swapped(tmp_path, mutation):
    data = paired_targets()
    assertions = data["plan"]["assertions"]
    record = data["analysis"]["interpretations"][0]
    if mutation == "swapped":
        assertions[0]["targetIds"], assertions[1]["targetIds"] = assertions[1]["targetIds"], assertions[0]["targetIds"]
    elif mutation == "overbroad":
        assertions[0]["targetIds"] += assertions[1]["targetIds"]
    elif mutation in {"missing_pair", "split", "combined"}:
        record["outcomes"][0]["targetIndexes"] = [0, 1]
        if mutation == "split":
            extra = deepcopy(assertions[0])
            extra["targetIds"] = assertions[1]["targetIds"][:]
            assertions.append(extra)
        elif mutation == "combined":
            assertions[0]["targetIds"] += assertions[1]["targetIds"]
    run = setup(tmp_path, data, contract=PAIRED_MODE, duplicate=True)
    step(run)
    step(run)
    assert run.results[0].succeeded, run.results
    if mutation in {"swapped", "overbroad", "missing_pair"}:
        assert not run.results[1].succeeded
        assert run.results[1].failure_class.value == "EVALUATION"
        assert ("MISSING_OUTCOME_TARGET" if mutation == "missing_pair" else "OUTCOME_TARGET_MISMATCH") in run.results[1].message
        assert not payloads(run, "OUTCOME_PLAN")
        assert not payloads(run, "GROUNDED_CONTEXT")
    else:
        assert run.results[1].succeeded, run.results
        report = payloads(run, "EVALUATION_REPORT")[-1]
        assert report["schemaVersion"] == "2.0.0"
        assert report["routing"] == "READY_FOR_SCOPE"
        assert report["suggestedChecks"] == data["plan"]["suggestedChecks"]
        assert all(e["status"] == "UNKNOWN" for e in report["results"])
        assert len(run.adapter.requests) == 2
        assert not any(a["kind"] in {"TEST", "BUILD"} for a in payloads(run, "OUTCOME_PLAN")[0]["assertions"])


@pytest.mark.parametrize("mutation", ["unknown_index", "empty_index", "unused_target", "invented_check"])
def test_invalid_bindings_fail_before_authoritative_analysis(tmp_path, mutation):
    data = paired_targets()
    record = data["analysis"]["interpretations"][0]
    if mutation == "unknown_index":
        record["outcomes"][0]["targetIndexes"] = [2]
    elif mutation == "empty_index":
        record["outcomes"][0]["targetIndexes"] = []
    elif mutation == "unused_target":
        record["outcomes"][1]["targetIndexes"] = [0]
    else:
        record["outcomes"][0].update(kind="TEST", expected="Run tests")
    run = setup(tmp_path, data, contract=PAIRED_MODE)
    step(run)
    assert not run.results[0].succeeded
    assert run.results[0].failure_class.value == "EVALUATION"
    assert {"unknown_index": "UNKNOWN_OUTCOME_TARGET", "empty_index": "UNKNOWN_OUTCOME_TARGET", "unused_target": "UNBOUND_OUTCOME_TARGET",
            "invented_check": "INVENTED_VERIFICATION_OBLIGATION"}[mutation] in run.results[0].message
    assert not payloads(run, "INTENT_CONTRACT")


@pytest.mark.parametrize("mutation", ["available", "missing", "scope", "assertion"])
def test_read_only_context_does_not_become_an_outcome_or_scope_target(tmp_path, mutation):
    data = paired_fixture()
    target = {"path": "missing.py" if mutation == "missing" else "helpers.py", "kind": "FILE", "selector": None}
    data["analysis"]["interpretations"][0]["readOnlyTargets"] = [target]
    if mutation != "missing":
        data["plan"]["readOnlyTargetIds"] = [target_id(target)]
    if mutation == "scope":
        data["plan"]["requests"] = [{"kind": "SCOPE", "targetIds": [target_id(target)],
            "operations": ["REPLACE"], "reason": "Try to promote read-only context."}]
    elif mutation == "assertion":
        data["plan"]["assertions"][0]["targetIds"] = [target_id(target)]
    run = setup(tmp_path, data, contract=PAIRED_MODE)
    step(run)
    step(run)
    assert run.results[0].succeeded, run.results
    if mutation in {"scope", "assertion"}:
        assert not run.results[1].succeeded
        assert ("READ_ONLY_SCOPE_REQUEST" if mutation == "scope" else "UNBOUND_CRITERION_TARGET") in run.results[1].message
        assert not payloads(run, "OUTCOME_PLAN")
    else:
        assert run.results[1].succeeded, run.results
        report = payloads(run, "EVALUATION_REPORT")[-1]
        assert report["routing"] == "READY_FOR_SCOPE"
        assert report["plan"]
        ground = payloads(run, "GROUNDED_CONTEXT")[0]
        if mutation == "missing":
            assert ground["omissions"]
        else:
            assert target_id(target) in payloads(run, "OUTCOME_PLAN")[0]["readOnlyTargetIds"]


@pytest.mark.parametrize("kind", ["empty", "denied", "optional_missing"])
def test_conflicts_and_optional_missing_targets_remain_explicit(tmp_path, kind):
    data = paired_fixture()
    if kind == "optional_missing":
        data["event"]["issue"]["body"] = "Optional: " + data["event"]["issue"]["body"]
        data["analysis"]["interpretations"][0]["targets"][0]["selector"] = "Missing"
        data["plan"]["assertions"] = data["plan"]["assertions"][1:]
    else:
        data["event"]["issue"]["body"] += "Do not modify `README.md`.\n" if kind == "denied" else "Only modify `helpers.py`.\n"
        extra = deepcopy(data["analysis"]["interpretations"][-1])
        data["analysis"]["interpretations"].append(extra)
    reanchor(data)
    run = setup(tmp_path, data, contract=PAIRED_MODE)
    step(run)
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    report = payloads(run, "EVALUATION_REPORT")[-1]
    if kind == "optional_missing":
        assert not payloads(run, "INTENT_CONTRACT")[0]["criteria"][0]["mandatory"]
        assert report["routing"] == "CONTEXT_REQUIRED"
        assert report["plan"] is None
    else:
        assert report["routing"] == "REVIEW_REQUIRED"
        assert any(c["ambiguities"] for c in payloads(run, "INTENT_CONTRACT")[0]["criteria"])


def test_v2_replay_preserves_pairing_and_rejects_changed_pairing(tmp_path):
    data = paired_targets()
    run = setup(tmp_path, data, contract=PAIRED_MODE)
    step(run)
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    run.store.update_status(run.workflow["id"], status="SUCCEEDED", expected_status="RUNNING", updated_at="2026-12-06T00:00:00Z")
    original = payloads(run, "EVALUATION_REPORT")
    replay = setup(tmp_path, data, contract=PAIRED_MODE, replay_from=run)
    step(replay)
    step(replay)
    assert all(r.succeeded for r in replay.results), replay.results
    packages = lambda r: [context_identity(p) for p in r.store.list_by_workflow_execution(r.workflow["id"]) if p.get("kind") == "ContextPackage"]
    assert packages(run) == packages(replay)
    changed = deepcopy(data)
    changed["analysis"]["interpretations"][0]["outcomes"][0]["targetIndexes"] = [0, 1]
    replay2 = setup(tmp_path, changed, contract=PAIRED_MODE, replay_from=run)
    step(replay2)
    step(replay2)
    assert replay2.results[0].succeeded
    assert not replay2.results[1].succeeded
    assert "rebuilt ContextPackage identity mismatch" in replay2.results[1].message
    assert len(replay2.adapter.requests) == 1
    assert payloads(run, "EVALUATION_REPORT") == original


def test_v1_rejects_v2_fields_and_mixed_versions_fail_dag_resolution(tmp_path):
    run = setup(tmp_path, paired_fixture())
    step(run)
    assert not run.results[0].succeeded
    assert not payloads(run, "INTENT_CONTRACT")
    def mixed(resources):
        next(r for r in resources if r["kind"] == "Task")["spec"]["executionContract"] = "intent-grounded/v1"
    (tmp_path / "mixed").mkdir()
    with pytest.raises(InvalidWorkflowGraphError, match="isolated two-Task"):
        setup(tmp_path / "mixed", paired_fixture(), contract=PAIRED_MODE, mutate_resources=mixed)


@pytest.mark.parametrize("kind", ["targetless", "unsupported", "ambiguous"])
def test_uncertain_interpretations_never_claim_acceptance(tmp_path, kind):
    data = paired_fixture()
    record = data["analysis"]["interpretations"][0]
    if kind == "targetless":
        record["targets"] = []
        record["outcomes"][0]["targetIndexes"] = []
        data["plan"]["assertions"] = data["plan"]["assertions"][1:]
        data["plan"]["requests"] = [{"kind": "CONTEXT", "paths": ["README.md"], "reason": "Locate the outcome target."}]
    elif kind == "unsupported":
        record["outcomes"][0].update(kind="BEHAVIOR", expected="Documentation remains understandable.")
        data["plan"]["assertions"][0].update(kind="BEHAVIOR", expected="Readers understand the documentation.")
    else:
        record["ambiguities"] = ["The intended wording needs clarification."]
    run = setup(tmp_path, data, contract=PAIRED_MODE)
    step(run)
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    report = payloads(run, "EVALUATION_REPORT")[-1]
    assert report["routing"] == ("CONTEXT_REQUIRED" if kind == "targetless" else "REVIEW_REQUIRED")
    assert all(e["status"] == "UNKNOWN" for e in report["results"])
    assert bool(report["plan"]) == (kind != "targetless")


def test_structural_capability_uses_only_each_outcomes_associated_targets(tmp_path):
    data = paired_targets()
    record = data["analysis"]["interpretations"][0]
    record["targets"][0] = {"path": "README.md", "kind": "FILE", "selector": None}
    record["outcomes"][0].update(kind="STRUCTURE", expected="FILE_EXISTS")
    data["plan"]["assertions"][0].update(kind="STRUCTURE", expected="FILE_EXISTS", targetIds=[target_id(record["targets"][0])])
    run = setup(tmp_path, data, contract=PAIRED_MODE)
    step(run)
    step(run)
    assert all(r.succeeded for r in run.results), run.results
    report = payloads(run, "EVALUATION_REPORT")[-1]
    assert report["routing"] == "READY_FOR_SCOPE"
    assert report["results"][0]["support"] == "GROUNDED_STRUCTURE"
