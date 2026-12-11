"""Versioned analysis/planning route. Produces proposals and evidence, never grants."""

from __future__ import annotations

from copy import deepcopy
from functools import cache
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator

from aep.analyze_issue import AnalyzeIssueContractError, AnalyzeIssueTaskHandler
from aep.intent_contracts import (
    AUTHORITATIVE_TYPES, ContractAuthority, IntentContracts, IntentContractError,
    canonical_bytes, content_digest,
    validate_payload,
)
from aep.intent_grounding import request_sources, target_id
from aep.context_builder import ContextBuilderError, _json_copy
from aep.generated_artifact_store import GeneratedArtifactStore, InMemoryGeneratedArtifactStore
from aep.resource_loader import ResourceRef
from aep.task_dag import resolve_task_dag
from aep.task_execution import FailureClass
from aep.workflow_scheduler import TaskExecutionResult


MODE = "intent-grounded/v1"
PAIRED_MODE = "intent-grounded/v2"
MODES = {MODE: "v1", PAIRED_MODE: "v2"}
STRUCTURAL_CONDITIONS = {"FILE_EXISTS": "FILE", "FILE_ABSENT": "ABSENT_FILE",
    "MARKDOWN_SECTION_EXISTS": "MARKDOWN_SECTION", "DEFINITION_EXISTS": "DEFINITION"}


@cache
def proposal_schema(name, mode=MODE):
    version = MODES[mode]
    definitions = json.loads((Path(__file__).parents[2] /
        f"schemas/runtime/intent-planning/{version}/definitions.schema.json").read_text(encoding="utf-8"))
    selected = {}
    def visit(value):
        if isinstance(value, dict):
            reference = value.get("$ref", "")
            if reference.startswith("#/$defs/"):
                key = reference.removeprefix("#/$defs/")
                if key not in selected:
                    selected[key] = definitions["$defs"][key]
                    visit(selected[key])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit({"$ref": "#/$defs/" + name})
    root = selected.pop(name)
    return {"$defs": selected, **root}


def _check(name, payload, mode=MODE):
    if not Draft202012Validator(proposal_schema(name, mode)).is_valid(payload):
        raise IntentContractError("INVALID_" + name.upper())


def artifact_reference(metadata, payload):
    return {"artifactId": metadata["id"], "contentDigest": content_digest(payload),
        "contractType": payload["contractType"], "schemaVersion": payload["schemaVersion"]}


def _text_polarities(quote, value):
    """Recognize bounded, explicitly delimited text commands, not general prose."""
    literal = r"`" + re.escape(value) + r"`"
    polarities = set()
    commands = re.finditer(
        r"\b(?:(do not|must not|shall not|should not|never)\s+)?"
        r"(remove|delete|exclude|omit|add|include|show|contain|display|insert|retain|keep)\s+"
        r"(?:(?:the\s+)?(?:exact(?:ly)?|literal|verbatim)\s+)?" + literal, quote, re.I)
    for match in commands:
        negative, verb = match[1], match[2].lower()
        absent = verb in {"remove", "delete", "exclude", "omit"}
        if negative and absent:
            # "Do not remove" does not itself require that text already exists.
            continue
        polarities.add("ABSENCE" if absent or negative else "PRESENCE")
    for match in re.finditer(r"\breplace\s+`([^`]+)`\s+with\s+`([^`]+)`", quote, re.I):
        if value == match[1]:
            polarities.add("ABSENCE")
        if value == match[2]:
            polarities.add("PRESENCE")
    return polarities


