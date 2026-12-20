"""Opt-in v2 handlers; interpretation evidence never grants or verifies effects."""
from __future__ import annotations

from copy import deepcopy
import json

from aep.analyze_issue import AnalyzeIssueTaskHandler, AnalyzeIssueContractError
from aep.context_builder import ContextBuilderError, _json_copy
from aep.intent_contracts import AUTHORITATIVE_TYPES, ContractAuthority, IntentContracts, IntentContractError, content_digest, validate_payload
from aep.intent_interpretation import MODE, VERSION, analyze, freeze, request_sources, schema, summary, finding, validate_plan
from aep.intent_planning import _StagedArtifacts, artifact_reference
from aep.resource_loader import ResourceRef
from aep.task_dag import resolve_task_dag
from aep.task_execution import FailureClass
from aep.workflow_scheduler import TaskExecutionResult
from aep import proposal_repair
from aep.verification_capabilities import VerificationCapabilities, VerificationIdentity, resolution_summary
from jsonschema import Draft202012Validator
from aep.agent_resolver import AgentToolDeniedError


class IntentInterpretationTaskHandler(AnalyzeIssueTaskHandler):
    execution_contract = MODE

    def __init__(self, owner):
        self.__dict__.update(owner.__dict__)
        for name in ("task_name", "task_label", "invocation_label", "artifact_actor"):
            setattr(self, name, getattr(owner, name))
        self.runtime_id_namespace = "intent-v2-" + self.task_name
        self.artifact_type = "EVALUATION_REPORT"

    def _id(self, role, execution):
        return "generatedartifact-" + content_digest({"mode": MODE, "task": execution["id"], "role": role})[7:31]

    def execute(self, task, task_execution):
        try:
            self.task = task
            self.workflow, self.event = self._validate_inputs(task, task_execution)
            self.request = request_sources(self.event)
            self.config = _json_copy(task.data["spec"]["intentPlanning"])
            workflow_resource = self._resources.get(ResourceRef.from_mapping(dict(self.workflow["workflowRef"])))
            self.repair_config = proposal_repair.configuration(task, workflow_resource)
            self.capabilities = VerificationCapabilities(self._resources, task, workflow_resource)
            self.repair_parent = None
            self.repair_obligations = []
            self.repair_model_ref = None
            self.repair_feedback = None
            self.contracts = IntentContracts(self._artifact_store, ContractAuthority(
                workflow_execution_id=self.workflow["id"], repository_revision=self.workflow["repositoryRevision"],
                event_id=self.workflow["eventId"], request_digest=self.request["requestDigest"],
                issuers={kind: frozenset({"analyze-issue-task-handler", "build-implementation-plan-task-handler"})
                         for kind in AUTHORITATIVE_TYPES}, interpretation_constraints=self.config["constraints"],
                interpretation_sources=tuple(self.request["sources"])))
            existing = self._artifact_store.get(self._id("assessment", task_execution))
            if existing:
                report = self._read_assessment(existing, task_execution)
                self._attach(task_execution["id"], {"generatedArtifactIds": [m["id"] for m in self._artifact_store.list_by_task_execution(task_execution["id"])]})
                if self.repair_config is None and "verification" not in task.data["spec"]:
                    return TaskExecutionResult.success() if report["summary"]["proposalValid"] else TaskExecutionResult.failure(
                        FailureClass.EVALUATION, report["summary"]["routing"])
                return self._proposal_result(report["summary"], task_execution, existing["id"])
        except ContextBuilderError as error:
            return TaskExecutionResult.failure(FailureClass.CONFIGURATION, str(error), details=getattr(error, "metadata", None))
        except (ValueError, KeyError, TypeError) as error:
            return TaskExecutionResult.failure(FailureClass.CONFIGURATION, str(error))
        result = super().execute(task, task_execution)
        if not result.succeeded and result.failure_class == FailureClass.EVALUATION:
            # Structural failures skip the semantic callback. Preserve their
            # original JSON response and findings too, without a trusted intent.
            execution = self._runtime_store.get(task_execution["id"])
            invocations = execution.get("agentInvocationIds", ())
            if invocations:
                invocation = self._runtime_store.get(invocations[-1])
                if invocation.get("failure", {}).get("class") == "EVALUATION":
                    proposal = invocation.get("output")
                    try:
                        report = self._diagnose(proposal)
                    except (ValueError, KeyError, TypeError):
                        report = summary(self.phase, [finding("PROVENANCE_DENIED", "/", disposition="BLOCK")])
                    saved = self._save_assessment(self._metadata(execution), proposal, report, invocation["id"])
                    if self.repair_config is None and "verification" not in task.data["spec"]:
                        return result
                    return self._proposal_result(report, execution, saved["id"])
        return result

    def _proposal_result(self, report, execution, assessment_id):
        if report["proposalValid"]:
            return TaskExecutionResult.success()
        if report["routing"] != "REPAIR_REQUIRED":
            return TaskExecutionResult.failure(FailureClass.POLICY if report["routing"] == "BLOCKED"
                else FailureClass.EVALUATION, report["routing"])
        records = self._runtime_store.list_by_workflow_execution(self.workflow["id"])
        reason = proposal_repair.allowance(self.repair_config, records, execution)
        if reason:
            return TaskExecutionResult.failure(FailureClass.EVALUATION, reason, details={"code": reason, "assessmentId": assessment_id})
        return TaskExecutionResult.failure(FailureClass.RECOVERABLE, "Proposal requires bounded correction.",
            details={"code": proposal_repair.CODE, "assessmentId": assessment_id,
                     "configurationDigest": self.repair_config["digest"]})

    def _repair_arguments(self, execution):
        arguments = {}
        if "verification" in self.task.data["spec"]:
            arguments["verification_capabilities"] = self.capabilities.describe()
        parent_id = execution.get("provenance", {}).get("parentId")
        parent = self._runtime_store.get(parent_id) if parent_id else None
        repair_parents = []
        ancestor, seen = parent, {execution["id"]}
        if self.repair_config is not None:
            while ancestor and ancestor.get("kind") == "TaskExecution":
                if (ancestor["id"] in seen or ancestor["taskRef"] != execution["taskRef"]
                        or ancestor["workflowExecutionId"] != execution["workflowExecutionId"]):
                    raise AnalyzeIssueContractError("REPAIR_LINEAGE_INVALID")
                seen.add(ancestor["id"])
                if ancestor.get("status") not in {"FAILED", "CANCELLED"}:
                    break
                if ancestor.get("status") == "FAILED" and ancestor.get("failure", {}).get("class") != "RECOVERABLE":
                    raise AnalyzeIssueContractError("REPAIR_PARENT_DENIED")
                if proposal_repair.is_repair(ancestor):
                    repair_parents.append(ancestor)
                previous_id = ancestor.get("provenance", {}).get("parentId")
                ancestor = self._runtime_store.get(previous_id) if previous_id else None
        elif parent and proposal_repair.is_repair(parent):
            raise AnalyzeIssueContractError("REPAIR_DISABLED")
        if repair_parents:
            parent = repair_parents[0]
            if self.repair_config is None:
                raise AnalyzeIssueContractError("REPAIR_DISABLED")
            records = self._runtime_store.list_by_workflow_execution(self.workflow["id"])
            if (proposal_repair.repair_count(records, execution["taskRef"]) > self.repair_config["stage"]["maxRepairs"]
                    or proposal_repair.repair_count(records) > self.repair_config["aggregate"]["maxRepairs"]):
                raise AnalyzeIssueContractError("REPAIRS_EXHAUSTED")
            metadata = self._artifact_store.get(parent["failure"]["details"]["assessmentId"])
            if metadata is None:
                raise AnalyzeIssueContractError("REPAIR_ASSESSMENT_MISSING")
            report = self._read_assessment(metadata, parent)
            if report["summary"]["routing"] != "REPAIR_REQUIRED":
                raise AnalyzeIssueContractError("REPAIR_DISPOSITION_DENIED")
            self.repair_parent = report["rawProposal"]
            if len(repair_parents) > self.repair_config["stage"]["maxRepairs"]:
                raise AnalyzeIssueContractError("REPAIR_LINEAGE_INVALID")
            for ancestor in repair_parents:
                details = ancestor["failure"]["details"]
                if (ancestor["taskRef"] != execution["taskRef"]
                        or ancestor["workflowExecutionId"] != execution["workflowExecutionId"]
                        or details.get("configurationDigest") != self.repair_config["digest"]):
                    raise AnalyzeIssueContractError("REPAIR_LINEAGE_INVALID")
                assessment = self._artifact_store.get(details["assessmentId"])
                if assessment is None:
                    raise AnalyzeIssueContractError("REPAIR_ASSESSMENT_MISSING")
                historical = self._read_assessment(assessment, ancestor)
                if historical["summary"]["routing"] != "REPAIR_REQUIRED":
                    raise AnalyzeIssueContractError("REPAIR_DISPOSITION_DENIED")
                self.repair_obligations.append(historical["rawProposal"])
            resolved = self._runtime_store.get(parent.get("resolvedAgentId"))
            if not resolved:
                raise AnalyzeIssueContractError("REPAIR_RESOLVED_AGENT_MISSING")
            self.repair_model_ref = resolved["modelRef"]
            try:
                self.capabilities.authorize("proposal-repair", {"phase": self.phase, "requestDigest": self.request["requestDigest"]})
            except IntentContractError as error:
                raise AgentToolDeniedError(error.code) from None
            arguments["proposal_feedback"] = proposal_repair.feedback(report=report, metadata=metadata,
                parent=parent, execution=execution, configuration_digest=self.repair_config["digest"],
                max_bytes=self.repair_config["stage"]["maxFeedbackBytes"], capabilities=self.capabilities.describe(),
                prior_proposals=self.repair_obligations)
            self.repair_feedback = arguments["proposal_feedback"]
        return arguments

    @property
    def phase(self):
        return "ANALYSIS" if self.task_name == "analyze-issue" else "PLANNING"

    def _validate_inputs(self, task, execution):
        workflow, event = super()._validate_inputs(task, execution)
        spec = task.data["spec"]
        if spec.get("executionContract") != MODE or self.task_name not in {"analyze-issue", "build-implementation-plan"}:
            raise AnalyzeIssueContractError("unsupported execution contract")
        pinned = self._resources.get(ResourceRef.from_mapping(dict(workflow["workflowRef"])))
        if pinned is None or resolve_task_dag(pinned, self._resources).get_node(task.ref) is None:
            raise AnalyzeIssueContractError("intent v2 Task requires its pinned Workflow")
        if (execution.get("traceId") != workflow["traceId"] or execution.get("provenance", {}).get("repositoryRevision") != workflow["repositoryRevision"]
                or not event or event.get("id") != workflow.get("eventId")):
            raise AnalyzeIssueContractError("intent v2 execution/Event ownership mismatch")
        name = "analysisProposal" if self.phase == "ANALYSIS" else "planProposal"
        if spec.get("outputs") != schema(name):
            raise AnalyzeIssueContractError("intent v2 requires its exact versioned output schema")
        required = {"intent-request"} if self.phase == "ANALYSIS" else {"intent-request", "intent-grounding", "prior-artifacts"}
        if not required.issubset(spec.get("requiredContext", [])) or "intentPlanning" not in spec:
            raise AnalyzeIssueContractError("intent v2 requires declared request/grounding configuration")
        return workflow, event

    def _metadata(self, execution):
        return {"apiVersion": "aep.dev/v1alpha1", "kind": "GeneratedArtifact", "id": self._id("assessment", execution),
            "traceId": execution["traceId"], "createdAt": self._timestamp(), "updatedAt": self._timestamp(),
            "taskExecutionId": execution["id"], "artifactType": "EVALUATION_REPORT", "repositoryRevision": self.workflow["repositoryRevision"],
            "mediaType": "application/json", "evaluationResultIds": list(execution.get("evaluationResultIds", ())),
            "provenance": {"actor": self.artifact_actor, "workflowExecutionId": self.workflow["id"],
                "taskExecutionId": execution["id"], "repositoryRevision": self.workflow["repositoryRevision"],
                "resourceRefs": [{"kind": "Task", "name": self.task.name, "version": self.task.version}]}}

    def _read_assessment(self, metadata, producer):
        provenance = metadata.get("provenance", {})
        if (metadata.get("artifactType") != "EVALUATION_REPORT" or metadata.get("taskExecutionId") != producer["id"]
                or metadata.get("traceId") != self.workflow["traceId"] or provenance.get("actor") not in {
                    "analyze-issue-task-handler", "build-implementation-plan-task-handler"}
                or provenance.get("workflowExecutionId") != self.workflow["id"] or provenance.get("taskExecutionId") != producer["id"]
                or provenance.get("repositoryRevision") != self.workflow["repositoryRevision"]
                or metadata.get("repositoryRevision") != self.workflow["repositoryRevision"]):
            raise AnalyzeIssueContractError("interpretation assessment ownership mismatch")
        raw = self._artifact_store.get_content(metadata["id"])
        report = json.loads(raw)
        if content_digest(raw) != metadata["contentAddress"] or not Draft202012Validator(schema("assessment")).is_valid(report):
            raise AnalyzeIssueContractError("interpretation assessment is malformed or stale")
        if (report["requestDigest"] != self.request["requestDigest"] or report["workflowExecutionId"] != self.workflow["id"]
                or report["taskExecutionId"] != producer["id"] or report["repositoryRevision"] != self.workflow["repositoryRevision"]
                or metadata.get("interpretationSummary") != report["summary"] or report["invocationId"] not in producer.get("agentInvocationIds", ())):
            raise AnalyzeIssueContractError("interpretation assessment binding mismatch")
        if "verificationResolution" in report:
            if metadata.get("verificationSummary") != resolution_summary(report["verificationResolution"]):
                raise AnalyzeIssueContractError("CAPABILITY_CONFIGURATION_MISMATCH")
            if report.get("plan"):
                intent = self.contracts.read(report["intent"])
                if report["verificationResolution"] != self._resolve_verification(report["rawProposal"], intent):
                    raise AnalyzeIssueContractError("CAPABILITY_CONFIGURATION_MISMATCH")
        expected_phase = "ANALYSIS" if producer.get("taskRef", {}).get("name") == "analyze-issue" else "PLANNING"
        if report["summary"]["phase"] != expected_phase:
            raise AnalyzeIssueContractError("interpretation assessment phase mismatch")
        invocation = self._runtime_store.get(report["invocationId"])
        if (not invocation or invocation.get("kind") != "AgentInvocation" or invocation.get("taskExecutionId") != producer["id"]
                or invocation.get("traceId") != producer["traceId"] or invocation.get("output") != report["rawProposal"]):
            raise AnalyzeIssueContractError("interpretation assessment invocation mismatch")
        if report["summary"]["proposalValid"]:
            if invocation.get("status") != "SUCCEEDED" or not report["intent"] or expected_phase == "PLANNING" and not report["plan"]:
                raise AnalyzeIssueContractError("interpretation assessment cannot certify a failed invocation")
            if expected_phase == "ANALYSIS" and (report["plan"] or report["context"]):
                raise AnalyzeIssueContractError("analysis assessment cannot publish planning evidence")
        elif any(report[name] for name in ("intent", "context", "plan")):
            raise AnalyzeIssueContractError("invalid proposal has authorizing evidence references")
        if report["summary"]["proposalValid"]:
            evaluations = metadata.get("evaluationResultIds", ())
            if len(evaluations) != 1 or evaluations[0] not in producer.get("evaluationResultIds", ()):
                raise AnalyzeIssueContractError("interpretation assessment lacks producer Evaluation evidence")
            evaluation = self._runtime_store.get(evaluations[0])
            if (not evaluation or evaluation.get("outcome") != "PASS" or evaluation.get("status") != "SUCCEEDED"
                    or evaluation.get("taskExecutionId") != producer["id"] or evaluation.get("traceId") != producer["traceId"]
                    or evaluation.get("provenance", {}).get("workflowExecutionId") != self.workflow["id"]
                    or evaluation.get("provenance", {}).get("repositoryRevision") != self.workflow["repositoryRevision"]
                    or evaluation.get("target") != {"type": "AgentInvocation", "id": report["invocationId"]}):
                raise AnalyzeIssueContractError("interpretation assessment Evaluation binding mismatch")
        for name in ("intent", "context", "plan"):
            if report[name]:
                payload = self.contracts.read(report[name])
                if name != "intent" and payload["intent"] != report["intent"]:
                    raise AnalyzeIssueContractError("interpretation assessment intent reference mismatch")
                if name == "plan" and payload["context"] != report["context"]:
                    raise AnalyzeIssueContractError("interpretation assessment context reference mismatch")
                if name != "intent" or report["summary"]["phase"] == "ANALYSIS":
                    if (report[name]["artifactId"] not in producer.get("generatedArtifactIds", ())
                            or payload["taskExecutionId"] != producer["id"]):
                        raise AnalyzeIssueContractError("interpretation assessment artifact producer mismatch")
                if name == "intent" and report["summary"]["phase"] == "ANALYSIS" and payload["assessment"] != report["summary"]:
                    raise AnalyzeIssueContractError("interpretation assessment differs from the frozen manifest")
                if name == "intent" and expected_phase == "ANALYSIS":
                    expected = freeze(report["rawProposal"], self.request, workflow_id=self.workflow["id"], task_id=producer["id"],
                        revision=self.workflow["repositoryRevision"], event_id=self.workflow["eventId"], platform_constraints=self.config["constraints"])
                    if payload != expected:
                        raise AnalyzeIssueContractError("interpretation manifest differs from its accepted extraction")
                if name == "plan" and payload["proposal"] != report["rawProposal"]:
                    raise AnalyzeIssueContractError("outcome plan differs from its accepted proposal")
        return report

    def _context_arguments(self, execution, workflow):
        if self.phase == "ANALYSIS":
            return self._repair_arguments(execution)
        deps = execution.get("dependencyTaskExecutionIds", ())
        if len(deps) != 1:
            raise AnalyzeIssueContractError("intent v2 planner requires one analysis dependency")
        producer = self._runtime_store.get(deps[0])
        if (not producer or producer.get("status") != "SUCCEEDED" or producer.get("workflowExecutionId") != workflow["id"]
                or producer.get("traceId") != workflow["traceId"] or producer.get("taskRef", {}).get("name") != "analyze-issue"):
            raise AnalyzeIssueContractError("intent v2 analysis dependency ownership/status mismatch")
        resource = self._resources.get(ResourceRef.from_mapping(dict(producer["taskRef"])))
        if (resource is None or resource.data["spec"].get("executionContract") != MODE
                or resource.data["spec"]["intentPlanning"]["constraints"] != self.config["constraints"]):
            raise AnalyzeIssueContractError("intent v2 cannot mix versions or restriction configuration")
        records = [m for m in self._artifact_store.list_by_task_execution(producer["id"])
                   if m.get("artifactType") == "EVALUATION_REPORT" and m["id"] in producer.get("generatedArtifactIds", ())]
        if len(records) != 1:
            raise AnalyzeIssueContractError("intent v2 analysis assessment missing or ambiguous")
        self.prior = self._read_assessment(records[0], producer)
        if not self.prior["summary"]["proposalValid"] or not self.prior["intent"]:
            raise AnalyzeIssueContractError("intent v2 planner requires a valid frozen identity manifest")
        self.intent = self.contracts.read(self.prior["intent"])
        targets = [t for r in self.intent["requirements"] for t in r["targets"]]
        return {"prior_task_execution_ids": tuple(deps), "intent_target_requests": targets,
                **self._repair_arguments(execution)}

    def _invocation_schema(self, base, execution, package):
        return schema("planProposal", self.intent) if self.phase == "PLANNING" else base

    def _validate_resolved_contract(self, agent, output_schema):
        super()._validate_resolved_contract(agent, output_schema)
        if self.repair_model_ref is not None and agent["modelRef"] != self.repair_model_ref:
            raise AnalyzeIssueContractError("REPAIR_MODEL_IDENTITY_MISMATCH")

    def _diagnose(self, proposal):
        if self.phase != "ANALYSIS":
            report = validate_plan(proposal, self.intent)
            if report["proposalValid"] and "verification" in self.task.data["spec"]:
                try:
                    resolution = self._resolve_verification(proposal, self.intent)
                except IntentContractError as error:
                    return summary(self.phase, [finding("POLICY_DENIED" if error.code == "POLICY_DENIED"
                        else "INVALID_SCHEMA" if error.code == "ASSERTION_SCHEMA_INVALID" else "PROVENANCE_DENIED", "/coverage")])
                if any(b["reason"] != "CAPABILITY_RESOLVED" for b in resolution["bindings"]):
                    report = summary(self.phase, [*report["findings"], finding("UNSUPPORTED_VERIFICATION", "/coverage", disposition="REVIEW")])
            return report
        report = analyze(proposal, self.request)
        if report["proposalValid"] and any(not proposal_repair.preserve_obligations(prior, proposal, self.request) for prior in self.repair_obligations):
            return summary(self.phase, [finding("UNOWNED_CRITERION", "/sourceCoverage")])
        if report["proposalValid"]:
            targets = {content_digest(t) for r in proposal["requirements"] for t in r["targets"]}
            if len(targets) > self.config["maxTargets"]:
                return summary(self.phase, [*report["findings"], finding("PROPOSAL_LIMIT_EXCEEDED", "/requirements/targets")])
        return report

    def _resolve_verification(self, proposal, intent):
        obligations = {item["id"]: item for field in ("requirements", "constraints") for item in intent[field]}
        identity = VerificationIdentity(content_digest(intent), None, None)
        bindings = []
        for record in proposal["coverage"]:
            item = obligations[record["obligationId"]]
            family = {"PATH_SET": "CHANGED_PATHS", "OPERATIONS": "CHANGED_OPERATIONS"}.get(item.get("kind"),
                "TEXT_PRESENT" if item.get("literal", {}).get("mode") == "EXACT_BYTES" else "SEMANTIC_ASSESSMENT")
            bindings.append(self.capabilities.resolve(obligations=obligations,
                proposal={"obligationId": record["obligationId"], "family": family,
                          "verifier": record["verificationStrategy"] if record["verificationStrategy"] in self.capabilities.entries else None,
                          "assertion": item}, identity=identity))
        return {"phase": "PRE_CANDIDATE", "configurationDigest": self.capabilities.configuration_digest, "bindings": bindings}

    def _invocation_output_errors(self, execution, package, proposal):
        report = self._diagnose(proposal)
        return [f["code"] for f in report["findings"] if f["disposition"] in {"REPAIR", "BLOCK"}]

    def _base(self, kind, execution):
        return {"schemaVersion": VERSION, "contractType": kind, "workflowExecutionId": self.workflow["id"],
                "taskExecutionId": execution["id"], "repositoryRevision": self.workflow["repositoryRevision"]}

    def _save_assessment(self, metadata, proposal, report, invocation_id, *, intent=None, context=None, plan=None, stage=None):
        payload = {**self._base("INTERPRETATION_ASSESSMENT", {"id": metadata["taskExecutionId"]}),
            "requestDigest": self.request["requestDigest"], "summary": report, "rawProposal": proposal,
            "intent": intent, "context": context, "plan": plan, "invocationId": invocation_id}
        if self.phase == "PLANNING" and report["proposalValid"] and "verification" in self.task.data["spec"]:
            payload["verificationResolution"] = self._resolve_verification(proposal, self.intent)
        Draft202012Validator(schema("assessment")).validate(payload)
        meta = {**metadata, "id": self._id("assessment", {"id": metadata["taskExecutionId"]}),
                "artifactType": "EVALUATION_REPORT", "interpretationSummary": report}
        if "verificationResolution" in payload:
            meta["verificationSummary"] = resolution_summary(payload["verificationResolution"])
        saved = (stage or self._artifact_store).publish(meta, payload)
        if stage is None:
            self._attach(metadata["taskExecutionId"], {"generatedArtifactIds": [saved["id"]]})
        if self.repair_feedback is not None:
            self._attach(metadata["taskExecutionId"], {"proposalRepairResult": {
                "parentTaskExecutionId": self.repair_feedback["parentTaskExecutionId"],
                "parentAssessmentId": self.repair_feedback["assessmentId"],
                "configurationDigest": self.repair_config["digest"],
                "priorFindingCodes": sorted({f["code"] for f in self.repair_feedback["findings"]}),
                "findingCodes": sorted({f["code"] for f in report["findings"]}),
                "coverageChanges": proposal_repair.coverage_changes(self.repair_parent, proposal, {s["id"] for s in self.request["sources"]}),
                "routing": report["routing"]}})
        return saved

    def _publish_output(self, metadata, proposal):
        execution = self._runtime_store.get(metadata["taskExecutionId"])
        report = self._diagnose(proposal)
        if not report["proposalValid"]:
            raise AnalyzeIssueContractError("invalid proposal cannot publish trusted interpretation evidence")
        stage = _StagedArtifacts(self._artifact_store)
        contracts = IntentContracts(stage, self.contracts.authority)
        ids = []
        def publish(role, payload):
            validate_payload(payload)
            meta = {**metadata, "id": self._id(role, execution), "artifactType": payload["contractType"]}
            saved = contracts.publish(meta, payload)
            ids.append(saved["id"])
            return artifact_reference(saved, payload)
        context_ref = plan_ref = None
        if self.phase == "ANALYSIS":
            intent = freeze(proposal, self.request, workflow_id=self.workflow["id"], task_id=execution["id"],
                revision=self.workflow["repositoryRevision"], event_id=self.workflow["eventId"], platform_constraints=self.config["constraints"])
            intent_ref = publish("intent", intent)
            report = intent["assessment"]
        else:
            intent_ref = self.prior["intent"]
            package = self._runtime_store.get(execution["contextPackageId"])
            groundings = [e["content"]["intentGrounding"] for e in package["elements"] if "intentGrounding" in e.get("content", {})]
            if len(groundings) != 1:
                raise AnalyzeIssueContractError("intent v2 requires one trusted grounding snapshot")
            ground = groundings[0]
            if ground["targets"]:
                context_ref = publish("grounding", {**self._base("GROUNDED_CONTEXT", execution), "intent": intent_ref,
                    "snapshotDigest": ground["snapshotDigest"], "targets": ground["targets"],
                    "relevance": [{"groundingId": t["id"], "reason": "Exact target proposal resolved by Context Builder.",
                        "relationship": "EXACT", "confidence": "DETERMINISTIC"} for t in ground["targets"]], "omissions": ground["omissions"]})
            if ground["omissions"]:
                report = summary(self.phase, [*report["findings"], finding("AMBIGUOUS_INTENT", "/grounding", disposition="REVIEW")])
            if self.prior["summary"]["routing"] == "REVIEW_REQUIRED":
                report = summary(self.phase, [*report["findings"], finding("AMBIGUOUS_INTENT", "/intent", disposition="REVIEW")])
            plan_ref = publish("plan", {**self._base("OUTCOME_PLAN", execution), "intent": intent_ref, "context": context_ref, "proposal": proposal})
        saved = self._save_assessment(metadata, proposal, report, execution["agentInvocationIds"][-1],
            intent=intent_ref, context=context_ref, plan=plan_ref, stage=stage)
        ids.append(saved["id"])
        stage.commit(ids)
        self._attach(execution["id"], {"generatedArtifactIds": ids})
        return saved
