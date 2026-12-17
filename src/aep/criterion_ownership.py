"""Versioned ownership and source-bound, non-authorizing path restrictions."""
from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
import json
import re
from pathlib import PureWindowsPath

from aep.planning_evidence import PlanningEvidenceError, _path

VERSION = "documentation-scope/v1"
PATH_REQUIREMENT = "CHANGED_PATHS_WITHIN_SCOPE"


class CriterionOwnershipError(ValueError):
    """A proposed criterion binding is not supported by its recorded source."""


def exact_path(path):
    _path(path)
    if PureWindowsPath(path).drive or path.endswith("/") or any(ord(c) <= 32 or c in "*?[]`:" for c in path):
        raise PlanningEvidenceError("scope requires portable exact files")


def explicit_scope(quote: str) -> tuple[str, ...]:
    """Recognize explicit exact-path restrictions, never infer a docs taxonomy."""
    line = re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?", "", quote).strip()
    match = re.fullmatch(
        r"(?:(?:only (?:modify|change|edit)|(?:modify|change|edit) only) (.+?)"
        r"|only (.+?) (?:may|can) (?:be changed|change|be modified))\.?", line, re.I)
    if not match:
        raise CriterionOwnershipError("UNSUPPORTED_SCOPE: expected an explicit exact-path restriction")
    value = match[1] or match[2]
    paths = tuple(part.strip().strip("`") for part in re.split(r",\s*(?:and\s+)?|\s+and\s+", value))
    if not paths or len(paths) > 16 or len(set(paths)) != len(paths):
        raise CriterionOwnershipError("UNSUPPORTED_SCOPE: invalid exact path set")
    try:
        for path in paths:
            exact_path(path)
    except PlanningEvidenceError as error:
        raise CriterionOwnershipError("UNSUPPORTED_SCOPE: expected portable exact file paths") from error
    return tuple(sorted(paths))


def source_line(event, source):
    field = source.get("field")
    number = source.get("line")
    quote = source.get("quote")
    text = event.get("issue", {}).get(field) if field in {"title", "body"} else None
    if not isinstance(text, str) or type(number) is not int or number < 1:
        raise CriterionOwnershipError("INVALID_SOURCE_BINDING: source line is unavailable")
    lines = text.splitlines()
    if number > len(lines) or not isinstance(quote, str) or not quote or lines[number - 1] != quote:
        raise CriterionOwnershipError("INVALID_SOURCE_BINDING: quote differs from the original request")
    # Quoted examples/code are not explicit instructions. Complex Markdown is
    # intentionally unresolved rather than promoted to authority.
    fence = None
    for line in lines[:number - 1]:
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
    if quote.startswith(("    ", "\t")) or quote.lstrip().startswith((">", "```", "~~~")) or fence:
        raise CriterionOwnershipError("AMBIGUOUS_SOURCE: quoted or fenced instructions require review")
    return quote


def scope_binding(requirement, event, revision):
    quote = source_line(event, requirement["source"])
    paths = explicit_scope(quote)
    if requirement.get("path") not in paths:
        raise CriterionOwnershipError("INVALID_SCOPE_BINDING: path is outside the resolved exact set")
    request = {"eventId": event["id"], "issue": event.get("issue", {})}
    digest = "sha256:" + sha256(json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=dict).encode()).hexdigest()
    return {"version": VERSION, "allowedPaths": list(paths), "repositoryRevision": revision,
            "eventId": event["id"], "requestDigest": digest, "source": dict(requirement["source"])}


def validate_ownership(output, *, event=None, revision=None):
    """Validate partitions; source checking is repeated at trusted boundaries."""
    criteria = output["acceptanceCriteria"]
    ids = [item["id"] for item in criteria]
    if len(set(ids)) != len(ids) or len({item["text"] for item in criteria}) != len(ids):
        raise CriterionOwnershipError("DUPLICATE_CRITERION: criterion IDs and texts must be unique")
    predicates = output["planningPredicates"]
    document = {item["criterionId"] for item in predicates}
    requirements = output["evaluatorRequirements"]
    evaluator = [item["criterionId"] for item in requirements]
    unsupported = [item["criterionId"] for item in output["unsupportedCriteria"]]
    if len(set(evaluator)) != len(evaluator) or len(set(unsupported)) != len(unsupported):
        raise CriterionOwnershipError("DUPLICATE_BINDING: one disposition per criterion")
    partitions = (document, set(evaluator), set(unsupported))
    if any(a & b for index, a in enumerate(partitions) for b in partitions[index + 1:]):
        raise CriterionOwnershipError("CONFLICTING_OWNERSHIP: criterion has multiple owners")
    if set.union(*partitions) != set(ids):
        raise CriterionOwnershipError("UNOWNED_OR_UNKNOWN_CRITERION: ownership must cover exactly the declared criteria")
    insertions = {item["criterionId"]: item["requiredInsertions"] for item in output["acceptanceCriterionInsertions"]}
    for cid in (*evaluator, *unsupported):
        if insertions.get(cid):
            raise CriterionOwnershipError("CONFLICTING_OWNERSHIP: non-document criteria cannot authorize insertions")
    for item in predicates:
        if item.get("region") is None:
            raise CriterionOwnershipError("INVALID_DOCUMENT_SCOPE: document predicates require a region")
    bindings = {}
    for item in requirements:
        if item["owner"] != "PATCH_EVALUATION" or item["requirementId"] not in {PATH_REQUIREMENT, "DIFF_CHECK_PASSES"}:
            raise CriterionOwnershipError("UNSUPPORTED_VERIFICATION: unknown evaluator requirement")
        try:
            exact_path(item["path"])
        except PlanningEvidenceError as error:
            raise CriterionOwnershipError("INVALID_SCOPE_BINDING: unsafe path") from error
        if event is None:
            continue
        if item["requirementId"] == PATH_REQUIREMENT:
            bindings[item["criterionId"]] = scope_binding(item, event, revision)
        else:
            quote = source_line(event, item["source"])
            if not re.fullmatch(r"\s*(?:[-*+]\s+)?(?:Run |Ensure )?`?git diff --check`?(?: passes)?\.?\s*", quote, re.I):
                raise CriterionOwnershipError("UNREQUESTED_CHECK: source does not explicitly request git diff --check")
    return bindings
