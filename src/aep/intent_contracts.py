"""Opt-in, versioned intent evidence contracts; no execution or grant issuance.

The caller supplies controller-owned authority/configuration and a trusted artifact
store. Agent JSON is never a source of issuer, Policy, or verifier authority.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from aep.approval import approval_digest
from aep.generated_artifact_store import GeneratedArtifactStore


SCHEMA_VERSION = "1.0.0"
AUTHORITATIVE_TYPES = frozenset({
    "INTENT_CONTRACT", "GROUNDED_CONTEXT", "SCOPE_GRANT",
    "VERIFICATION_EVIDENCE", "REQUIREMENT_RESULTS", "EXECUTION_FEEDBACK",
    "INTENT_DECISION",
})


class IntentContractError(ValueError):
    """Stable contract rejection with no source or model bodies in diagnostics."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def canonical_bytes(value: Mapping[str, Any]) -> bytes:
    """Canonical UTF-8 JSON: sorted keys, ordered arrays, exact string contents."""
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def content_digest(value: Mapping[str, Any] | bytes) -> str:
    encoded = value if isinstance(value, bytes) else canonical_bytes(value)
    return "sha256:" + sha256(encoded).hexdigest()


@cache
def _definitions() -> dict[str, Any]:
    path = Path(__file__).parents[2] / "schemas/runtime/intent-grounded/v1/definitions.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


@cache
def _validator(contract_type: str, version: str) -> Draft202012Validator:
    if version == "2.0.0":
        from aep.intent_interpretation import schema
        if contract_type not in {"INTENT_CONTRACT", "GROUNDED_CONTEXT", "OUTCOME_PLAN", "SCOPE_GRANT", "FOLLOWUP_PROPOSAL"}:
            raise IntentContractError("UNSUPPORTED_CONTRACT_VERSION")
        return Draft202012Validator(schema(contract_type))
    definitions = _definitions()
    if version != SCHEMA_VERSION or contract_type not in definitions["$defs"]:
        raise IntentContractError("UNSUPPORTED_CONTRACT_VERSION")
    definition = definitions["$defs"][contract_type]
    if "contractType" not in definition.get("properties", {}):
        raise IntentContractError("UNSUPPORTED_CONTRACT_VERSION")
    return Draft202012Validator({"$defs": definitions["$defs"],
                                "$ref": "#/$defs/" + contract_type})


def validate_payload(payload: Mapping[str, Any]) -> None:
    """Validate shape only. This does not establish ownership or authority."""
    if not isinstance(payload, Mapping):
        raise IntentContractError("SCHEMA_INVALID")
    contract_type, version = payload.get("contractType"), payload.get("schemaVersion")
    if not isinstance(contract_type, str) or not isinstance(version, str):
        raise IntentContractError("UNSUPPORTED_CONTRACT_VERSION")
    if not _validator(contract_type, version).is_valid(dict(payload)):
        raise IntentContractError("SCHEMA_INVALID")


@dataclass(frozen=True)
class ContractAuthority:
    """Trusted inputs supplied by the controller, never by a model response.

    Issuers map contract types to authorized metadata provenance actors. Verifier
    capabilities are explicit (name, version) pairs, empty until implemented.
    Limits must be resolved from the declared pinned Workflow/Task references.
    """

    workflow_execution_id: str
    repository_revision: str
    event_id: str
    request_digest: str
    issuers: Mapping[str, frozenset[str]] = field(default_factory=dict)
    policy_refs: tuple[Mapping[str, Any], ...] = ()
    supported_verifiers: frozenset[tuple[str, str]] = frozenset()
    followup_limits: Mapping[str, Any] | None = None
    interpretation_constraints: Mapping[str, Any] | None = None
    interpretation_sources: tuple[Mapping[str, Any], ...] | None = None


