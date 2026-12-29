"""AEP-095 v2 interpretation proposals, frozen identities and bounded findings.

Source integrity and reference coverage are deterministic. Natural-language
fidelity, scope authority and verifier availability are not certified here.
"""
from __future__ import annotations

from copy import deepcopy
from functools import cache
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from aep.intent_contracts import canonical_bytes, content_digest, IntentContractError
from aep.context_builder import ContextInputValidationError, _json_copy

MODE = "intent-grounded/v2"
VERSION = "2.0.0"


@cache
def definitions():
    return json.loads((Path(__file__).parents[2] /
        "schemas/runtime/intent-planning/v2/definitions.schema.json").read_text(encoding="utf-8"))["$defs"]


def schema(name, intent=None):
    selected = {}
    def visit(value):
        if isinstance(value, dict):
            reference = value.get("$ref", "")
            if reference.startswith("#/$defs/"):
                key = reference.removeprefix("#/$defs/")
                if key not in selected:
                    selected[key] = deepcopy(definitions()[key])
                    visit(selected[key])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit({"$ref": "#/$defs/" + name})
    root = selected.pop(name)
    result = {"$defs": selected, **root}
    if intent is not None and name == "planProposal":
        obligations = [r["id"] for field in ("requirements", "constraints") for r in intent[field]]
        checks = [r["id"] for r in intent["supplementaryChecks"]]
        # Provider hints narrow only reference choices. Empty sets remain an
        # impossible item schema inside a zero-length array, never a wildcard.
        def choice(ids):
            return {"type": "string", "enum": ids} if ids else {"type": "string", "pattern": "(?!)"}
        selected["step"]["properties"]["obligationIds"]["items"] = choice(obligations)
        selected["coverage"]["properties"]["obligationId"] = choice(obligations)
        selected["literalBinding"]["properties"]["requirementId"] = choice([r["id"] for r in intent["requirements"]])
        result["properties"]["supplementaryCheckIds"]["items"] = choice(checks)
    return result


def request_sources(event):
    issue = (event or {}).get("issue", {})
    request = {key: issue.get(key) for key in ("title", "body")}
    if not isinstance(request["title"], str) or not (request["body"] is None or isinstance(request["body"], str)):
        raise ContextInputValidationError("intent v2 requires an immutable title and body")
    if len(canonical_bytes(request)) > 524288:
        raise ContextInputValidationError("intent request exceeds byte ceiling")
    digest, sources = content_digest(request), []
    for field in ("title", "body"):
        offset = 0
        for line in (request[field] or "").splitlines(keepends=True):
            quote = line.rstrip("\r\n")
            if quote.strip():
                if len(sources) >= 128 or len(quote) > 4096:
                    raise ContextInputValidationError("intent source units exceed contract bounds")
                source = {"field": field, "start": offset, "end": offset + len(quote), "quote": quote}
                sources.append({"id": "source-" + content_digest({"request": digest, **source})[7:31], **source})
            offset += len(line)
    if not sources:
        raise ContextInputValidationError("intent request has no source units")
    return {"requestDigest": digest, "sources": sources}