class IntentPlanningTaskHandler(AnalyzeIssueTaskHandler):
    execution_contract = MODE

    def __init__(self, owner):
        # Reuse the existing admission/invocation/evaluation pipeline and its
        # injected boundaries; legacy analysis/planning hooks are not inherited.
        self.__dict__.update(owner.__dict__)
        for name in ("task_name", "task_label", "invocation_label", "artifact_actor"):
            setattr(self, name, getattr(owner, name))
        self.runtime_id_namespace = "intent-v1-" + self.task_name
        self.artifact_type = "INTENT_CONTRACT" if self.task_name == "analyze-issue" else "OUTCOME_PLAN"

    def execute(self, task, task_execution):
        try:
            self.task = task
            self.mode = task.data["spec"].get("executionContract")
            if self.mode not in MODES:
                raise AnalyzeIssueContractError("unsupported execution contract")
            self.execution_contract = self.mode
            self.runtime_id_namespace = f"intent-{MODES[self.mode]}-{self.task_name}"
            self.workflow, self.event = self._validate_inputs(task, task_execution)
            self.request = request_sources(self.event)
            self.config = task.data["spec"]["intentPlanning"]
            self.limits = {**self.config["attemptLimits"],
                "configurationRefs": [dict(kind="Task", name=task.name, version=task.version)],
                "budgetLedgerId": "budget-" + self.workflow["id"]}
            self.contracts = IntentContracts(self._artifact_store, ContractAuthority(
                workflow_execution_id=self.workflow["id"], repository_revision=self.workflow["repositoryRevision"],
                event_id=self.workflow["eventId"], request_digest=self.request["requestDigest"],
                issuers={kind: frozenset({"analyze-issue-task-handler", "build-implementation-plan-task-handler"})
                         for kind in AUTHORITATIVE_TYPES}, followup_limits=self.limits))
            existing = self._artifact_store.get(self._id("assessment", task_execution))
            if existing is not None:
                report = self._read_assessment(existing, task_execution)
                if report["intent"]:
                    self.contracts.read(report["intent"])
                if report["context"]:
                    self.contracts.read(report["context"])
                if report["plan"]:
                    self.contracts.read(report["plan"])
                ids = [item["id"] for item in self._artifact_store.list_by_task_execution(task_execution["id"])]
                self._attach(task_execution["id"], {"generatedArtifactIds": ids})
                return TaskExecutionResult.success()
        except ContextBuilderError as error:
            return TaskExecutionResult.failure(
                FailureClass.CONFIGURATION, str(error), details=getattr(error, "metadata", None))
        except (ValueError, KeyError, TypeError) as error:
            return TaskExecutionResult.failure(FailureClass.CONFIGURATION, str(error))
        return super().execute(task, task_execution)

    def _validate_inputs(self, task, task_execution):
        workflow, event = super()._validate_inputs(task, task_execution)
        spec = task.data["spec"]
        if spec.get("executionContract") != self.mode or self.task_name not in {"analyze-issue", "build-implementation-plan"}:
            raise AnalyzeIssueContractError("unsupported execution contract")
        wf = self._resources.get(ResourceRef.from_mapping(dict(workflow["workflowRef"])))
        if wf is None:
            raise AnalyzeIssueContractError("intent route requires the pinned Workflow")
        if resolve_task_dag(wf, self._resources).get_node(task.ref) is None:
            raise AnalyzeIssueContractError("intent Task is not in the pinned Workflow")
        if (task_execution.get("traceId") != workflow["traceId"] or
                task_execution.get("provenance", {}).get("repositoryRevision") != workflow["repositoryRevision"] or
                not event or event.get("id") != workflow.get("eventId")):
            raise AnalyzeIssueContractError("intent execution/Event ownership mismatch")
        expected = proposal_schema("analysisProposal" if self.task_name == "analyze-issue" else "planProposal", self.mode)
        if spec.get("outputs") != expected:
            raise AnalyzeIssueContractError("intent Task output schema must match its versioned proposal contract")
        required = {"intent-request"} if self.task_name == "analyze-issue" else {"intent-request", "intent-grounding", "prior-artifacts"}
        if not required.issubset(spec.get("requiredContext", [])) or "intentPlanning" not in spec:
            raise AnalyzeIssueContractError("intent route requires declared grounding/request configuration")
        return workflow, event

    def _context_arguments(self, task_execution, workflow):
        if self.task_name == "analyze-issue":
            return {}
        dependencies = task_execution.get("dependencyTaskExecutionIds", [])
        if len(dependencies) != 1:
            raise AnalyzeIssueContractError("intent planner requires one analysis dependency")
        producer = self._runtime_store.get(dependencies[0])
        if (not producer or producer.get("status") != "SUCCEEDED" or
                producer.get("workflowExecutionId") != workflow["id"] or producer.get("traceId") != workflow["traceId"] or
                producer.get("taskRef", {}).get("name") != "analyze-issue"):
            raise AnalyzeIssueContractError("intent analysis dependency ownership/status mismatch")
        resource = self._resources.get(ResourceRef.from_mapping(dict(producer["taskRef"])))
        if not resource or resource.data["spec"].get("executionContract") != self.mode:
            raise AnalyzeIssueContractError("intent planner cannot consume legacy analysis")
        reports = [m for m in self._artifact_store.list_by_task_execution(producer["id"])
                   if m.get("artifactType") == "EVALUATION_REPORT"]
        if len(reports) != 1 or reports[0]["id"] not in producer.get("generatedArtifactIds", []):
            raise AnalyzeIssueContractError("intent analysis assessment missing or unattached")
        self.prior = self._read_assessment(reports[0], producer)
        if self.prior["phase"] != "ANALYSIS" or not self.prior["intent"]:
            raise AnalyzeIssueContractError("intent analysis assessment has no usable intent")
        self.intent = self.contracts.read(self.prior["intent"])
        if resource.data["spec"]["intentPlanning"]["constraints"] != self.config["constraints"]:
            raise AnalyzeIssueContractError("intent route restriction configuration changed between Tasks")
        targets = [t for item in self.prior["requirements"] for t in item["targets"]]
        if self.mode == PAIRED_MODE:
            targets += [t for item in self.prior["interpretations"] for t in item["readOnlyTargets"]]
        return {"prior_task_execution_ids": (producer["id"],), "intent_target_requests": targets}

    def _read_assessment(self, metadata, producer):
        if (metadata.get("artifactType") != "EVALUATION_REPORT" or metadata.get("taskExecutionId") != producer["id"] or
                metadata.get("traceId") != self.workflow["traceId"] or
                metadata.get("repositoryRevision") != self.workflow["repositoryRevision"] or
                metadata.get("provenance", {}).get("workflowExecutionId") != self.workflow["id"] or
                metadata.get("provenance", {}).get("repositoryRevision") != self.workflow["repositoryRevision"] or
                metadata.get("provenance", {}).get("actor") not in {"analyze-issue-task-handler", "build-implementation-plan-task-handler"}):
            raise AnalyzeIssueContractError("planning assessment ownership mismatch")
        content = self._artifact_store.get_content(metadata["id"])
        if content_digest(content) != metadata["contentAddress"]:
            raise AnalyzeIssueContractError("planning assessment content digest mismatch")
        payload = json.loads(content)
        _check("assessment", payload, self.mode)
        if (payload["workflowExecutionId"] != self.workflow["id"] or payload["taskExecutionId"] != producer["id"] or
                payload["repositoryRevision"] != self.workflow["repositoryRevision"] or payload["sources"] != self.request["sources"]):
            raise AnalyzeIssueContractError("planning assessment request/revision mismatch")
        evaluations = metadata.get("evaluationResultIds", [])
        if len(evaluations) != 1 or evaluations[0] not in producer.get("evaluationResultIds", []):
            raise AnalyzeIssueContractError("planning assessment evaluation missing")
        evidence = self._runtime_store.get(evaluations[0])
        if (not evidence or evidence.get("status") != "SUCCEEDED" or evidence.get("outcome") != "PASS" or
                evidence.get("taskExecutionId") != producer["id"] or evidence.get("traceId") != self.workflow["traceId"] or
                evidence.get("provenance", {}).get("workflowExecutionId") != self.workflow["id"] or
                evidence.get("provenance", {}).get("repositoryRevision") != self.workflow["repositoryRevision"] or
                evidence.get("target", {}).get("type") != "AgentInvocation" or
                evidence.get("target", {}).get("id") not in producer.get("agentInvocationIds", [])):
            raise AnalyzeIssueContractError("planning assessment evaluation ownership mismatch")
        if payload["intent"]:
            intent = self.contracts.read(payload["intent"])
            ids = {c["id"] for c in intent["criteria"]}
            if (len(payload["requirements"]) != len(ids) or {r["criterionId"] for r in payload["requirements"]} != ids or
                    len(payload["results"]) != len(ids) or {r["criterionId"] for r in payload["results"]} != ids):
                raise AnalyzeIssueContractError("planning assessment criterion coverage mismatch")
        return payload

    def _invocation_output_errors(self, task_execution, context_package, output):
        try:
            self._prepare(output, task_execution, context_package)
        except (ValueError, KeyError, TypeError) as error:
            return [str(error)]
        return []

    def _prepare(self, output, task_execution, context_package):
        if self.task_name == "analyze-issue":
            prepared = self._prepare_analysis(output, task_execution)
        else:
            prepared = self._prepare_plan(output, task_execution, context_package)
        intent, context, _, _ = prepared
        criteria = {c["id"] for c in intent["criteria"]}
        targets = {t["id"] for t in (context or {}).get("targets", [])}
        counts = {}
        for request in output["requests"]:
            kind = request["kind"].lower()
            counts[kind] = counts.get(kind, 0) + 1
            if kind == "scope" and (context is None or not set(request["targetIds"]).issubset(targets)):
                raise IntentContractError("SCOPE_REQUEST_REQUIRES_GROUNDING")
            if kind == "scope" and self.mode == PAIRED_MODE:
                outcome_targets = {target_id(t) for r in self.prior["requirements"] for t in r["targets"]}
                if not set(request["targetIds"]).issubset(outcome_targets):
                    raise IntentContractError("READ_ONLY_SCOPE_REQUEST")
            if kind == "clarification" and not set(request["criterionIds"]).issubset(criteria):
                raise IntentContractError("UNKNOWN_CRITERION")
        if len(output["requests"]) > self.limits["total"] or any(count > self.limits[k] for k, count in counts.items()):
            raise IntentContractError("ATTEMPTS_EXHAUSTED")
        return prepared

    def _base(self, kind, task_execution):
        return {"schemaVersion": "1.0.0", "contractType": kind,
            "workflowExecutionId": self.workflow["id"], "taskExecutionId": task_execution["id"],
            "repositoryRevision": self.workflow["repositoryRevision"]}

    def _prepare_analysis(self, output, execution):
        _check("analysisProposal", output, self.mode)
        by_id = {s["id"]: s for s in self.request["sources"]}
        records = output["interpretations"]
        if len(records) != len(by_id) or {r["sourceId"] for r in records} != set(by_id):
            raise IntentContractError("SOURCE_COVERAGE_MISMATCH")
        constraints, restriction_ambiguities = self._restrictions()
        criteria, requirements = [], []
        for record in sorted(records, key=lambda r: list(by_id).index(r["sourceId"])):
            source = by_id[record["sourceId"]]
            quote = source["quote"]
            restriction = bool(re.match(r"\s*(?:only modify|do not modify|do not delete files)\b", quote, re.I))
            if record["role"] in {"CONTEXT", "EXAMPLE"}:
                if not restriction and re.search(r"\b(must|shall|remove|replace|add|ensure)\b", quote, re.I) and not quote.lstrip().startswith(">"):
                    raise IntentContractError("DROPPED_EXPLICIT_REQUIREMENT")
                continue
            ambiguities = list(dict.fromkeys([*record["ambiguities"], *restriction_ambiguities]))
            if self.mode == PAIRED_MODE:
                for target in record["targets"]:
                    if (target["path"] in constraints["forbiddenPaths"] or
                            constraints["allowedPaths"] is not None and target["path"] not in constraints["allowedPaths"]):
                        ambiguities.append("An outcome target conflicts with explicit path restrictions.")
            if quote.lstrip().startswith(">") and record["literalMode"] != "EXACT_BYTES":
                ambiguities.append("Quoted issue text requires interpretation; its marker is not required bytes.")
            if record["role"] == "AMBIGUOUS" and not ambiguities:
                ambiguities.append("Interpretation requires clarification.")
            exact = record["literalMode"] == "EXACT_BYTES"
            if exact != (record["literal"] is not None):
                raise IntentContractError("INVALID_LITERAL_BINDING")
            if exact and (not re.search(r"\b(exact(?:ly)?|verbatim|literal)\b", quote, re.I) or record["literal"] not in quote):
                raise IntentContractError("UNSUPPORTED_EXACT_LITERAL")
            if exact and not any(o["kind"] == "EXACT_BYTES" and o["expected"] == record["literal"] for o in record["outcomes"]):
                raise IntentContractError("MISSING_EXACT_LITERAL_OBLIGATION")
            for target in record["targets"] + record.get("readOnlyTargets", []):
                if (target["kind"] in {"FILE", "ABSENT_FILE"}) != (target["selector"] is None):
                    raise IntentContractError("INVALID_TARGET_SELECTOR")
            if self.mode == PAIRED_MODE:
                indexes = set(range(len(record["targets"])))
                used = set()
                for outcome in record["outcomes"]:
                    if (indexes and not outcome["targetIndexes"] or
                            not set(outcome["targetIndexes"]).issubset(indexes)):
                        raise IntentContractError("UNKNOWN_OUTCOME_TARGET")
                    used.update(outcome["targetIndexes"])
                if used != indexes:
                    raise IntentContractError("UNBOUND_OUTCOME_TARGET")
            for outcome in record["outcomes"]:
                kind, value = outcome["kind"], outcome["expected"]
                if kind == "DIFF_CHECK" and not re.search(r"\bgit\s+diff\s+--check\b", quote.replace("`", ""), re.I):
                    raise IntentContractError("INVENTED_DIFF_CHECK_OBLIGATION")
                if kind in {"BUILD", "TEST"} and not re.search(r"\b(build|test|tests|testing)\b", quote, re.I):
                    raise IntentContractError("INVENTED_VERIFICATION_OBLIGATION")
                if kind == "EXACT_BYTES" and (not exact or value != record["literal"]):
                    raise IntentContractError("INVENTED_LITERAL_OBLIGATION")
                if kind in {"PRESENCE", "ABSENCE", "EXACT_BYTES"} and not value:
                    raise IntentContractError("EMPTY_TEXT_CONDITION")
                if kind in {"PRESENCE", "ABSENCE"} and not any(value in s["quote"] for s in by_id.values()):
                    raise IntentContractError("UNSOURCED_TEXT_CONDITION")
                if kind in {"PRESENCE", "ABSENCE", "EXACT_BYTES"}:
                    polarities = _text_polarities(quote, value)
                    requested = "PRESENCE" if kind == "EXACT_BYTES" else kind
                    if polarities and polarities != {requested}:
                        ambiguities.append("Text-condition polarity conflicts with an explicit source command.")
                if kind in {"PRESENCE", "ABSENCE"} and value not in quote and not any(
                    value in by_id[r["sourceId"]]["quote"] for r in records if r["role"] in {"OBJECTIVE", "REQUIREMENT"}
                ):
                    ambiguities.append("Text condition comes from an example/context, not an explicit requirement.")
                if value and value.lstrip().startswith(">") and not exact:
                    raise IntentContractError("ISSUE_QUOTE_CONTAMINATION")
            ambiguities = list(dict.fromkeys(ambiguities))
            if len(ambiguities) > 16:
                # Sources and original model interpretations remain complete in
                # the assessment; the criterion's v1 summary has 16 slots.
                summary = (f"{len(ambiguities) - 15} additional ambiguities require review; "
                           "see all source lines and model interpretations in the planning assessment.")
                ambiguities = list(dict.fromkeys([*ambiguities[:15], summary]))
            cid = source["id"].replace("source-", "criterion-", 1)
            criteria.append({"id": cid, "source": {"eventId": self.workflow["eventId"],
                "requestDigest": self.request["requestDigest"], "location": source["location"], "quote": quote},
                "mandatory": not bool(re.match(r"\s*(?:[-*]\s*)?optional\b", quote, re.I)),
                "objective": quote, "interpretation": record["interpretation"],
                "literalMode": record["literalMode"], "literal": record["literal"], "ambiguities": ambiguities})
            requirements.append({"criterionId": cid, "outcomes": record["outcomes"], "targets": record["targets"]})
        if not criteria:
            raise IntentContractError("NO_ACTIONABLE_REQUIREMENT")
        all_targets = [t for r in requirements for t in r["targets"]]
        if self.mode == PAIRED_MODE:
            all_targets += [t for r in records for t in r["readOnlyTargets"]]
        if len({canonical_bytes(t) for t in all_targets}) > self.config["maxTargets"]:
            raise IntentContractError("TARGET_LIMIT_EXCEEDED")
        intent = {**self._base("INTENT_CONTRACT", execution), "eventId": self.workflow["eventId"],
            "requestDigest": self.request["requestDigest"], "criteria": criteria, "constraints": constraints,
            "parentIntent": None, "amendmentReason": None}
        validate_payload(intent)
        report = self._assessment(execution, "ANALYSIS", records, requirements, intent, None)
        return intent, None, None, report

    def _restrictions(self):
        constraints = deepcopy(self.config["constraints"])
        unresolved = []
        for source in self.request["sources"]:
            quote = source["quote"]
            match = re.fullmatch(r"\s*(Only modify|Do not modify)\s+((?:`[^`]+`[\s,.]*(?:and\s+)?)+)[.]?\s*", quote, re.I)
            if match:
                paths = re.findall(r"`([^`]+)`", match[2])
                path_schema = proposal_schema("analysisProposal")["$defs"]["targetRequest"]["properties"]["path"]
                if any(not Draft202012Validator(path_schema).is_valid(p) for p in paths):
                    raise IntentContractError("UNSAFE_USER_RESTRICTION")
                if match[1].lower() == "only modify":
                    prior = constraints["allowedPaths"]
                    constraints["allowedPaths"] = sorted(set(paths) if prior is None else set(paths) & set(prior))
                else:
                    constraints["forbiddenPaths"] = sorted(set(constraints["forbiddenPaths"]) | set(paths))
            elif re.fullmatch(r"\s*Do not delete files[.]?\s*", quote, re.I):
                constraints["forbiddenOperations"] = sorted(set(constraints["forbiddenOperations"]) | {"DELETE_FILE"})
            elif re.search(r"\b(only|must not|do not|never)\b", quote, re.I):
                unresolved.append("Unresolved explicit restriction: " + source["id"])
        if self.mode == PAIRED_MODE and constraints["allowedPaths"] is not None:
            if not set(constraints["allowedPaths"]) - set(constraints["forbiddenPaths"]):
                unresolved.append("Restrictions leave no permitted outcome target; clarification is required.")
        return constraints, unresolved

    def _prepare_plan(self, output, execution, package):
        _check("planProposal", output, self.mode)
        materialized = [e["content"]["intentGrounding"] for e in package["elements"]
                        if "intentGrounding" in e.get("content", {})]
        if len(materialized) != 1:
            raise IntentContractError("MISSING_TRUSTED_GROUNDING")
        ground = _json_copy(materialized[0])
        targets = {t["id"]: t for t in ground["targets"]}
        context = {**self._base("GROUNDED_CONTEXT", execution), "intent": self.prior["intent"],
            "snapshotDigest": ground["snapshotDigest"], "targets": ground["targets"],
            "relevance": [{"groundingId": key, "reason": "Exact analysis target proposal resolved by Context Builder.",
                           "relationship": "EXACT", "confidence": "DETERMINISTIC"} for key in targets],
            "omissions": ground["omissions"]} if targets else None
        requirements = {r["criterionId"]: r for r in self.prior["requirements"]}
        coverage = {key: set() for key in requirements}
        target_coverage = {key: set() for key in requirements}
        pair_coverage = {key: set() for key in requirements}
        assertions = []
        for proposed in output["assertions"]:
            if not set(proposed["targetIds"]).issubset(targets):
                raise IntentContractError("UNKNOWN_GROUNDING")
            for cid in proposed["criterionIds"]:
                if cid not in requirements:
                    raise IntentContractError("UNKNOWN_CRITERION")
                requirement = requirements[cid]
                expected_ids = {target_id(t) for t in requirement["targets"]}
                if not set(proposed["targetIds"]).issubset(expected_ids):
                    raise IntentContractError("UNBOUND_CRITERION_TARGET")
                matched = set()
                for index, outcome in enumerate(requirement["outcomes"]):
                    kind = "STRUCTURE" if outcome["kind"] == "DIFF_CHECK" else outcome["kind"]
                    value = "git diff --check" if outcome["kind"] == "DIFF_CHECK" else outcome["expected"]
                    exact_condition = kind in {"PRESENCE", "ABSENCE", "EXACT_BYTES"} or (
                        kind == "STRUCTURE" and value in STRUCTURAL_CONDITIONS)
                    if kind == proposed["kind"] and (not exact_condition or value == proposed["expected"]):
                        if outcome["kind"] == "DIFF_CHECK" and proposed["expected"] != value:
                            continue
                        matched.add(index)
                if not matched:
                    raise IntentContractError("INVENTED_ASSERTION_OBLIGATION")
                if self.mode == PAIRED_MODE:
                    for tid in proposed["targetIds"]:
                        applicable = {index for index in matched if tid in {
                            target_id(requirement["targets"][i])
                            for i in requirement["outcomes"][index]["targetIndexes"]}}
                        if not applicable:
                            raise IntentContractError("OUTCOME_TARGET_MISMATCH")
                        pair_coverage[cid].update((index, tid) for index in applicable)
                coverage[cid].update(matched)
                target_coverage[cid].update(proposed["targetIds"])
            identity = "assertion-" + content_digest(proposed)[7:31]
            assertions.append({"id": identity, **proposed, "verifier": None})
        if not set(output["readOnlyTargetIds"]).issubset(targets):
            raise IntentContractError("UNKNOWN_GROUNDING")
        fully_grounded = all(r["targets"] and r["outcomes"] and all(target_id(t) in targets for t in r["targets"])
                             for r in requirements.values())
        if fully_grounded:
            for cid, requirement in requirements.items():
                outcomes = set(range(len(requirement["outcomes"])))
                if coverage[cid] != outcomes or not coverage[cid]:
                    raise IntentContractError("MISSING_CRITERION_OR_OUTCOME")
                if target_coverage[cid] != {target_id(target) for target in requirement["targets"]}:
                    raise IntentContractError("MISSING_REQUIRED_TARGET")
                if self.mode == PAIRED_MODE:
                    required_pairs = {(index, target_id(requirement["targets"][i]))
                        for index, outcome in enumerate(requirement["outcomes"]) for i in outcome["targetIndexes"]}
                    if pair_coverage[cid] != required_pairs:
                        raise IntentContractError("MISSING_OUTCOME_TARGET")
        if not fully_grounded and assertions:
            # No partial authoritative plan may hide ungrounded requirements.
            assertions = []
        plan = {**self._base("OUTCOME_PLAN", execution), "intent": self.prior["intent"], "context": None,
            "strategy": output["strategy"], "assertions": assertions,
            "readOnlyTargetIds": output["readOnlyTargetIds"], "risks": output["risks"]} if assertions else None
        report = self._assessment(execution, "PLANNING", self.prior["interpretations"],
            self.prior["requirements"], self.intent, ground)
        return self.intent, context, plan, report

    def _assessment(self, execution, phase, interpretations, requirements, intent, ground):
        entries = []
        criteria = {c["id"]: c for c in intent["criteria"]}
        targets = {t["id"] for t in (ground or {}).get("targets", [])}
        for r in requirements:
            if criteria[r["criterionId"]]["ambiguities"]:
                support = "AMBIGUOUS"
            elif ground is not None and (not r["targets"] or any(target_id(t) not in targets for t in r["targets"])):
                support = "UNGROUNDED"
            else:
                outcome_support = []
                for outcome in r["outcomes"]:
                    if outcome["kind"] in {"PRESENCE", "ABSENCE", "EXACT_BYTES"}:
                        outcome_support.append("TEXT_CONDITION")
                    elif (outcome["kind"] == "STRUCTURE" and outcome["expected"] in STRUCTURAL_CONDITIONS
                          and r["targets"] and all(t["kind"] == STRUCTURAL_CONDITIONS[outcome["expected"]]
                              for t in ([r["targets"][i] for i in outcome["targetIndexes"]]
                                        if self.mode == PAIRED_MODE else r["targets"]))):
                        outcome_support.append("GROUNDED_STRUCTURE")
                    else:
                        outcome_support.append("UNSUPPORTED")
                support = "UNSUPPORTED" if not outcome_support or "UNSUPPORTED" in outcome_support else (
                    "GROUNDED_STRUCTURE" if "GROUNDED_STRUCTURE" in outcome_support else "TEXT_CONDITION")
            entries.append({"criterionId": r["criterionId"], "status": "UNKNOWN", "support": support,
                "reason": "No candidate has been verified; planning capability: " + support})
        routing = "CONTEXT_REQUIRED" if any(e["support"] == "UNGROUNDED" for e in entries) else (
            "REVIEW_REQUIRED" if any(e["support"] in {"AMBIGUOUS", "UNSUPPORTED"} for e in entries) else "READY_FOR_SCOPE")
        report = {**self._base("PLANNING_ASSESSMENT", execution), "phase": phase, "intent": None, "context": None,
            "plan": None, "sources": self.request["sources"], "interpretations": interpretations,
            "requirements": requirements, "results": entries, "routing": routing, "proposalIds": []}
        if self.mode == PAIRED_MODE:
            report.update(schemaVersion="2.0.0", suggestedChecks=[])
        return report

    def _id(self, role, execution):
        return "generatedartifact-" + content_digest({"mode": self.mode, "task": execution["id"], "role": role})[7:31]

    def _publish_output(self, metadata, output):
        execution = self._runtime_store.get(metadata["taskExecutionId"])
        package = self._runtime_store.get(execution["contextPackageId"])
        intent, context, plan, report = self._prepare(output, execution, package)
        if self.mode == PAIRED_MODE:
            report["suggestedChecks"] = output.get("suggestedChecks", [])
        stage = _StagedArtifacts(self._artifact_store)
        contracts = IntentContracts(stage, self.contracts.authority)
        ids = []
        def publish(role, payload, contract=True):
            meta = deepcopy(dict(metadata))
            meta.update(id=self._id(role, execution), artifactType=payload["contractType"] if contract else "EVALUATION_REPORT")
            task_ref = dict(kind="Task", name=self.task.name, version=self.task.version)
            if task_ref not in meta["provenance"]["resourceRefs"]:
                meta["provenance"]["resourceRefs"].append(task_ref)
            saved = (contracts if contract else stage).publish(meta, payload)
            ids.append(saved["id"])
            return saved, artifact_reference(saved, payload) if contract else None
        if self.task_name == "analyze-issue":
            _, intent_ref = publish("intent", intent)
        else:
            intent_ref = self.prior["intent"]
        report["intent"] = intent_ref
        context_ref = None
        if context:
            _, context_ref = publish("grounding", context)
            report["context"] = context_ref
        if plan:
            plan["context"] = context_ref
            _, report["plan"] = publish("plan", plan)
        for index, request in enumerate(output["requests"]):
            response = deepcopy(request)
            if response["kind"] == "SCOPE":
                if context_ref is None:
                    raise IntentContractError("SCOPE_REQUEST_REQUIRES_GROUNDING")
                response["context"] = context_ref
            proposal = {**self._base("FOLLOWUP_PROPOSAL", execution), "intent": intent_ref, "feedback": None,
                "parentProposal": None, "attempt": 1, "limits": self.limits, "response": response}
            saved, _ = publish("request-" + str(index), proposal)
            report["proposalIds"].append(saved["id"])
        _check("assessment", report, self.mode)
        saved, _ = publish("assessment", report, contract=False)
        # Validate the complete proposal bundle before publishing any evidence.
        stage.commit(ids)
        self._attach(execution["id"], {"generatedArtifactIds": ids})
        return saved


class _StagedArtifacts(GeneratedArtifactStore):
    """Validation overlay; durable publication remains the existing store's job."""

    def __init__(self, parent):
        self.parent = parent
        self.local = InMemoryGeneratedArtifactStore()

    def publish(self, metadata, content):
        return self.local.publish(metadata, content)

    def get(self, artifact_id):
        return self.local.get(artifact_id) or self.parent.get(artifact_id)

    def get_content(self, artifact_id):
        source = self.local if self.local.get(artifact_id) is not None else self.parent
        return source.get_content(artifact_id)

    def list_by_task_execution(self, task_execution_id):
        return self.parent.list_by_task_execution(task_execution_id) + self.local.list_by_task_execution(task_execution_id)

    def commit(self, ids):
        for artifact_id in ids:
            self.parent.publish(self.local.get(artifact_id), self.local.get_content(artifact_id))