class IntentContracts:
    """Validate/persist opt-in evidence using existing immutable artifact storage.

    This boundary validates declared evidence, not repository contents, actual
    edits, verifier implementations, reviewer identities, or publication effects.
    Those remain the responsibility of AEP-086 through AEP-093.
    """

    def __init__(self, store: GeneratedArtifactStore, authority: ContractAuthority) -> None:
        self.store = store
        self.authority = authority

    def publish(self, metadata: Mapping[str, Any], payload: Mapping[str, Any]) -> Mapping[str, Any]:
        self.validate(metadata, payload)
        return self.store.publish(metadata, payload)

    def read(self, reference: Mapping[str, Any]) -> dict[str, Any]:
        """Read by exact historical type/version/digest, never by latest."""
        self._validate_reference_shape(reference)
        return self._load(reference, {}, set())

    def read_historical_grant(self, reference: Mapping[str, Any]) -> dict[str, Any]:
        """Read a superseded grant under its recorded Policy authority."""
        self._validate_reference_shape(reference)
        return self._load_historical_grant(reference, {}, set())

    def _validate_reference_shape(self, reference: Mapping[str, Any]) -> None:
        schema = {"$defs": _definitions()["$defs"], "$ref": "#/$defs/artifactRef"}
        if reference.get("schemaVersion") == "2.0.0":
            from aep.intent_interpretation import schema as interpretation_schema
            schema = interpretation_schema("artifactRef")
        if not Draft202012Validator(schema).is_valid(dict(reference)):
            raise IntentContractError("SCHEMA_INVALID")

    def _load_historical_grant(self, reference, seen, active):
        metadata = self.store.get(reference["artifactId"])
        if metadata is None or metadata["contentAddress"] != reference["contentDigest"]:
            raise IntentContractError("STALE_ARTIFACT_BINDING")
        raw = self.store.get_content(reference["artifactId"])
        if content_digest(raw) != reference["contentDigest"]:
            raise IntentContractError("STALE_ARTIFACT_BINDING")
        try:
            payload = json.loads(raw, object_pairs_hook=_unique_object)
        except (ValueError, UnicodeError) as error:
            raise IntentContractError("INVALID_ARTIFACT_JSON") from error
        if not isinstance(payload, dict):
            raise IntentContractError("SCHEMA_INVALID")
        if canonical_bytes(payload) != raw:
            raise IntentContractError("NONCANONICAL_ARTIFACT")
        if (payload.get("contractType") != reference["contractType"] or
                payload.get("schemaVersion") != reference["schemaVersion"] or
                payload.get("contractType") != "SCOPE_GRANT"):
            raise IntentContractError("REFERENCE_TYPE_MISMATCH")
        policy_refs = payload.get("policyRefs")
        if not isinstance(policy_refs, list) or not policy_refs:
            raise IntentContractError("POLICY_BINDING_MISMATCH")
        from dataclasses import replace
        historical = IntentContracts(
            self.store,
            replace(self.authority, policy_refs=tuple(dict(item) for item in policy_refs)),
        )
        return historical._load(reference, seen, active)

    def validate(self, metadata: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        self._validate(metadata, payload, {}, set())

    def _load(self, reference, seen, active):
        metadata = self.store.get(reference["artifactId"])
        if metadata is None or metadata["contentAddress"] != reference["contentDigest"]:
            raise IntentContractError("STALE_ARTIFACT_BINDING")
        artifact_id = metadata["id"]
        if artifact_id in active:
            raise IntentContractError("CYCLIC_EVIDENCE")
        if artifact_id in seen:
            payload = seen[artifact_id]
        else:
            if len(active) >= 100 or len(seen) >= 4096:
                raise IntentContractError("EVIDENCE_LIMIT_EXCEEDED")
            raw = self.store.get_content(artifact_id)
            if content_digest(raw) != reference["contentDigest"]:
                raise IntentContractError("STALE_ARTIFACT_BINDING")
            try:
                payload = json.loads(raw, object_pairs_hook=_unique_object)
            except (ValueError, UnicodeError) as error:
                raise IntentContractError("INVALID_ARTIFACT_JSON") from error
            if not isinstance(payload, dict):
                raise IntentContractError("SCHEMA_INVALID")
            if canonical_bytes(payload) != raw:
                raise IntentContractError("NONCANONICAL_ARTIFACT")
            active.add(artifact_id)
            self._validate(metadata, payload, seen, active)
            active.remove(artifact_id)
            seen[artifact_id] = payload
        if (payload["contractType"] != reference["contractType"] or
                payload["schemaVersion"] != reference["schemaVersion"]):
            raise IntentContractError("REFERENCE_TYPE_MISMATCH")
        return payload

    def _validate(self, metadata, p, seen, active):
        validate_payload(p)
        a = self.authority
        provenance = metadata.get("provenance", {})
        if (metadata.get("kind") != "GeneratedArtifact" or
                metadata.get("artifactType") != p["contractType"] or
                metadata.get("taskExecutionId") != p["taskExecutionId"] or
                provenance.get("taskExecutionId") != p["taskExecutionId"]):
            raise IntentContractError("PRODUCER_MISMATCH")
        if (p["workflowExecutionId"] != a.workflow_execution_id or
                provenance.get("workflowExecutionId") != a.workflow_execution_id):
            raise IntentContractError("CROSS_EXECUTION_EVIDENCE")
        if (p["repositoryRevision"] != a.repository_revision or
                metadata.get("repositoryRevision") != a.repository_revision or
                provenance.get("repositoryRevision") != a.repository_revision):
            raise IntentContractError("REVISION_MISMATCH")
        if metadata.get("contentAddress", content_digest(p)) != content_digest(p):
            raise IntentContractError("STALE_ARTIFACT_BINDING")
        kind = p["contractType"]
        if kind in AUTHORITATIVE_TYPES and provenance.get("actor") not in a.issuers.get(kind, ()):
            raise IntentContractError("UNTRUSTED_ISSUER")

        if p["schemaVersion"] == "2.0.0":
            from aep.intent_interpretation import validate_contract
            validate_contract(self, p, seen, active)
            return

        loaded = {}
        for name, expected in _REFERENCES.get(kind, {}).items():
            reference = p[name]
            if reference is None:
                continue
            if reference["contractType"] != expected:
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            if kind == "SCOPE_GRANT" and name == "supersedes":
                # A superseded grant keeps the Policy authority it was issued
                # under; the replacement itself is validated against the
                # current authority above.
                loaded[name] = self._load_historical_grant(reference, seen, active)
            else:
                loaded[name] = self._load(reference, seen, active)
        intent = loaded.get("intent")
        if intent is not None:
            for name in ("context", "plan", "grant", "candidate", "results", "parentProposal"):
                other = loaded.get(name)
                if other is not None and other.get("intent") != p["intent"]:
                    raise IntentContractError("INTENT_BINDING_MISMATCH")
        if "policyRefs" in p:
            if _ref_set(p["policyRefs"]) != _ref_set(a.policy_refs) or not a.policy_refs:
                raise IntentContractError("POLICY_BINDING_MISMATCH")

        if kind == "INTENT_CONTRACT":
            self._intent(p, loaded)
        elif kind == "GROUNDED_CONTEXT":
            targets = _index(p["targets"], "id")
            preimages = {}
            for target in targets.values():
                _span(target["span"])
                if target["path"] in preimages and preimages[target["path"]] != target["preimageDigest"]:
                    raise IntentContractError("MIXED_PREIMAGES")
                preimages[target["path"]] = target["preimageDigest"]
                absent = target["unitKind"] == "ABSENT_FILE"
                if absent != (target["preimageDigest"] is None) or (absent and target["span"] is not None):
                    raise IntentContractError("INVALID_ABSENCE_BINDING")
                if not absent and target["span"] is None:
                    raise IntentContractError("INCOMPLETE_GROUNDING")
            if any(item["groundingId"] not in targets for item in p["relevance"]):
                raise IntentContractError("UNKNOWN_GROUNDING")
        elif kind == "OUTCOME_PLAN":
            criteria = _index(intent["criteria"], "id")
            targets = _index(loaded["context"]["targets"], "id")
            assertions = _index(p["assertions"], "id")
            coverage = set()
            for assertion in assertions.values():
                _subset(assertion["criterionIds"], criteria, "UNKNOWN_CRITERION")
                _subset(assertion["targetIds"], targets, "UNKNOWN_GROUNDING")
                coverage.update(assertion["criterionIds"])
                if assertion["kind"] == "EXACT_BYTES":
                    if assertion["expected"] is None or any(
                        criteria[c]["literalMode"] != "EXACT_BYTES" or
                        criteria[c]["literal"] != assertion["expected"] for c in assertion["criterionIds"]
                    ):
                        raise IntentContractError("INVENTED_LITERAL_OBLIGATION")
            if coverage != set(criteria):
                raise IntentContractError("MISSING_CRITERION")
            _subset(p["readOnlyTargetIds"], targets, "UNKNOWN_GROUNDING")
        elif kind == "SCOPE_GRANT":
            if loaded["plan"]["context"] != p["context"]:
                raise IntentContractError("CONTEXT_BINDING_MISMATCH")
            targets = _index(loaded["context"]["targets"], "id")
            _index(p["units"], "groundingId")
            constraints = intent["constraints"]
            for unit in p["units"]:
                target = targets.get(unit["groundingId"])
                if target is None or any(unit[k] != target[k] for k in ("path", "preimageDigest", "span")):
                    raise IntentContractError("GROUNDING_BINDING_MISMATCH")
                if (unit["path"] in constraints["forbiddenPaths"] or
                        (constraints["allowedPaths"] is not None and unit["path"] not in constraints["allowedPaths"]) or
                        set(unit["operations"]) & set(constraints["forbiddenOperations"])):
                    raise IntentContractError("USER_RESTRICTION_VIOLATION")
                if unit["preimageDigest"] is None and unit["operations"] != ["CREATE"]:
                    raise IntentContractError("INVALID_ABSENCE_BINDING")
                if unit["preimageDigest"] is not None and "CREATE" in unit["operations"]:
                    raise IntentContractError("INVALID_ABSENCE_BINDING")
                if set(unit["operations"]) & {"REWRITE_FILE", "DELETE_FILE"} and target["unitKind"] != "FILE":
                    raise IntentContractError("WHOLE_FILE_AUTHORITY_REQUIRED")
            previous = loaded.get("supersedes")
            if previous is not None and previous["intent"] != p["intent"]:
                raise IntentContractError("INTENT_BINDING_MISMATCH")
        elif kind == "CANDIDATE_CHANGE":
            if loaded["grant"]["plan"] != p["plan"]:
                raise IntentContractError("PLAN_BINDING_MISMATCH")
            file_identities = {}
            for change in p["changes"]:
                identity = (change["preimageDigest"], change["postimageDigest"])
                if change["path"] in file_identities and file_identities[change["path"]] != identity:
                    raise IntentContractError("CANDIDATE_FILE_IDENTITY_MISMATCH")
                file_identities[change["path"]] = identity
                for span in change["spans"]:
                    _span(span)
                if (change["preimageDigest"] is None) != (change["operation"] == "CREATE"):
                    raise IntentContractError("INVALID_ABSENCE_BINDING")
                if (change["operation"] == "DELETE_FILE") != (change["postimageDigest"] is None):
                    raise IntentContractError("INVALID_POSTIMAGE_BINDING")
                units = [u for u in loaded["grant"]["units"] if u["path"] == change["path"] and
                         u["preimageDigest"] == change["preimageDigest"] and change["operation"] in u["operations"]]
                if not units:
                    raise IntentContractError("CANDIDATE_SCOPE_MISMATCH")
                if change["operation"] in {"INSERT", "REPLACE", "DELETE"} and not change["spans"]:
                    raise IntentContractError("INVALID_SPAN")
                for span in change["spans"]:
                    if not any(u["span"] is not None and
                               u["span"]["startByte"] <= span["startByte"] <= span["endByte"] <= u["span"]["endByte"]
                               for u in units):
                        raise IntentContractError("CANDIDATE_SCOPE_MISMATCH")
        elif kind == "VERIFICATION_EVIDENCE":
            candidate = loaded["candidate"]
            if candidate["plan"] != p["plan"] or candidate["environmentDigest"] != p["environmentDigest"]:
                raise IntentContractError("CANDIDATE_BINDING_MISMATCH")
            _subset(p["assertionIds"], _index(loaded["plan"]["assertions"], "id"), "UNKNOWN_ASSERTION")
            verifier = p["verifier"]
            if p["outcome"] != "UNKNOWN" and (verifier["name"], verifier["version"]) not in a.supported_verifiers:
                raise IntentContractError("UNSUPPORTED_VERIFIER")
            for reference in p["evidence"]:
                self._evidence(reference)
        elif kind == "REQUIREMENT_RESULTS":
            self._results(p, loaded, seen, active)
        elif kind == "EXECUTION_FEEDBACK":
            intent_ref = self._subject_intent(p["subject"], seen, active)
            if p["reason"] in {"POLICY_DENIED", "INVALID_CONFIGURATION", "ATTEMPTS_EXHAUSTED"} and p["routing"] != "STOP":
                raise IntentContractError("INVALID_FEEDBACK_ROUTING")
            if p["criterionIds"]:
                original = self._load(intent_ref, seen, active)
                _subset(p["criterionIds"], _index(original["criteria"], "id"), "UNKNOWN_CRITERION")
        elif kind == "FOLLOWUP_PROPOSAL":
            self._followup(p, loaded, seen, active)
        elif kind == "INTENT_DECISION":
            self._decision(p, loaded)

    def _intent(self, p, loaded):
        a = self.authority
        if p["eventId"] != a.event_id or p["requestDigest"] != a.request_digest:
            raise IntentContractError("REQUEST_BINDING_MISMATCH")
        criteria = _index(p["criteria"], "id")
        for criterion in criteria.values():
            source = criterion["source"]
            if source["eventId"] != p["eventId"] or source["requestDigest"] != p["requestDigest"]:
                raise IntentContractError("REQUEST_BINDING_MISMATCH")
            if (criterion["literalMode"] == "EXACT_BYTES") != (criterion["literal"] is not None):
                raise IntentContractError("INVALID_LITERAL_BINDING")
        parent = loaded.get("parentIntent")
        if (parent is None) != (p["amendmentReason"] is None):
            raise IntentContractError("INVALID_AMENDMENT")
        if parent is not None:
            for previous in parent["criteria"]:
                current = criteria.get(previous["id"])
                if current is None or current["source"] != previous["source"]:
                    raise IntentContractError("IMMUTABLE_SOURCE_VIOLATION")

    def _evidence(self, reference):
        metadata = self.store.get(reference["artifactId"])
        if metadata is None or metadata["contentAddress"] != reference["contentDigest"]:
            raise IntentContractError("STALE_ARTIFACT_BINDING")
        if metadata["provenance"].get("workflowExecutionId") != self.authority.workflow_execution_id:
            raise IntentContractError("CROSS_EXECUTION_EVIDENCE")
        revision = metadata["repositoryRevision"]
        if (revision != self.authority.repository_revision or
                metadata["provenance"].get("repositoryRevision", revision) != revision):
            raise IntentContractError("REVISION_MISMATCH")
        if content_digest(self.store.get_content(reference["artifactId"])) != reference["contentDigest"]:
            raise IntentContractError("STALE_ARTIFACT_BINDING")

    def _results(self, p, loaded, seen, active):
        if loaded["candidate"]["plan"] != p["plan"]:
            raise IntentContractError("PLAN_BINDING_MISMATCH")
        criteria = _index(loaded["intent"]["criteria"], "id")
        assertions = _index(loaded["plan"]["assertions"], "id")
        results = _index(p["results"], "criterionId")
        if set(results) != set(criteria):
            raise IntentContractError("MISSING_CRITERION")
        for criterion_id, result in results.items():
            if criteria[criterion_id]["ambiguities"] and result["status"] != "UNKNOWN":
                raise IntentContractError("AMBIGUOUS_REQUIREMENT")
            expected = {key for key, value in assertions.items() if criterion_id in value["criterionIds"]}
            if set(result["assertionIds"]) != expected:
                raise IntentContractError("ASSERTION_COVERAGE_MISMATCH")
            covered = set()
            contradicted = set()
            for reference in result["evidence"]:
                if reference["contractType"] != "VERIFICATION_EVIDENCE":
                    raise IntentContractError("REFERENCE_TYPE_MISMATCH")
                evidence = self._load(reference, seen, active)
                if evidence["candidate"] != p["candidate"] or evidence["plan"] != p["plan"]:
                    raise IntentContractError("CANDIDATE_BINDING_MISMATCH")
                if not set(evidence["assertionIds"]).issubset(assertions):
                    raise IntentContractError("UNKNOWN_ASSERTION")
                for assertion_id in set(evidence["assertionIds"]) & expected:
                    if assertions[assertion_id]["verifier"] != evidence["verifier"]:
                        raise IntentContractError("VERIFIER_BINDING_MISMATCH")
                if result["status"] == "PASS" and evidence["outcome"] != "PASS":
                    raise IntentContractError("UNPROVEN_PASS")
                covered.update(evidence["assertionIds"])
                if evidence["outcome"] == "FAIL":
                    contradicted.update(evidence["assertionIds"])
            if result["status"] == "PASS" and not expected.issubset(covered):
                raise IntentContractError("UNPROVEN_PASS")
            if result["status"] == "FAIL" and not expected.intersection(contradicted):
                raise IntentContractError("UNPROVEN_FAIL")
        uncertain = any(c["ambiguities"] for c in criteria.values())
        blocking = any(criteria[key]["mandatory"] and value["status"] != "PASS" for key, value in results.items())
        if (uncertain or blocking) and p["routing"] == "CONTINUE":
            raise IntentContractError("INVALID_ACCEPTANCE_ROUTING")

    def _followup(self, p, loaded, seen, active):
        if self.authority.followup_limits is None or p["limits"] != self.authority.followup_limits:
            raise IntentContractError("ATTEMPT_LIMIT_BINDING_MISMATCH")
        response = p["response"]
        kind = response["kind"].lower()
        if p["attempt"] > p["limits"]["total"] or p["limits"][kind] == 0:
            raise IntentContractError("ATTEMPTS_EXHAUSTED")
        parent = loaded.get("parentProposal")
        if p["attempt"] != (1 if parent is None else parent["attempt"] + 1):
            raise IntentContractError("ATTEMPT_LINEAGE_MISMATCH")
        counts = {kind: 1}
        while parent is not None:
            name = parent["response"]["kind"].lower()
            counts[name] = counts.get(name, 0) + 1
            parent = self._load(parent["parentProposal"], seen, active) if parent["parentProposal"] else None
        if any(count > p["limits"][name] for name, count in counts.items()):
            raise IntentContractError("ATTEMPTS_EXHAUSTED")
        feedback = loaded.get("feedback")
        if feedback is not None:
            subject_intent = self._subject_intent(feedback["subject"], seen, active)
            if subject_intent != p["intent"]:
                raise IntentContractError("INTENT_BINDING_MISMATCH")
            if feedback["routing"] == "STOP":
                raise IntentContractError("INVALID_FEEDBACK_ROUTING")
        if response["kind"] == "CANDIDATE":
            candidate = self._load(response["candidate"], seen, active)
            if candidate["contractType"] != "CANDIDATE_CHANGE" or candidate["intent"] != p["intent"]:
                raise IntentContractError("CANDIDATE_BINDING_MISMATCH")
        if response["kind"] == "CLARIFICATION":
            _subset(response["criterionIds"], _index(loaded["intent"]["criteria"], "id"), "UNKNOWN_CRITERION")
        if response["kind"] == "SCOPE":
            context = self._load(response["context"], seen, active)
            if context["contractType"] != "GROUNDED_CONTEXT" or context["intent"] != p["intent"]:
                raise IntentContractError("CONTEXT_BINDING_MISMATCH")
            _subset(response["targetIds"], _index(context["targets"], "id"), "UNKNOWN_GROUNDING")

    def _subject_intent(self, reference, seen, active):
        """Resolve every supported feedback subject through exact typed bindings."""
        for _ in range(100):
            subject = self._load(reference, seen, active)
            kind = subject["contractType"]
            if kind == "INTENT_CONTRACT":
                return reference
            if "intent" in subject:
                return subject["intent"]
            reference = subject["candidate"] if kind == "VERIFICATION_EVIDENCE" else subject["subject"]
        raise IntentContractError("EVIDENCE_LIMIT_EXCEEDED")

    def _decision(self, p, loaded):
        if (loaded["candidate"]["grant"] != p["grant"] or loaded["results"]["candidate"] != p["candidate"]):
            raise IntentContractError("CANDIDATE_BINDING_MISMATCH")
        expected = approval_digest(action=p["action"], target=p["target"],
            repository_revision=p["repositoryRevision"], artifact_digests={
                "intent": p["intent"]["contentDigest"], "grant": p["grant"]["contentDigest"],
                "candidate": p["candidate"]["contentDigest"], "results": p["results"]["contentDigest"],
                "policy": content_digest({"policyRefs": sorted(p["policyRefs"], key=lambda r: (r["name"], r["version"]))}),
            })
        if p["actionDigest"] != expected or any(item["artifactRequestDigest"] != expected for item in p["approvals"]):
            raise IntentContractError("ACTION_BINDING_MISMATCH")
        if p["decision"] != "ALLOW" and p["routing"] == "CONTINUE":
            raise IntentContractError("INVALID_DECISION_ROUTING")
        if p["decision"] == "ALLOW":
            if p["action"] == "PUBLISH_ACCEPTED" and (loaded["results"]["routing"] != "CONTINUE" or p["routing"] != "CONTINUE"):
                raise IntentContractError("INVALID_ACCEPTANCE_ROUTING")
            if p["action"] == "PUBLISH_REVIEW_ONLY" and p["routing"] != "REVIEW_REQUIRED":
                raise IntentContractError("INVALID_REVIEW_ROUTING")
            if not set(loaded["grant"]["requiredApprovalIds"]).issubset({r["approvalId"] for r in p["approvals"]}):
                raise IntentContractError("MISSING_APPROVAL_BINDING")


_REFERENCES = {
    "INTENT_CONTRACT": {"parentIntent": "INTENT_CONTRACT"},
    "GROUNDED_CONTEXT": {"intent": "INTENT_CONTRACT"},
    "OUTCOME_PLAN": {"intent": "INTENT_CONTRACT", "context": "GROUNDED_CONTEXT"},
    "SCOPE_GRANT": {"intent": "INTENT_CONTRACT", "plan": "OUTCOME_PLAN", "context": "GROUNDED_CONTEXT", "supersedes": "SCOPE_GRANT"},
    "CANDIDATE_CHANGE": {"intent": "INTENT_CONTRACT", "plan": "OUTCOME_PLAN", "grant": "SCOPE_GRANT"},
    "VERIFICATION_EVIDENCE": {"candidate": "CANDIDATE_CHANGE", "plan": "OUTCOME_PLAN"},
    "REQUIREMENT_RESULTS": {"intent": "INTENT_CONTRACT", "plan": "OUTCOME_PLAN", "candidate": "CANDIDATE_CHANGE"},
    "FOLLOWUP_PROPOSAL": {"intent": "INTENT_CONTRACT", "feedback": "EXECUTION_FEEDBACK", "parentProposal": "FOLLOWUP_PROPOSAL"},
    "INTENT_DECISION": {"intent": "INTENT_CONTRACT", "grant": "SCOPE_GRANT", "candidate": "CANDIDATE_CHANGE", "results": "REQUIREMENT_RESULTS"},
}


def _index(items, key):
    result = {item[key]: item for item in items}
    if len(result) != len(items):
        raise IntentContractError("DUPLICATE_IDENTITY")
    return result


def _subset(values, identities, code):
    if not set(values).issubset(identities):
        raise IntentContractError(code)


def _span(span):
    if span is not None and span["startByte"] > span["endByte"]:
        raise IntentContractError("INVALID_SPAN")


def _ref_set(refs):
    return {canonical_bytes(item) for item in refs}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result
