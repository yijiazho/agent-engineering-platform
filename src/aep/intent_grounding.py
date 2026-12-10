"""Controller-owned request anchors and bounded Context Builder materialization."""

from __future__ import annotations

from hashlib import sha256

from aep.context_builder import ContextInputValidationError, RequiredContextError
from aep.intent_contracts import canonical_bytes, content_digest
from aep.planning_evidence import _region_span, PlanningEvidenceInspectionError
from aep.python_definitions import DefinitionLimits, DefinitionQuery, decode_source, source_lines
from aep.repository_knowledge import FileQuery


def request_sources(event):
    issue = (event or {}).get("issue", {})
    if not isinstance(issue.get("title"), str) or not (issue.get("body") is None or isinstance(issue.get("body"), str)):
        raise ContextInputValidationError("intent request requires an issue title and body")
    request = {key: issue.get(key) for key in ("title", "body")}
    if len(canonical_bytes(request)) > 524288:
        raise ContextInputValidationError("intent request exceeds byte ceiling")
    units = []
    field = "body" if (request["body"] or "").strip() else "title"
    offset = 0
    for line in request[field].splitlines(keepends=True):
        quote = line.rstrip("\r\n")
        if quote.strip():
            if len(units) >= 128 or len(quote) > 4096:
                raise ContextInputValidationError("intent source units exceed contract bounds")
            location = f"issue.{field}:chars:{offset}:{offset + len(quote)}"
            identity = content_digest({"request": request, "location": location})[7:31]
            units.append({"id": "source-" + identity, "location": location, "quote": quote})
        offset += len(line)
    if not 1 <= len(units) <= 128 or any(len(item["quote"]) > 4096 for item in units):
        raise ContextInputValidationError("intent source units exceed contract bounds")
    return {"requestDigest": content_digest(request), "sources": units}


def target_id(request):
    return "target-" + content_digest(request)[7:31]