def finding(code, location, reference=None, disposition="REPAIR"):
    if code in {"SOURCE_BINDING_MISMATCH", "PROVENANCE_DENIED", "SCOPE_DENIED", "POLICY_DENIED"}:
        disposition = "BLOCK"
    elif code in {"AMBIGUOUS_INTENT", "UNSUPPORTED_VERIFICATION"}:
        disposition = "REVIEW"
    messages = {
        "INVALID_SCHEMA": "Proposal does not match its pinned structural contract.",
        "SOURCE_COVERAGE_MISMATCH": "Every source unit requires one explicit coverage disposition.",
        "SOURCE_BINDING_MISMATCH": "Source reference, span or quote differs from the immutable request.",
        "DUPLICATE_IDENTITY": "Proposal identities must be unique within their namespace.",
        "UNKNOWN_CRITERION_ID": "Reference is outside the frozen requirement/constraint identity set.",
        "UNOWNED_CRITERION": "An obligation is missing explicit planning or verification coverage.",
        "UNKNOWN_REFERENCE": "Reference is outside the declared source, step or check set.",
        "UNSUPPORTED_VERIFICATION": "No resolved verification is available; satisfaction remains UNKNOWN.",
        "AMBIGUOUS_INTENT": "Interpretation requires clarification or review; no authority is inferred.",
        "LITERAL_BINDING_MISMATCH": "Exact-byte obligations must retain their frozen bytes and identity.",
        "PROVENANCE_DENIED": "Immutable ownership, configuration or source provenance is inconsistent.",
        "SCOPE_DENIED": "A proposal cannot grant or widen trusted scope.",
        "POLICY_DENIED": "A proposal cannot bypass a persisted Policy denial.",
        "PROPOSAL_LIMIT_EXCEEDED": "Proposal exceeds a finite item or grounding ceiling; preserve obligations or request clarification.",
    }
    return {"code": code, "location": location, "reference": reference,
            "explanation": messages[code], "disposition": disposition}


def _bounded(findings):
    unique = {canonical_bytes(f): f for f in findings}
    values = list(unique.values())
    if len(values) > 128:
        # Do not lose a blocking/repair disposition behind many review notes.
        values.sort(key=lambda f: ({"BLOCK": 0, "REPAIR": 1, "REVIEW": 2}[f["disposition"]], f["location"]))
        values = values[:128]
    return values


def summary(phase, findings):
    findings = _bounded(findings)
    dispositions = {f["disposition"] for f in findings}
    route = "BLOCKED" if "BLOCK" in dispositions else "REPAIR_REQUIRED" if "REPAIR" in dispositions else (
        "REVIEW_REQUIRED" if "REVIEW" in dispositions else "READY_FOR_PLANNING" if phase == "ANALYSIS" else "READY_FOR_SCOPE")
    return {"phase": phase, "proposalValid": not dispositions.intersection({"REPAIR", "BLOCK"}),
            "routing": route, "satisfaction": "UNKNOWN", "findings": findings}


def _schema_findings(name, proposal):
    errors = sorted(Draft202012Validator(schema(name)).iter_errors(proposal), key=lambda e: str(list(e.absolute_path)))
    return [finding("INVALID_SCHEMA", "/" + "/".join(map(str, e.absolute_path))) for e in errors[:128]]


def _source_refs(refs, sources, location):
    findings = []
    for i, reference in enumerate(refs):
        source = sources.get(reference["sourceId"])
        start, end = reference["start"], reference["end"]
        if (source is None or not 0 <= start < end <= len(source["quote"])
                or source["quote"][start:end] != reference["quote"]):
            findings.append(finding("SOURCE_BINDING_MISMATCH", f"{location}/{i}", reference["sourceId"], "BLOCK"))
    return findings


