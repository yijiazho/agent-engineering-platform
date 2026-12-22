"""Explicit legacy analysis adapter for the existing bounded repair controller."""
from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

from aep import proposal_repair
from aep.analyze_issue import AnalyzeIssueContractError, AnalyzeIssueTaskHandler
from aep.criterion_ownership import VERSION, PATH_REQUIREMENT, scope_binding, source_line
from aep.intent_contracts import content_digest
from aep.intent_interpretation import finding, request_sources, summary
from aep.intent_interpretation_runtime import IntentInterpretationTaskHandler
from aep.resource_loader import ResourceRef
from aep.task_execution import FailureClass
from aep.verification_capabilities import VerificationCapabilities
from aep.workflow_scheduler import TaskExecutionResult


def assessment_schema():
    return json.loads((Path(__file__).parents[2] /
        "schemas/runtime/proposal-repair/v1/ownership-assessment.schema.json").read_text(encoding="utf-8"))


def preserves(previous, current, event, revision):
    """Retain legacy criterion identities, literal declarations and trusted scope."""
    if not isinstance(previous, dict):
        return True
    def rows(value, key):
        items = value.get(key, [])
        return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
    old_ids = {r["id"] for r in rows(previous, "acceptanceCriteria") if isinstance(r.get("id"), str)}
    if not old_ids.issubset({r["id"] for r in current["acceptanceCriteria"]}):
        return False
    trusted_scope = set()
    for requirement in rows(previous, "evaluatorRequirements"):
        if requirement.get("requirementId") != PATH_REQUIREMENT:
            continue
        cid = requirement.get("criterionId")
        if not isinstance(cid, str) or cid not in old_ids:
            continue
        try:
            old = scope_binding(requirement, event, revision)
        except (ValueError, KeyError, TypeError):
            continue  # Invalid source declarations establish no authority.
        trusted_scope.add(cid)
        candidates = [r for r in current["evaluatorRequirements"]
                      if r["criterionId"] == cid and r["requirementId"] == PATH_REQUIREMENT]
        if not candidates or not set(scope_binding(candidates[0], event, revision)["allowedPaths"]).issubset(old["allowedPaths"]):
            return False
    def insertions(record):
        value = record.get("requiredInsertions", [])
        return {(r["path"], r["value"]) for r in value if isinstance(r, dict)
                and isinstance(r.get("path"), str) and isinstance(r.get("value"), str)} if isinstance(value, list) else set()
    new = {r["criterionId"]: insertions(r) for r in current["acceptanceCriterionInsertions"]}
    return all(not isinstance(r.get("criterionId"), str) or r["criterionId"] in trusted_scope
               or insertions(r).issubset(new.get(r["criterionId"], set()))
               for r in rows(previous, "acceptanceCriterionInsertions"))


