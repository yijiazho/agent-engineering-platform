import json

import pytest

from aep.rejected_proposal import MAX_SUMMARY_CHARS, summarize_rejected_proposal


def test_rejected_proposal_summary_is_bounded_redacted_and_identifies_structure():
    proposal = {
        "acceptanceCriteria": [
            {"id": "AC1", "text": "SECRET repository sentence that must not be copied"},
            {"id": "AC2", "text": "Another free-text repository requirement"},
        ],
        "implementationSteps": ["do private thing " * 500] * 200,
        "path": "src/private/module.py",
    }

    encoded = summarize_rejected_proposal(proposal)
    summary = json.loads(encoded)

    assert len(encoded) <= MAX_SUMMARY_CHARS
    assert summary["redacted"] is True
    assert summary["kind"] == "object"
    assert summary["fields"]["acceptanceCriteria"]["count"] == 2
    assert summary["fields"]["acceptanceCriteria"]["itemTypes"] == ["object"]
    assert set(summary["identifiers"]) == {"AC1", "AC2"}
    assert "SECRET" not in encoded
    assert "private" not in encoded
    assert "src/private/module.py" not in encoded


@pytest.mark.parametrize("value", [None, "text", 42, ["a", "b"]])
def test_rejected_proposal_summary_handles_non_mapping_output(value):
    summary = json.loads(summarize_rejected_proposal(value))
    assert summary["redacted"] is True
    assert len(json.dumps(summary)) <= MAX_SUMMARY_CHARS


def test_scheduler_accepts_bounded_rejected_proposal_summary_detail():
    from aep.task_execution import FailureClass
    from aep.workflow_scheduler import TaskExecutionResult
    from test_workflow_scheduler import FakeExecutor, node, scheduler, scheduler_inputs

    store, plan, execution = scheduler_inputs([node("analyze")])
    summary = summarize_rejected_proposal({"acceptanceCriteria": [{"id": "AC1"}]})
    executor = FakeExecutor({"analyze": [TaskExecutionResult.failure(
        FailureClass.EVALUATION, "structured output rejected",
        details={"rejectedProposalSummary": summary},
    )]})

    result = scheduler(store, executor).reconcile(plan, execution)

    assert result.task_executions[0]["failure"]["details"] == {
        "rejectedProposalSummary": summary
    }
