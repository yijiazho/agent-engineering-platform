"""Bounded, redacted structural summary of a rejected Agent proposal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any


MAX_SUMMARY_CHARS = 4096
_MAX_FIELDS = 48
_MAX_IDENTIFIERS = 48
_MAX_DEPTH = 3
_IDENTIFIER_KEY_HINTS = frozenset({
    "id", "criterionid", "name", "kind", "type", "disposition", "classification",
    "artifacttype", "requirementid",
})
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _kind(value: Any) -> str:
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if value is None:
        return "null"
    return type(value).__name__


def _describe(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return _kind(value)
    if isinstance(value, Mapping):
        keys = sorted(str(key) for key in value)[:_MAX_FIELDS]
        return {
            "type": "object",
            "fields": keys[:24],
            "fieldCount": len(value),
        }
    if isinstance(value, (list, tuple)):
        item_kinds = sorted({_kind(item) for item in value})
        entry: dict[str, Any] = {
            "type": "array",
            "count": len(value),
            "itemTypes": item_kinds[:8],
        }
        first_objects = [item for item in value if isinstance(item, Mapping)]
        if first_objects:
            nested_fields = sorted({
                str(key) for item in first_objects[:8] for key in item
            })
            entry["itemFields"] = nested_fields[:24]
        return entry
    if isinstance(value, str):
        return {"type": "string", "length": len(value)}
    return {"type": _kind(value)}


def _collect_identifiers(
    value: Any, found: set[str], depth: int = 0
) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            if (
                name.casefold() in _IDENTIFIER_KEY_HINTS
                and isinstance(item, str)
                and _IDENTIFIER_PATTERN.fullmatch(item)
            ):
                if len(found) < _MAX_IDENTIFIERS:
                    found.add(item)
            _collect_identifiers(item, found, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value[:_MAX_FIELDS]:
            _collect_identifiers(item, found, depth + 1)


def summarize_rejected_proposal(value: Any) -> str:
    """Return a bounded JSON summary of structure, counts and identifiers.

    Free text, repository content and arbitrary string values are never copied
    into the summary; only key structure, collection counts, value type/shape
    and identifier-shaped values are retained.
    """

    fields: dict[str, Any] = {}
    if isinstance(value, Mapping):
        for key in sorted(str(key) for key in value)[:_MAX_FIELDS]:
            fields[key] = _describe(value.get(key), 1)
    identifiers: set[str] = set()
    _collect_identifiers(value, identifiers)
    summary: dict[str, Any] = {
        "kind": _kind(value),
        "fields": fields,
        "identifiers": sorted(identifiers)[:_MAX_IDENTIFIERS],
        "redacted": True,
    }
    encoded = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    if len(encoded) > MAX_SUMMARY_CHARS:
        # Trim deterministically to stay within the failure-detail bound.
        summary["identifiers"] = summary["identifiers"][:8]
        summary["fields"] = dict(list(summary["fields"].items())[:16])
        encoded = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    return encoded[:MAX_SUMMARY_CHARS]