class OwnershipRepairTaskHandler(IntentInterpretationTaskHandler):
    """Keep legacy artifacts/validators; reuse v2 scheduling, budgets and lineage."""

    execution_contract = None

    def __init__(self, owner):
        super().__init__(owner)
        self._ownership_repair = True
        self.runtime_id_namespace = owner.runtime_id_namespace
        self.artifact_type = owner.artifact_type

    def _id(self, role, execution):
        return "generatedartifact-" + content_digest({"contract": "ownership-repair/v1",
            "role": role, "task": execution["id"]})[7:31]

    def _validate_inputs(self, task, execution):
        workflow, event = AnalyzeIssueTaskHandler._validate_inputs(self, task, execution)
        discriminator = task.data["spec"]["outputs"].get("properties", {}).get("ownershipVersion", {})
        if (task.name != "analyze-issue" or task.data["spec"].get("executionContract")
                or discriminator.get("enum") != [VERSION] or not event):
            raise AnalyzeIssueContractError("legacy repair requires its pinned documentation-scope analysis contract")
        return workflow, event

    def execute(self, task, execution):
        try:
            self.task = task
            self.workflow, self.event = self._validate_inputs(task, execution)
            self.request = request_sources(self.event)
            workflow = self._resources.get(ResourceRef.from_mapping(dict(self.workflow["workflowRef"])))
            self.repair_config = proposal_repair.configuration(task, workflow)
            self.capabilities = VerificationCapabilities(self._resources, task, workflow)
            self.repair_parent = self.repair_model_ref = self.repair_feedback = None
            self.repair_obligations = []
            existing = self._artifact_store.get(self._id("assessment", execution))
            if existing:
                report = self._read_assessment(existing, execution)
                self._attach(execution["id"], {"generatedArtifactIds": [existing["id"]]})
                return self._proposal_result(report["summary"], execution, existing["id"])
        except (ValueError, KeyError, TypeError) as error:
            return TaskExecutionResult.failure(FailureClass.CONFIGURATION, str(error))
        result = AnalyzeIssueTaskHandler.execute(self, task, execution)
        if not result.succeeded and result.failure_class is FailureClass.EVALUATION:
            saved = self._runtime_store.get(execution["id"])
            ids = saved.get("agentInvocationIds", ())
            invocation = self._runtime_store.get(ids[-1]) if ids else None
            if invocation and invocation.get("failure", {}).get("class") == "EVALUATION":
                report = self._diagnose(invocation.get("output"))
                if not report["proposalValid"]:
                    payload = {"contract": "ownership-repair/v1", "requestDigest": self.request["requestDigest"],
                        "workflowExecutionId": self.workflow["id"], "taskExecutionId": execution["id"],
                        "repositoryRevision": self.workflow["repositoryRevision"], "invocationId": invocation["id"],
                        "rawProposal": invocation.get("output"), "summary": report}
                    Draft202012Validator(assessment_schema()).validate(payload)
                    metadata = {**self._metadata(saved), "interpretationSummary": report}
                    artifact = self._artifact_store.publish(metadata, payload)
                    self._attach(execution["id"], {"generatedArtifactIds": [artifact["id"]]})
                    return self._proposal_result(report, saved, artifact["id"])
        return result

    def _diagnose(self, proposal):
        if not Draft202012Validator(self.task.data["spec"]["outputs"]).is_valid(proposal):
            return summary("ANALYSIS", [finding("INVALID_SCHEMA", "/")])
        try:
            for requirement in proposal["evaluatorRequirements"]:
                source_line(self.event, requirement["source"])
                if requirement["requirementId"] == PATH_REQUIREMENT:
                    scope_binding(requirement, self.event, self.workflow["repositoryRevision"])
        except (ValueError, KeyError, TypeError):
            return summary("ANALYSIS", [finding("PROVENANCE_DENIED", "/evaluatorRequirements", disposition="BLOCK")])
        errors = AnalyzeIssueTaskHandler._invocation_output_errors(self, {}, {
            "repositoryRevision": self.workflow["repositoryRevision"],
            "elements": [{"type": "event", "content": self.event}]}, proposal)
        if errors:
            code = errors[0].split(":", 1)[0]
            blocked = code in {"INVALID_SOURCE_BINDING", "INVALID_SCOPE_BINDING", "UNREQUESTED_CHECK",
                               "UNSUPPORTED_SCOPE", "AMBIGUOUS_SOURCE"}
            diagnostic = finding("PROVENANCE_DENIED" if blocked else "UNOWNED_CRITERION", "/",
                reference=code if code in {"CONFLICTING_OWNERSHIP", "DUPLICATE_CRITERION", "DUPLICATE_BINDING",
                    "UNOWNED_OR_UNKNOWN_CRITERION", "INVALID_DOCUMENT_SCOPE"} else None,
                disposition="BLOCK" if blocked else "REPAIR")
            if code == "CONFLICTING_OWNERSHIP":
                diagnostic["explanation"] = "A criterion appears in multiple ownership partitions. Correct its bindings without removing the criterion or its source-backed restrictions."
            return summary("ANALYSIS", [diagnostic])
        if any(not preserves(prior, proposal, self.event, self.workflow["repositoryRevision"])
               for prior in self.repair_obligations):
            return summary("ANALYSIS", [finding("UNOWNED_CRITERION", "/acceptanceCriteria")])
        return summary("ANALYSIS", [])

    def _invocation_output_errors(self, execution, package, proposal):
        return [f["code"] for f in self._diagnose(proposal)["findings"]]

    def _context_arguments(self, execution, workflow):
        return self._repair_arguments(execution)

    def _publish_output(self, metadata, proposal):
        # Successful consumers still receive exactly one legacy ISSUE_ANALYSIS.
        return AnalyzeIssueTaskHandler._publish_output(self, metadata, proposal)

    def _read_assessment(self, metadata, producer):
        raw = self._artifact_store.get_content(metadata["id"])
        report = json.loads(raw)
        Draft202012Validator(assessment_schema()).validate(report)
        provenance = metadata.get("provenance", {})
        invocation = self._runtime_store.get(report["invocationId"])
        expected = {"workflowExecutionId": self.workflow["id"], "taskExecutionId": producer["id"],
                    "repositoryRevision": self.workflow["repositoryRevision"]}
        if (metadata.get("artifactType") != "EVALUATION_REPORT" or content_digest(raw) != metadata["contentAddress"]
                or metadata["id"] != self._id("assessment", producer)
                or metadata["id"] not in producer.get("generatedArtifactIds", ())
                or metadata.get("traceId") != self.workflow["traceId"]
                or metadata.get("taskExecutionId") != producer["id"]
                or metadata.get("repositoryRevision") != self.workflow["repositoryRevision"]
                or provenance.get("actor") != self.artifact_actor
                or any(provenance.get(k) != v or report.get(k) != v for k, v in expected.items())
                or report["requestDigest"] != self.request["requestDigest"]
                or metadata.get("interpretationSummary") != report["summary"]
                or report["invocationId"] not in producer.get("agentInvocationIds", ())
                or not invocation or invocation.get("kind") != "AgentInvocation"
                or invocation.get("taskExecutionId") != producer["id"]
                or invocation.get("traceId") != self.workflow["traceId"]
                or invocation.get("status") != "FAILED"
                or invocation.get("failure", {}).get("class") != "EVALUATION"
                or invocation.get("output") != report["rawProposal"]):
            raise AnalyzeIssueContractError("REPAIR_ASSESSMENT_BINDING_MISMATCH")
        return report
