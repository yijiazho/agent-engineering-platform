from copy import deepcopy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from aep.analyze_issue import (
    AnalyzeIssueContractError, _normalize_evaluator_owned_predicates,
    _validate_acceptance_criterion_insertions, _validate_evaluator_owned_requirements,
)
from aep.model_invocation import ModelResponse, ModelUsage
from test_analyze_issue import setup_handler, resource_collection, TASK_EXECUTION_ID

ROOT = Path(__file__).parents[1]


def production_schema():
    return json.loads((ROOT / ".ai/agents/issue-analyzer.yaml").read_text(encoding="utf-8"))["spec"]["outputSchema"]


def legacy_schema():
    return json.loads((ROOT / "fixtures/documentation-scope/legacy-analysis.schema.json").read_text())


def legacy_examples():
    return json.loads((ROOT / "fixtures/documentation-scope/legacy-ownership-examples.json").read_text())


def examples():
    prompt = json.loads((ROOT / ".ai/prompts/issue-analysis.yaml").read_text(encoding="utf-8"))
    formatting = prompt["spec"]["formatting"]
    body = formatting.split("Criterion ownership examples (partial analyses; other required fields must still be supplied):\n", 1)[1]
    return json.loads(body.split("\nEnd criterion ownership examples.", 1)[0])


def complete(partial):
    return {**deepcopy(partial), "requestedChange": "Correct the README task count.",
            "risks": [], "likelyRepositoryAreas": ["README.md"]}


@pytest.mark.parametrize("name", ["documentOnly", "documentAndExplicitDiffCheck", "documentAndUnsupportedOutcomes", "documentAndScopeRestriction"])
def test_prompt_examples_match_production_schema_and_semantic_ownership(name):
    output = complete(examples()[name])
    original = deepcopy(output)
    Draft202012Validator(production_schema()).validate(output)
    _validate_acceptance_criterion_insertions(output)
    _validate_evaluator_owned_requirements(output)
    normalized, evidence = _normalize_evaluator_owned_predicates(output)
    assert normalized == original and evidence == ()
    assert output == original
    assert output["acceptanceCriterionInsertions"][0]["requiredInsertions"]
    assert all(item["criterionId"] != "count" for item in output["evaluatorRequirements"])


def test_observed_mixed_ownership_fails_before_artifact_publication():
    partial = json.loads((ROOT / "fixtures/planning-evidence/invalid-content-evaluator-ownership.json").read_text(encoding="utf-8"))
    output = complete(partial)
    Draft202012Validator(legacy_schema()).validate(output)
    store, handler, task, adapter = setup_handler(
        ModelResponse(output=output, usage=ModelUsage(10, 10), latency_ms=1),
        resource_set=resource_collection(legacy_schema()),
    )
    result = handler.execute(task, store.get(TASK_EXECUTION_ID))
    assert not result.succeeded
    assert "evaluator-owned acceptance criteria must not require insertions" in result.message
    assert len(adapter.requests) == 1
    assert not store.get(TASK_EXECUTION_ID).get("generatedArtifactIds")


def test_removing_insertions_does_not_turn_content_into_a_diff_check():
    output = deepcopy(legacy_examples()["documentOnly"])
    output["acceptanceCriterionInsertions"][0]["requiredInsertions"] = []
    output["evaluatorRequirements"] = [{
        "criterionId": "count", "owner": "PATCH_EVALUATION",
        "requirementId": "DIFF_CHECK_PASSES", "path": "README.md",
        "selectionReason": "The content should be correct.",
    }]
    with pytest.raises(AnalyzeIssueContractError, match="unsupported evaluator-owned"):
        _normalize_evaluator_owned_predicates(output)


def test_unowned_criteria_cannot_be_silently_omitted():
    output = deepcopy(legacy_examples()["documentOnly"])
    output["acceptanceCriteria"].append({"id": "tests", "text": "Repository validation passes."})
    output["acceptanceCriterionInsertions"].append({"criterionId": "tests", "requiredInsertions": []})
    with pytest.raises(AnalyzeIssueContractError, match="every acceptance criterion"):
        _validate_evaluator_owned_requirements(output)