def analyze(proposal, request):
    findings = _schema_findings("analysisProposal", proposal)
    if findings:
        return summary("ANALYSIS", findings)
    if len(proposal["requirements"]) + len(proposal["constraints"]) > 128:
        return summary("ANALYSIS", [finding("PROPOSAL_LIMIT_EXCEEDED", "/requirements")])
    sources = {s["id"]: s for s in request["sources"]}
    items = [(field, item) for field in ("requirements", "constraints", "supplementaryChecks") for item in proposal[field]]
    ids = [item["localId"] for _, item in items]
    if len(set(ids)) != len(ids):
        findings.append(finding("DUPLICATE_IDENTITY", "/", None))
    by_id = {item["localId"]: (field, item) for field, item in items}
    coverage = proposal["sourceCoverage"]
    if len(coverage) != len(sources) or {c["sourceId"] for c in coverage} != set(sources):
        findings.append(finding("SOURCE_COVERAGE_MISMATCH", "/sourceCoverage"))
    represented = set()
    for index, record in enumerate(coverage):
        location = f"/sourceCoverage/{index}"
        if len(set(record["itemIds"])) != len(record["itemIds"]) or len(set(record["roles"])) != len(record["roles"]):
            findings.append(finding("DUPLICATE_IDENTITY", location))
        owned_roles = set()
        for iid in record["itemIds"]:
            if iid not in by_id:
                findings.append(finding("UNKNOWN_REFERENCE", location + "/itemIds", iid))
                continue
            field, item = by_id[iid]
            if field == "supplementaryChecks" or not any(r["sourceId"] == record["sourceId"] for r in item["sources"]):
                findings.append(finding("SOURCE_BINDING_MISMATCH", location, iid, "BLOCK"))
            else:
                represented.add((record["sourceId"], iid))
                role = "REQUIREMENT" if field == "requirements" else "CONSTRAINT"
                owned_roles.add(role)
                if role not in record["roles"]:
                    findings.append(finding("UNOWNED_CRITERION", location, iid))
        if any(r in record["roles"] and r not in owned_roles for r in ("REQUIREMENT", "CONSTRAINT")):
            findings.append(finding("UNOWNED_CRITERION", location, record["sourceId"]))
        if "AMBIGUOUS" in record["roles"]:
            findings.append(finding("AMBIGUOUS_INTENT", location, record["sourceId"], "REVIEW"))
    for field, item in items:
        location = f"/{field}/{proposal[field].index(item)}"
        if field == "supplementaryChecks":
            for rid in item["relatedRequirementIds"]:
                if rid not in by_id or by_id[rid][0] != "requirements":
                    findings.append(finding("UNKNOWN_CRITERION_ID", location + "/relatedRequirementIds", rid))
            continue
        findings.extend(_source_refs(item["sources"], sources, location + "/sources"))
        if len({canonical_bytes(r) for r in item["sources"]}) != len(item["sources"]):
            findings.append(finding("DUPLICATE_IDENTITY", location + "/sources", item["localId"]))
        if any((r["sourceId"], item["localId"]) not in represented for r in item["sources"]):
            findings.append(finding("UNOWNED_CRITERION", location, item["localId"]))
        if item["ambiguities"]:
            findings.append(finding("AMBIGUOUS_INTENT", location, item["localId"], "REVIEW"))
        if field == "requirements":
            literal = item["literal"]
            if literal["source"] is not None:
                findings.extend(_source_refs([literal["source"]], sources, location + "/literal/source"))
            if literal["mode"] == "EXACT_BYTES":
                if literal["source"] is None or literal["value"] is None:
                    findings.append(finding("LITERAL_BINDING_MISMATCH", location + "/literal", item["localId"]))
                else:
                    if literal["source"]["quote"] != literal["value"]:
                        findings.append(finding("LITERAL_BINDING_MISMATCH", location + "/literal", item["localId"]))
                    if literal["source"] not in item["sources"]:
                        # A precise literal span can be contained by a larger
                        # cited requirement span, never by an unrelated source.
                        if not any(r["sourceId"] == literal["source"]["sourceId"] and r["start"] <= literal["source"]["start"]
                                   and r["end"] >= literal["source"]["end"] for r in item["sources"]):
                            findings.append(finding("SOURCE_BINDING_MISMATCH", location + "/literal", item["localId"], "BLOCK"))
                    if any(c["sourceId"] == literal["source"]["sourceId"] and "EXAMPLE" in c["roles"] for c in coverage):
                        findings.append(finding("AMBIGUOUS_INTENT", location + "/literal", item["localId"], "REVIEW"))
            elif literal["mode"] == "OUTCOME" and (literal["value"] is not None or literal["source"] is not None):
                findings.append(finding("LITERAL_BINDING_MISMATCH", location + "/literal", item["localId"]))
        elif item["kind"] == "SEMANTIC" or any(path not in "\n".join(r["quote"] for r in item["sources"]) for path in item["paths"]):
            findings.append(finding("AMBIGUOUS_INTENT", location, item["localId"], "REVIEW"))
    if proposal["ambiguities"]:
        findings.append(finding("AMBIGUOUS_INTENT", "/ambiguities", disposition="REVIEW"))
    if not proposal["requirements"] and not proposal["constraints"]:
        findings.append(finding("AMBIGUOUS_INTENT", "/", disposition="REVIEW"))
    return summary("ANALYSIS", findings)


