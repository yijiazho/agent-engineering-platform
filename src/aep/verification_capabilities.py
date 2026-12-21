"""Versioned capability resolution, separate from candidate verification.

Descriptors are trusted Evaluation configuration. A binding establishes what a
verifier could inspect, never that a proposed outcome has passed.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import re

from jsonschema import Draft202012Validator

from aep.intent_contracts import content_digest, IntentContractError
from aep.resource_loader import ResourceRef
from aep.capability_policy import SEMVER_PATTERN


FAMILIES = frozenset({"TEXT_PRESENT", "TEXT_ABSENT", "STRUCTURAL_FACT",
    "CHANGED_PATHS", "CHANGED_OPERATIONS", "BUILD", "TEST", "SEMANTIC_ASSESSMENT"})


def resolution_summary(resolution):
    """Redacted inspection exposes resolved names, never strategy prose."""
    return {"phase": resolution["phase"], "configurationDigest": resolution["configurationDigest"],
        "bindings": [{"id": b["id"], "obligationId": b["obligationId"],
            "family": b["family"] if b["family"] in FAMILIES else "UNSUPPORTED",
            "verifier": b["descriptor"]["name"] + ":" + b["descriptor"]["version"] if b["descriptor"] else None,
            "status": b["status"], "reason": b["reason"], "evaluationRef": b["evaluationRef"]}
            for b in resolution["bindings"]]}


@dataclass(frozen=True)
class VerificationIdentity:
    """Controller-supplied exact subject, never extracted from reviewer prose."""

    intent_digest: str
    candidate_digest: str | None
    environment_digest: str | None

    def __post_init__(self):
        values = (self.intent_digest, self.candidate_digest, self.environment_digest)
        if (not isinstance(self.intent_digest, str) or any(v is not None and (
                not isinstance(v, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", v) is None) for v in values)
                or (self.candidate_digest is None) != (self.environment_digest is None)):
            raise IntentContractError("VERIFICATION_IDENTITY_INVALID")

    def as_dict(self):
        return {"intentDigest": self.intent_digest, "candidateDigest": self.candidate_digest,
                "environmentDigest": self.environment_digest}


class VerificationCapabilities:
    def __init__(self, resources, task, workflow=None):
        self.task_ref = {"kind": task.kind, "name": task.name, "version": task.version}
        self.entries = {}
        self.policies = []
        spec = task.data["spec"]
        declared = spec.get("verification", {}).get("evaluationRefs", [])
        for ref in declared:
            if ref not in spec.get("evaluations", []):
                raise IntentContractError("CAPABILITY_NOT_DECLARED")
            resource = resources.get(ResourceRef.from_mapping(ref))
            if resource is None or "verification" not in resource.data["spec"]:
                raise IntentContractError("CAPABILITY_CONFIGURATION_INVALID")
            descriptor = deepcopy(resource.data["spec"]["verification"])
            key = descriptor["name"] + ":" + descriptor["version"]
            if key in self.entries:
                raise IntentContractError("CAPABILITY_AMBIGUOUS")
            for field in ("inputSchema", "evidenceSchema"):
                try:
                    Draft202012Validator.check_schema(descriptor[field])
                except Exception:
                    raise IntentContractError("CAPABILITY_CONFIGURATION_INVALID") from None
            self.entries[key] = {"evaluationRef": deepcopy(ref), "descriptor": descriptor,
                "configurationDigest": content_digest(resource.data)}
            for policy_ref in resource.data["spec"].get("policyRefs", []):
                self._policy(resources, policy_ref)
        for policy_ref in spec.get("policies", []):
            self._policy(resources, policy_ref)
        if workflow:
            for policy_ref in workflow.data["spec"].get("policies", []):
                self._policy(resources, policy_ref)
        self.configuration_digest = content_digest({"taskRef": self.task_ref,
            "entries": self.entries, "policies": self.policies})

    def _policy(self, resources, reference):
        resource = resources.get(ResourceRef.from_mapping(reference))
        if resource is None:
            raise IntentContractError("CAPABILITY_POLICY_UNAVAILABLE")
        if resource.data["spec"]["type"] == "pre-execution-capability":
            if resource.data not in self.policies:
                self.policies.append(deepcopy(resource.data))

    def describe(self):
        return {"configurationDigest": self.configuration_digest,
                "capabilities": deepcopy(self.entries)}

    def authorize(self, capability, context):
        envelope = {"capability": capability, "taskRef": self.task_ref, **context}
        for policy in self.policies:
            for rule in policy["spec"]["rules"]:
                if capability not in rule.get("capabilities", []):
                    continue
                try:
                    conditions = rule.get("conditions", {})
                    Draft202012Validator.check_schema(conditions)
                    match = Draft202012Validator(conditions).is_valid(envelope)
                except Exception:
                    raise IntentContractError("CAPABILITY_POLICY_INVALID") from None
                if match and rule["effect"] != "allow":
                    raise IntentContractError("POLICY_DENIED")

    def resolve(self, *, obligations, proposal, identity: VerificationIdentity):
        """Resolve a typed assertion; arbitrary language is retained by the intent.

        Supplementary-check IDs are deliberately absent from ``obligations``.
        The caller derives that set from the frozen requirement/constraint set.
        """
        if (not isinstance(proposal, dict) or not isinstance(proposal.get("obligationId"), str)
                or not isinstance(proposal.get("family"), str)
                or len(proposal["family"]) > 128
                or proposal.get("verifier") is not None and (not isinstance(proposal["verifier"], str)
                    or len(proposal["verifier"]) > 256)
                or not isinstance(proposal.get("assertion"), dict)):
            raise IntentContractError("VERIFICATION_PROPOSAL_INVALID")
        oid = proposal.get("obligationId")
        if oid not in obligations:
            raise IntentContractError("UNKNOWN_CRITERION_ID")
        family, verifier = proposal.get("family"), proposal.get("verifier")
        assertion = deepcopy(proposal.get("assertion", {}))
        binding = {"obligationId": oid, "assertionDigest": content_digest(assertion),
            "family": family, "verifier": verifier, **identity.as_dict(),
            "taskRef": self.task_ref, "configurationDigest": self.configuration_digest,
            "status": "UNKNOWN", "reason": "VERIFIER_UNAVAILABLE", "evaluationRef": None,
            "verifierConfigurationDigest": None, "descriptor": None}
        if family not in FAMILIES:
            binding["reason"] = "UNSUPPORTED_ASSERTION"
        elif verifier in self.entries:
            entry = self.entries[verifier]
            descriptor = entry["descriptor"]
            binding.update(evaluationRef=entry["evaluationRef"],
                verifierConfigurationDigest=entry["configurationDigest"], descriptor=descriptor)
            if family not in descriptor["assertionFamilies"]:
                binding["reason"] = "INCOMPATIBLE_CAPABILITY"
            else:
                try:
                    valid = Draft202012Validator(descriptor["inputSchema"]).is_valid(assertion)
                except Exception:
                    raise IntentContractError("CAPABILITY_SCHEMA_UNAVAILABLE") from None
                if not valid:
                    raise IntentContractError("ASSERTION_SCHEMA_INVALID")
                self.authorize("verify:" + verifier, {"family": family, **identity.as_dict()})
                # Resolution is not execution, proof, scope or publication authority.
                binding["reason"] = "CAPABILITY_RESOLVED"
        binding["id"] = "verification-binding-" + content_digest(binding)[7:31]
        return deepcopy(binding)

    def check_evidence(self, binding, evidence, *, identity: VerificationIdentity):
        """Validate a trusted verifier result's bindings; never execute Agent code."""
        if any(binding.get(k) != v for k, v in identity.as_dict().items()):
            raise IntentContractError("STALE_VERIFICATION_BINDING")
        if binding["configurationDigest"] != self.configuration_digest:
            raise IntentContractError("CAPABILITY_CONFIGURATION_MISMATCH")
        expected_id = "verification-binding-" + content_digest({k:v for k,v in binding.items() if k != "id"})[7:31]
        entry = self.entries.get(binding["verifier"])
        if binding["id"] != expected_id or binding["status"] != "UNKNOWN" or binding["taskRef"] != self.task_ref:
            raise IntentContractError("FORGED_VERIFICATION_BINDING")
        if entry is None or binding["family"] not in FAMILIES:
            reason = "UNSUPPORTED_ASSERTION" if binding["family"] not in FAMILIES else "VERIFIER_UNAVAILABLE"
            if (binding["reason"] == reason
                    and binding["descriptor"] is None and binding["evaluationRef"] is None
                    and binding["verifierConfigurationDigest"] is None):
                return {"status": "UNKNOWN", "reason": binding["reason"]}
            raise IntentContractError("FORGED_VERIFICATION_BINDING")
        if (binding["evaluationRef"] != entry["evaluationRef"]
                or binding["descriptor"] != entry["descriptor"]
                or binding["verifierConfigurationDigest"] != entry["configurationDigest"]):
            raise IntentContractError("FORGED_VERIFICATION_BINDING")
        if binding["reason"] != "CAPABILITY_RESOLVED":
            return {"status": "UNKNOWN", "reason": binding["reason"]}
        if binding["family"] not in entry["descriptor"]["assertionFamilies"]:
            raise IntentContractError("FORGED_VERIFICATION_BINDING")
        if identity.candidate_digest is None:
            return {"status": "UNKNOWN", "reason": "PRE_CANDIDATE"}
        if evidence is None:
            return {"status": "UNKNOWN", "reason": "EVIDENCE_MISSING"}
        expected = {**identity.as_dict(), "bindingId": binding["id"],
            "assertionDigest": binding["assertionDigest"],
            "verifierConfigurationDigest": binding["verifierConfigurationDigest"]}
        if any(evidence.get(k) != v for k, v in expected.items()):
            raise IntentContractError("EVIDENCE_BINDING_MISMATCH")
        if evidence.get("executionStatus") != "SUCCEEDED":
            return {"status": "UNKNOWN", "reason": "VERIFIER_EXECUTION_FAILED"}
        try:
            valid = Draft202012Validator(entry["descriptor"]["evidenceSchema"]).is_valid(evidence.get("result"))
        except Exception:
            raise IntentContractError("CAPABILITY_SCHEMA_UNAVAILABLE") from None
        if not valid:
            raise IntentContractError("EVIDENCE_SCHEMA_INVALID")
        if entry["descriptor"]["evidenceMode"] == "SEMANTIC" or binding["family"] == "SEMANTIC_ASSESSMENT":
            review = evidence.get("reviewer", {})
            if not all(review.get(k) for k in ("modelRef", "promptRef", "evidenceAddresses", "uncertainty")):
                raise IntentContractError("SEMANTIC_REVIEW_BINDING_MISSING")
            for field, kind in (("modelRef", "Model"), ("promptRef", "Prompt")):
                ref = review[field]
                if (not isinstance(ref, dict) or set(ref) != {"kind", "name", "version"}
                        or ref["kind"] != kind or not isinstance(ref["name"], str)
                        or not isinstance(ref["version"], str)
                        or SEMVER_PATTERN.fullmatch(ref["version"]) is None):
                    raise IntentContractError("SEMANTIC_REVIEW_BINDING_MISSING")
            addresses = review["evidenceAddresses"]
            if (not isinstance(review["uncertainty"], str) or len(review["uncertainty"]) > 4096
                    or not isinstance(addresses, list) or not 1 <= len(addresses) <= 32
                    or any(not isinstance(a, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", a) is None for a in addresses)):
                raise IntentContractError("SEMANTIC_REVIEW_BINDING_MISSING")
            return {"status": "UNKNOWN", "reason": "SEMANTIC_REVIEW_REQUIRED"}
        result = evidence.get("outcome")
        if result not in {"PASS", "FAIL", "UNKNOWN"}:
            raise IntentContractError("VERIFIER_OUTCOME_INVALID")
        return {"status": result, "reason": "VERIFIED_RESULT"}