def materialize_grounding(knowledge, reader, revision, snapshot, config, requests):
    """Read complete bounded blobs, then derive units; never infer write grants."""
    if reader is None:
        raise RequiredContextError("intent grounding requires a revision-bound reader")
    unique = {canonical_bytes(item): dict(item) for item in requests}
    if len(unique) > config["maxTargets"]:
        raise RequiredContextError("intent grounding target ceiling exceeded")
    targets, units, omissions = [], [], []
    blobs = {}
    inspected = 0
    for request in sorted(unique.values(), key=lambda item: canonical_bytes(item)):
        path, kind, selector = request["path"], request["kind"], request["selector"]
        identity = target_id(request)
        try:
            matches = knowledge.lookup_file(FileQuery(path))
            if any(m.provenance.repository_revision != revision or m.provenance.snapshot_version != snapshot or
                   m.provenance.source.path != path
                   for m in matches) or len(matches) > 1:
                raise ContextInputValidationError("intent grounding revision/snapshot mismatch")
            if not matches:
                if kind == "ABSENT_FILE" and reader.verify_absent(path, revision):
                    targets.append({"id": identity, "path": path, "unitKind": "ABSENT_FILE",
                        "selector": None, "preimageDigest": None, "span": None,
                        "complete": True, "sourceId": "repository-reader"})
                    units.append({"targetId": identity, "text": ""})
                else:
                    omissions.append({"path": path, "reason": "UNRESOLVED"})
                continue
            if kind == "ABSENT_FILE":
                omissions.append({"path": path, "reason": "AMBIGUOUS"})
                continue
            if path not in blobs:
                ceiling = min(config["maxFileBytes"], config["maxTotalBytes"] - inspected)
                if ceiling <= 0:
                    omissions.append({"path": path, "reason": "BYTE_LIMIT"})
                    continue
                observed = reader.inspect(path, revision, max_bytes=ceiling,
                    strategy="COMPLETE_BLOB_SCAN", status_scan_bytes=ceiling)
                raw = observed.content.encode("utf-8")
                if (len(raw) != observed.blob_size or len(raw) != observed.inspected_bytes or
                        len(raw) > ceiling or sha256(raw).hexdigest() != observed.blob_sha256 or b"\0" in raw):
                    raise ContextInputValidationError("intent grounding incomplete/stale blob")
                blobs[path] = observed.content
                inspected += len(raw)
            content = blobs[path]
            start, end = 0, len(content)
            unit_kind = "FILE"
            if kind in {"MARKDOWN_SECTION", "MARKDOWN_FENCE"}:
                start, end, _, _ = _region_span(content, {"kind": kind, "name": selector})
                unit_kind = "DOCUMENT_SECTION"
            elif kind == "DEFINITION":
                limits = DefinitionLimits(max_results=2, max_definition_bytes=config["maxFileBytes"],
                    max_total_bytes=config["maxTotalBytes"])
                response = knowledge.lookup_definitions(DefinitionQuery((selector,), "QUALIFIED_NAME", path, limits))
                if response.repository_revision != revision or response.snapshot_version != snapshot:
                    raise ContextInputValidationError("intent definition snapshot mismatch")
                if response.truncated or len(response.results) != 1:
                    omissions.append({"path": path, "reason": "AMBIGUOUS" if response.results else "UNRESOLVED"})
                    continue
                result = response.results[0]
                if result.provenance.repository_revision != revision or result.provenance.snapshot_version != snapshot:
                    raise ContextInputValidationError("intent definition provenance mismatch")
                # The indexer strips a UTF-8 BOM when decoding definition text.
                # Keep physical blob offsets separate from that source identity.
                lines = source_lines(decode_source(content.encode("utf-8")))
                blob_lines = source_lines(content)
                source = result.provenance.source
                if (source.path != path or not 1 <= source.start_line <= source.end_line <= len(lines) or
                        result.attributes["qualified_name"] != selector):
                    raise ContextInputValidationError("intent definition identity mismatch")
                start = sum(len(line) for line in blob_lines[:source.start_line - 1])
                end = sum(len(line) for line in blob_lines[:source.end_line])
                if source.start_line == 1 and content.startswith("\ufeff"):
                    start += 1
                definition_source = "".join(lines[source.start_line - 1:source.end_line])
                if (result.attributes["blob_digest"] != content_digest(content.encode()) or
                        result.attributes["source_digest"] != content_digest(definition_source.encode("utf-8"))):
                    raise ContextInputValidationError("intent definition digest mismatch")
                unit_kind = "DEFINITION"
            span = {"startByte": len(content[:start].encode()), "endByte": len(content[:end].encode())}
            targets.append({"id": identity, "path": path, "unitKind": unit_kind, "selector": selector,
                "preimageDigest": content_digest(content.encode()), "span": span,
                "complete": True, "sourceId": "repository-reader"})
            units.append({"targetId": identity, "text": content[start:end]})
        except PlanningEvidenceInspectionError as error:
            reason = error.metadata.get("reason", "UNREADABLE")
            if reason in {"REVISION_MISMATCH", "PREIMAGE_MISMATCH"}:
                raise ContextInputValidationError("intent reader revision/preimage mismatch") from error
            mapped = "BYTE_LIMIT" if "LIMIT" in reason else "AMBIGUOUS" if "AMBIGUOUS" in reason else "UNRESOLVED"
            omissions.append({"path": path, "reason": mapped})
        except (UnicodeError, OSError):
            omissions.append({"path": path, "reason": "UNREADABLE"})
    omissions = [dict(item) for item in {canonical_bytes(o): o for o in omissions}.values()]
    return {"targets": targets, "units": units, "omissions": omissions,
        "snapshotDigest": content_digest({"revision": revision, "snapshot": snapshot,
            "targets": targets, "omissions": omissions}), "inspectedBytes": inspected}