def _proposal_from_manifest(payload):
    proposal = {"schemaVersion": VERSION, "ambiguities": deepcopy(payload["ambiguities"]),
                "sourceCoverage": deepcopy(payload["sourceCoverage"])}
    for field in ("requirements", "constraints", "supplementaryChecks"):
        proposal[field] = []
        for record in payload[field]:
            value = deepcopy(record)
            value["localId"] = value.pop("id")
            value.pop("resolution", None)
            value.pop("mandatory", None)
            proposal[field].append(value)
    return proposal


def freeze(proposal, request, *, workflow_id, task_id, revision, event_id, platform_constraints,
           parent=None, amendment_reason=None):
    report = analyze(proposal, request)
    if not report["proposalValid"]:
        raise IntentContractError(report["findings"][0]["code"])
    if bool(parent) != bool(amendment_reason):
        raise IntentContractError("AMENDMENT_LINEAGE_REQUIRED")
    payload = {"schemaVersion": VERSION, "contractType": "INTENT_CONTRACT", "workflowExecutionId": workflow_id,
        "taskExecutionId": task_id, "repositoryRevision": revision, "eventId": event_id,
        "requestDigest": request["requestDigest"], "sources": deepcopy(request["sources"]),
        "platformConstraints": deepcopy(platform_constraints), "parentIntent": parent, "amendmentReason": amendment_reason,
        "ambiguities": deepcopy(proposal["ambiguities"])}
    mapping = {}
    for field, prefix in (("requirements", "requirement-"), ("constraints", "constraint-"), ("supplementaryChecks", "check-")):
        payload[field] = []
        # IDs deliberately exclude summaries, proposed operations and targets.
        # Within one shared anchor, slots are frozen by the accepted extraction.
        ordered = sorted(enumerate(proposal[field]), key=lambda pair: (canonical_bytes({"sources": pair[1].get("sources", [])}), pair[0]))
        for slot, (_, item) in enumerate(ordered):
            value = deepcopy(item)
            local = value.pop("localId")
            value["id"] = prefix + content_digest({"version": VERSION, "request": request["requestDigest"],
                "role": field, "sources": item.get("sources", []), "slot": slot})[7:31]
            mapping[local] = value["id"]
            if field == "constraints":
                value["resolution"] = "PROPOSED"
            if field == "supplementaryChecks":
                value["mandatory"] = False
            payload[field].append(value)
    for check in payload["supplementaryChecks"]:
        check["relatedRequirementIds"] = [mapping[r] for r in check["relatedRequirementIds"]]
    payload["sourceCoverage"] = [{**c, "itemIds": [mapping[r] for r in c["itemIds"]]} for c in deepcopy(proposal["sourceCoverage"])]
    # Recompute after ordering and identity assignment so locations, ordering and
    # bounded finding selection describe the frozen manifest on every read.
    payload["assessment"] = analyze(_proposal_from_manifest(payload), request)
    return payload


