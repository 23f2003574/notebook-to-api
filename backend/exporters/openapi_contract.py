"""Compare a compile-time OpenAPI document with the one a running generated app serves.

Used by CI (and available to operators) to catch unintended drift between `openapi.json` written at compile time and
`/openapi.json` served at runtime. Ordering and runtime-only documentation text (titles, descriptions) are not drift;
operations, authentication, status codes, and request fields (names, requiredness, types, defaults) are.
"""
from __future__ import annotations

from typing import Any

IGNORED_KEYS = frozenset({"title", "description"})


def _strip(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip(v) for k, v in node.items() if k not in IGNORED_KEYS}
    if isinstance(node, list):
        return [_strip(v) for v in node]
    return node


def _resolve(doc: dict, node: Any) -> Any:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 20:
        node = doc.get("components", {}).get("schemas", {}).get(node["$ref"].rsplit("/", 1)[1], {})
        seen += 1
    return node


def request_contract(doc: dict, operation: dict) -> dict | None:
    body = operation.get("requestBody")
    if body is None:
        return None
    schema = _resolve(doc, body.get("content", {}).get("application/json", {}).get("schema", {}))
    return {"required": sorted(schema.get("required", [])), "properties": _strip(schema.get("properties", {})),
            "body_required": bool(body.get("required"))}


def compare_contracts(static: dict, live: dict, allowed: frozenset[tuple[str, str]] = frozenset()) -> list[str]:
    """Human-readable drift findings (empty when the contracts agree). `allowed` holds (path, aspect) pairs that are
    intentionally different, where aspect is one of: "security", "responses", "request"."""
    findings: list[str] = []
    for path, item in sorted(static.get("paths", {}).items()):
        live_item = live.get("paths", {}).get(path)
        if live_item is None:
            findings.append(f"{path}: declared at compile time but not served by the running app")
            continue
        for method, operation in sorted(item.items()):
            other = live_item.get(method)
            if other is None:
                findings.append(f"{method.upper()} {path}: method missing at runtime")
                continue
            if operation.get("security") != other.get("security") and (path, "security") not in allowed:
                findings.append(f"{method.upper()} {path}: authentication differs: {operation.get('security')} vs {other.get('security')}")
            statuses, live_statuses = set(operation.get("responses", {})), set(other.get("responses", {}))
            if statuses != live_statuses and (path, "responses") not in allowed:
                findings.append(f"{method.upper()} {path}: status codes differ: compile-time-only {sorted(statuses - live_statuses)}, runtime-only {sorted(live_statuses - statuses)}")
            expected, actual = request_contract(static, operation), request_contract(live, other)
            if expected != actual and (path, "request") not in allowed:
                findings.append(f"{method.upper()} {path}: request contract differs\n    compile-time: {expected}\n    runtime:      {actual}")
    return findings
