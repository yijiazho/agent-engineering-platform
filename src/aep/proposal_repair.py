"""Finite v2 proposal repair through existing immutable TaskExecution retries."""
from __future__ import annotations

from aep.intent_contracts import canonical_bytes, content_digest, IntentContractError


CODE = "PROPOSAL_REPAIR"
LEGACY_CONTRACT = "documentation-scope/v1"


def contract(spec):
    stage = spec.get("proposalRepair", {})
    if spec.get("executionContract") == "intent-grounded/v2" and "contract" not in stage:
        return "intent-grounded/v2"
    if "executionContract" not in spec and stage.get("contract") == LEGACY_CONTRACT:
        return LEGACY_CONTRACT
    return None


def configuration(task, workflow):
    stage = task.data["spec"].get("proposalRepair")
    aggregate = workflow.data["spec"].get("proposalRepair")
    if stage is None:
        return None
    mode = contract(task.data["spec"])
    if aggregate is None or mode is None or mode == LEGACY_CONTRACT and task.name != "analyze-issue":
        raise IntentContractError("PROPOSAL_REPAIR_CONFIGURATION_INVALID")
    return {"stage": stage, "aggregate": aggregate,
        "digest": content_digest({"task": task.data, "workflow": workflow.data})}


def is_repair(attempt):
    failure = attempt.get("failure", {})
    return (attempt.get("status") == "FAILED" and failure.get("class") == "RECOVERABLE"
            and failure.get("retryable") is True and failure.get("details", {}).get("code") == CODE)


def repair_count(records, task_ref=None):
    tasks = {r["id"]: r for r in records if r.get("kind") == "TaskExecution"}
    return sum(1 for r in tasks.values() if (task_ref is None or r.get("taskRef") == task_ref)
               and is_repair(tasks.get(r.get("provenance", {}).get("parentId"), {})))


def allowance(config, records, execution):
    if config is None:
        return "REPAIR_DISABLED"
    if repair_count(records, execution["taskRef"]) >= config["stage"]["maxRepairs"]:
        return "STAGE_REPAIRS_EXHAUSTED"
    if repair_count(records) >= config["aggregate"]["maxRepairs"]:
        return "WORKFLOW_REPAIRS_EXHAUSTED"
    return None


def preserve_obligations(previous, current, request=None):
    """Keep prior source-role obligations without hardcoding requirement wording.

    Broken JSON cannot establish obligations. Valid prior source-role records
    and source-linked declarations may not be removed by relabeling as context.
    """
    if not isinstance(current, dict):
        return False
    if not isinstance(previous, dict):
        return True
    sources = {s["id"]: s for s in request["sources"]} if request is not None else None
    def anchor(value):
        if not isinstance(value, dict):
            return None
        fields = ("sourceId", "start", "end", "quote")
        if not all(k in value for k in fields):
            return None
        ref = {k: value[k] for k in fields}
        if (not isinstance(ref["sourceId"], str) or not isinstance(ref["quote"], str)
                or type(ref["start"]) is not int or type(ref["end"]) is not int
                or not 0 <= ref["start"] < ref["end"]
                or ref["end"] - ref["start"] != len(ref["quote"])):
            return None
        if sources is not None:
            source = sources.get(ref["sourceId"])
            if (source is None or ref["end"] > len(source["quote"])
                    or source["quote"][ref["start"]:ref["end"]] != ref["quote"]):
                return None
        return ref
    def anchors(refs):
        return {content_digest(ref) for value in refs if (ref := anchor(value)) is not None}
    def strings(value):
        return {x for x in value if isinstance(x, str)} if isinstance(value, list) else set()
    if not strings(previous.get("ambiguities")).issubset(strings(current.get("ambiguities"))):
        return False
    for field in ("requirements", "constraints"):
        old = previous.get(field, [])
        new = current.get(field, [])
        if not isinstance(old, list) or not isinstance(new, list):
            continue
        # Repeated identical declarations establish one obligation. Distinct
        # identities or contents still require separate preservation slots.
        old = list({canonical_bytes(item): item for item in old}.values())
        owners = {}
        def retains(item, candidate):
            if not isinstance(candidate, dict) or not isinstance(candidate.get("sources"), list):
                return False
            if not anchors(item["sources"]).issubset(anchors(candidate["sources"])):
                return False
            if not strings(item.get("ambiguities")).issubset(strings(candidate.get("ambiguities"))):
                return False
            if field == "constraints" and item.get("kind") in {"PATH_SET", "OPERATIONS"}:
                key = "paths" if item["kind"] == "PATH_SET" else "operations"
                if isinstance(item.get(key), list) and all(isinstance(x, str) for x in item[key]):
                    return (candidate.get("kind") == item["kind"] and
                            strings(candidate.get(key)).issubset(item[key]))
            literal = item.get("literal", {})
            if (field == "requirements" and isinstance(literal, dict) and literal.get("mode") == "EXACT_BYTES"
                    and isinstance(literal.get("source"), dict)):
                # Preserve the cited bytes, including when the previous value
                # mistyped them. Full source validation still gates acceptance.
                source = anchor(literal["source"])
                if source is not None:
                    expected = {"mode": "EXACT_BYTES", "source": source, "value": source["quote"]}
                    return candidate.get("literal") == expected
            return True

        def assign(index, seen):
            for slot, candidate in enumerate(new):
                if slot not in seen and retains(old[index], candidate):
                    seen.add(slot)
                    if slot not in owners or assign(owners[slot], seen):
                        owners[slot] = index
                        return True
            return False

        for index, item in enumerate(old):
            if not isinstance(item, dict) or not isinstance(item.get("sources"), list):
                continue
            if anchors(item["sources"]) and not assign(index, set()):
                return False
    old_coverage = previous.get("sourceCoverage", [])
    new_coverage = current.get("sourceCoverage", [])
    for record in old_coverage if isinstance(old_coverage, list) else []:
        if not isinstance(record, dict):
            continue
        if sources is not None and (not isinstance(record.get("sourceId"), str) or record["sourceId"] not in sources):
            continue
        roles = strings(record.get("roles")) & {"REQUIREMENT", "CONSTRAINT"}
        if roles and not any(isinstance(n, dict) and n.get("sourceId") == record.get("sourceId")
                and roles.issubset(n.get("roles", [])) for n in new_coverage):
            return False
    return True