def validate_plan(proposal, intent):
    findings = _schema_findings("planProposal", proposal)
    if findings:
        return summary("PLANNING", findings)
    requirements = {r["id"]: r for r in intent["requirements"]}
    obligations = {**requirements, **{c["id"]: c for c in intent["constraints"]}}
    checks = {c["id"] for c in intent["supplementaryChecks"]}
    steps = {s["id"]: s for s in proposal["steps"]}
    if len(steps) != len(proposal["steps"]):
        findings.append(finding("DUPLICATE_IDENTITY", "/steps"))
    covered = []
    for i, record in enumerate(proposal["coverage"]):
        location, oid = f"/coverage/{i}", record["obligationId"]
        covered.append(oid)
        if oid not in obligations:
            findings.append(finding("UNKNOWN_CRITERION_ID", location + "/obligationId", oid))
        if any(sid not in steps for sid in record["stepIds"]):
            findings.append(finding("UNKNOWN_REFERENCE", location + "/stepIds", oid))
        if oid in requirements and record["disposition"] == "PLANNED" and not record["stepIds"]:
            findings.append(finding("UNOWNED_CRITERION", location + "/stepIds", oid))
        if record["disposition"] == "UNKNOWN" or record["verificationStrategy"] is None:
            findings.append(finding("UNSUPPORTED_VERIFICATION", location, oid, "REVIEW"))
        if any(oid not in steps[sid]["obligationIds"] for sid in record["stepIds"] if sid in steps):
            findings.append(finding("UNOWNED_CRITERION", location + "/stepIds", oid))
    if len(set(covered)) != len(covered):
        findings.append(finding("DUPLICATE_IDENTITY", "/coverage"))
    for oid in set(obligations) - set(covered):
        findings.append(finding("UNOWNED_CRITERION", "/coverage", oid))
    for i, step in enumerate(proposal["steps"]):
        for oid in step["obligationIds"]:
            if oid not in obligations:
                findings.append(finding("UNKNOWN_CRITERION_ID", f"/steps/{i}/obligationIds", oid))
            elif not any(c["obligationId"] == oid and step["id"] in c["stepIds"] for c in proposal["coverage"]):
                findings.append(finding("UNOWNED_CRITERION", f"/steps/{i}/obligationIds", oid))
    for cid in proposal["supplementaryCheckIds"]:
        if cid not in checks:
            findings.append(finding("UNKNOWN_REFERENCE", "/supplementaryCheckIds", cid))
    literals = {r["id"]: r["literal"]["value"] for r in requirements.values() if r["literal"]["mode"] == "EXACT_BYTES"}
    actual = {r["requirementId"]: r["value"] for r in proposal["literalBindings"]}
    if actual != literals or len(actual) != len(proposal["literalBindings"]):
        findings.append(finding("LITERAL_BINDING_MISMATCH", "/literalBindings"))
    if (proposal["ambiguities"] or intent["ambiguities"] or intent["assessment"]["routing"] == "REVIEW_REQUIRED"
            or any(i["ambiguities"] for f in ("requirements", "constraints") for i in intent[f])):
        findings.append(finding("AMBIGUOUS_INTENT", "/ambiguities", disposition="REVIEW"))
    return summary("PLANNING", findings)


def validate_contract(contracts, payload, seen, active):
    """v2 semantic dispatch after common envelope/issuer validation in AEP-085."""
    p, authority = payload, contracts.authority
    kind = p["contractType"]
    if kind == "INTENT_CONTRACT":
        if p["requestDigest"] != authority.request_digest or p["eventId"] != authority.event_id:
            raise IntentContractError("REQUEST_BINDING_MISMATCH")
        if authority.interpretation_constraints is None or p["platformConstraints"] != dict(authority.interpretation_constraints):
            raise IntentContractError("SCOPE_DENIED")
        sources = p["sources"]
        if authority.interpretation_sources is None or sources != list(authority.interpretation_sources):
            raise IntentContractError("SOURCE_BINDING_MISMATCH")
        if len({s["id"] for s in sources}) != len(sources) or any(s["end"] - s["start"] != len(s["quote"]) for s in sources):
            raise IntentContractError("SOURCE_BINDING_MISMATCH")
        for source in sources:
            if source["id"] != "source-" + content_digest({"request": p["requestDigest"],
                    **{k: source[k] for k in ("field", "start", "end", "quote")}})[7:31]:
                raise IntentContractError("SOURCE_BINDING_MISMATCH")
        proposal = _proposal_from_manifest(p)
        reconstructed = freeze(proposal, {"requestDigest": p["requestDigest"], "sources": sources},
            workflow_id=p["workflowExecutionId"], task_id=p["taskExecutionId"], revision=p["repositoryRevision"],
            event_id=p["eventId"], platform_constraints=p["platformConstraints"], parent=p["parentIntent"], amendment_reason=p["amendmentReason"])
        if reconstructed != p:
            raise IntentContractError("IDENTITY_MANIFEST_MISMATCH")
        if p["parentIntent"]:
            if p["parentIntent"]["contractType"] != "INTENT_CONTRACT":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            # Explicit controller-owned amendments may change request bytes.
            # Read the parent under its recorded request authority, preserving
            # the common issuer/workflow/revision/digest checks and cycle fence.
            from dataclasses import replace
            from aep.intent_contracts import IntentContracts
            parent = json.loads(contracts.store.get_content(p["parentIntent"]["artifactId"]))
            historical = IntentContracts(contracts.store, replace(authority,
                event_id=parent.get("eventId"), request_digest=parent.get("requestDigest"),
                interpretation_sources=tuple(parent.get("sources", ()))))
            historical._load(p["parentIntent"], seen, active)
        return
    reference = p["intent"]
    if reference["contractType"] != "INTENT_CONTRACT" or reference["schemaVersion"] != VERSION:
        raise IntentContractError("REFERENCE_TYPE_MISMATCH")
    intent = contracts._load(reference, seen, active)
    if kind == "GROUNDED_CONTEXT":
        ids = [t["id"] for t in p["targets"]]
        if len(set(ids)) != len(ids):
            raise IntentContractError("DUPLICATE_IDENTITY")
        preimages = {}
        for target in p["targets"]:
            span, digest = target["span"], target["preimageDigest"]
            absent = target["unitKind"] == "ABSENT_FILE"
            if absent != (digest is None) or absent != (span is None) or span and span["startByte"] > span["endByte"]:
                raise IntentContractError("INCOMPLETE_GROUNDING")
            if target["path"] in preimages and preimages[target["path"]] != digest:
                raise IntentContractError("MIXED_PREIMAGES")
            preimages[target["path"]] = digest
        if any(r["groundingId"] not in ids for r in p["relevance"]):
            raise IntentContractError("UNKNOWN_GROUNDING")
    elif kind == "OUTCOME_PLAN":
        report = validate_plan(p["proposal"], intent)
        if not report["proposalValid"]:
            raise IntentContractError(report["findings"][0]["code"])
        if p["context"]:
            if p["context"]["contractType"] != "GROUNDED_CONTEXT":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            context = contracts._load(p["context"], seen, active)
            if context["intent"] != p["intent"]:
                raise IntentContractError("INTENT_BINDING_MISMATCH")
    elif kind == "SCOPE_GRANT":
        from aep.scope_grants import resolve_constraint_bounds
        if (not authority.policy_refs or
                {canonical_bytes(item) for item in p["policyRefs"]} !=
                {canonical_bytes(dict(item)) for item in authority.policy_refs}):
            raise IntentContractError("POLICY_BINDING_MISMATCH")
        for field, expected in (("plan", "OUTCOME_PLAN"), ("context", "GROUNDED_CONTEXT")):
            if p[field]["contractType"] != expected:
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
        plan = contracts._load(p["plan"], seen, active)
        context = contracts._load(p["context"], seen, active)
        if plan["intent"] != p["intent"] or context["intent"] != p["intent"]:
            raise IntentContractError("INTENT_BINDING_MISMATCH")
        if plan.get("context") is not None and plan["context"] != p["context"]:
            raise IntentContractError("CONTEXT_BINDING_MISMATCH")
        bounds = resolve_constraint_bounds(intent)
        if bounds.review_reasons:
            raise IntentContractError("AMBIGUOUS_INTENT")
        targets = {target["id"]: target for target in context["targets"]}
        unit_ids = [unit["groundingId"] for unit in p["units"]]
        if len(set(unit_ids)) != len(unit_ids):
            raise IntentContractError("DUPLICATE_IDENTITY")
        for unit in p["units"]:
            target = targets.get(unit["groundingId"])
            if target is None or any(
                unit[key] != target[key] for key in ("path", "preimageDigest", "span")
            ):
                raise IntentContractError("GROUNDING_BINDING_MISMATCH")
            if not bounds.permits_path(unit["path"]) or not bounds.permits_operations(unit["operations"]):
                raise IntentContractError("USER_RESTRICTION_VIOLATION")
            if unit["preimageDigest"] is None and unit["operations"] != ["CREATE"]:
                raise IntentContractError("INVALID_ABSENCE_BINDING")
            if unit["preimageDigest"] is not None and "CREATE" in unit["operations"]:
                raise IntentContractError("INVALID_ABSENCE_BINDING")
            if set(unit["operations"]) & {"REWRITE_FILE", "DELETE_FILE"} and target["unitKind"] != "FILE":
                raise IntentContractError("WHOLE_FILE_AUTHORITY_REQUIRED")
        if p.get("supersedes") is not None:
            if p["supersedes"]["contractType"] != "SCOPE_GRANT":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            previous = contracts.read_historical_grant(p["supersedes"])
            if previous["intent"] != p["intent"]:
                raise IntentContractError("INTENT_BINDING_MISMATCH")
        plan_report = validate_plan(plan["proposal"], intent)
        if not plan_report["proposalValid"]:
            raise IntentContractError(plan_report["findings"][0]["code"])
        if plan_report["routing"] == "REVIEW_REQUIRED":
            raise IntentContractError("PLAN_REVIEW_REQUIRED")
    elif kind == "FOLLOWUP_PROPOSAL":
        if authority.followup_limits is None or p["limits"] != dict(authority.followup_limits):
            raise IntentContractError("ATTEMPT_LIMIT_BINDING_MISMATCH")
        response = p["response"]
        response_kind = response["kind"].lower()
        if p["attempt"] > p["limits"]["total"] or p["limits"][response_kind] == 0:
            raise IntentContractError("ATTEMPTS_EXHAUSTED")
        parent = None
        if p["parentProposal"] is not None:
            if p["parentProposal"]["contractType"] != "FOLLOWUP_PROPOSAL":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            parent = contracts._load(p["parentProposal"], seen, active)
            if parent["intent"] != p["intent"]:
                raise IntentContractError("INTENT_BINDING_MISMATCH")
        if p["attempt"] != (1 if parent is None else parent["attempt"] + 1):
            raise IntentContractError("ATTEMPT_LINEAGE_MISMATCH")
        counts = {response_kind: 1}
        while parent is not None:
            name = parent["response"]["kind"].lower()
            counts[name] = counts.get(name, 0) + 1
            if parent["parentProposal"] is not None:
                if parent["parentProposal"]["contractType"] != "FOLLOWUP_PROPOSAL":
                    raise IntentContractError("REFERENCE_TYPE_MISMATCH")
                ancestor = contracts._load(parent["parentProposal"], seen, active)
                if ancestor["intent"] != p["intent"]:
                    raise IntentContractError("INTENT_BINDING_MISMATCH")
                parent = ancestor
            else:
                parent = None
        if any(count > p["limits"][name] for name, count in counts.items()):
            raise IntentContractError("ATTEMPTS_EXHAUSTED")
        if p.get("feedback") is not None:
            if p["feedback"]["contractType"] != "EXECUTION_FEEDBACK":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            # v2 follow-up correction feedback is not defined yet; reject the
            # reference explicitly rather than accepting an unverifiable link.
            raise IntentContractError("UNSUPPORTED_FEEDBACK")
        if response["kind"] == "SCOPE":
            if response["context"]["contractType"] != "GROUNDED_CONTEXT":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            context = contracts._load(response["context"], seen, active)
            if context["intent"] != p["intent"]:
                raise IntentContractError("INTENT_BINDING_MISMATCH")
            target_ids = {target["id"] for target in context["targets"]}
            if not set(response["targetIds"]).issubset(target_ids):
                raise IntentContractError("UNKNOWN_GROUNDING")
        elif response["kind"] == "CLARIFICATION":
            obligations = {
                item["id"]
                for field in ("requirements", "constraints")
                for item in intent[field]
            }
            if not set(response["criterionIds"]).issubset(obligations):
                raise IntentContractError("UNKNOWN_CRITERION")
        elif response["kind"] == "CANDIDATE":
            if response["candidate"]["contractType"] != "CANDIDATE_CHANGE":
                raise IntentContractError("REFERENCE_TYPE_MISMATCH")
            candidate = contracts._load(response["candidate"], seen, active)
            if candidate["intent"] != p["intent"]:
                raise IntentContractError("CANDIDATE_BINDING_MISMATCH")