def feedback(*, report, metadata, parent, execution, configuration_digest, max_bytes, capabilities, prior_proposals=()):
    if (parent.get("workflowExecutionId") != execution["workflowExecutionId"]
            or parent.get("taskRef") != execution["taskRef"] or not is_repair(parent)
            or parent.get("failure", {}).get("details", {}).get("assessmentId") != metadata["id"]
            or parent["failure"]["details"].get("configurationDigest") != configuration_digest):
        raise IntentContractError("PROVENANCE_DENIED")
    value = {"parentTaskExecutionId": execution["provenance"]["parentId"],
        "feedbackTaskExecutionId": parent["id"], "assessmentId": metadata["id"],
        "assessmentDigest": metadata["contentAddress"], "configurationDigest": configuration_digest,
        "requestDigest": report["requestDigest"], "phase": report["summary"]["phase"],
        "findings": report["summary"]["findings"], "priorProposal": report["rawProposal"],
        "priorProposals": list(prior_proposals),
        "capabilities": capabilities,
        "instruction": "Correct this proposal using the original source manifest and permitted references. "
            "Preserve all requirements and restrictions. Unsupported verification remains UNKNOWN; "
            "do not add authority, perform retrieval, or propose Tasks."}
    if len(canonical_bytes(value)) > max_bytes:
        raise IntentContractError("REPAIR_FEEDBACK_LIMIT_EXCEEDED")
    return value


def coverage_changes(previous, current, source_ids=()):
    """Bounded source-role accounting, without disclosing source quotes."""
    def roles(proposal):
        result = set()
        if isinstance(proposal, dict) and isinstance(proposal.get("sourceCoverage"), list):
            for record in proposal["sourceCoverage"]:
                if isinstance(record, dict) and isinstance(record.get("sourceId"), str) and record["sourceId"] in source_ids:
                    declared = record.get("roles", [])
                    for role in declared if isinstance(declared, list) else []:
                        if isinstance(role, str) and role in {"REQUIREMENT", "CONSTRAINT"}:
                            result.add(record["sourceId"] + ":" + role)
        return result
    before, after = roles(previous), roles(current)
    return {"retained": sorted(before & after)[:256], "added": sorted(after - before)[:256],
            "removed": sorted(before - after)[:256]}
