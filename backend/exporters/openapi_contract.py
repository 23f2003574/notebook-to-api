"""Compare a compile-time OpenAPI document with the one a running generated app serves.

Used by CI (and available to operators) to catch unintended drift between `openapi.json` written at compile time and
`/openapi.json` served at runtime. Ordering and runtime-only documentation text (schema titles, descriptions, x- extensions) are not drift;
operations, authentication, status codes, request fields and response bodies (names compared literally, requiredness,
types, defaults, enums, nesting, array items) are.
"""
from __future__ import annotations

from typing import Any

ANNOTATION_KEYS = frozenset({"title", "description"})
# Keys whose value maps *names chosen by the notebook author* to schemas: the keys are literal data, not annotations.
_NAME_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions"})
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_VALUES = frozenset({"items", "additionalProperties", "not", "contains", "propertyNames"})
_PLAIN_DATA = frozenset({"default", "enum", "const", "example", "examples"})


def _target(doc: dict, ref: str) -> Any:
    node: Any = doc
    for part in ref.lstrip("#/").split("/"):
        node = node.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(node, dict) else {}
    return node


def normalize_schema(doc: dict, node: Any, stack: tuple[str, ...] = ()) -> Any:
    """Dereference `$ref`s (cycle-safe) and drop only annotation keywords found in schema positions, so a property,
    parameter or field literally named `title` or `description` is still compared."""
    if isinstance(node, list):
        return [normalize_schema(doc, v, stack) for v in node]
    if not isinstance(node, dict):
        return node
    if isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in stack:
            return {"$cycle": ref.rsplit("/", 1)[-1]}
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        merged = {**_target(doc, ref), **siblings} if isinstance(_target(doc, ref), dict) else siblings
        return normalize_schema(doc, merged, (*stack, ref))
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in ANNOTATION_KEYS or key.startswith("x-"):  # documentation and vendor extensions (x-unsupported-type)
            continue
        if key in _NAME_MAPS and isinstance(value, dict):
            out[key] = {name: normalize_schema(doc, sub, stack) for name, sub in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [normalize_schema(doc, sub, stack) for sub in value]
        elif key in _SCHEMA_VALUES:
            out[key] = normalize_schema(doc, value, stack)
        elif key == "required" and isinstance(value, list):
            out[key] = sorted(value)
        else:
            out[key] = value
    return out


def _json_schema(doc: dict, content: dict) -> Any:
    return normalize_schema(doc, content.get("application/json", {}).get("schema", {}))


def request_contract(doc: dict, operation: dict) -> dict | None:
    body = operation.get("requestBody")
    if body is None:
        return None
    schema = _json_schema(doc, body.get("content", {}))
    return {"required": sorted(schema.get("required", [])) if isinstance(schema, dict) else [],
            "properties": schema.get("properties", {}) if isinstance(schema, dict) else {},
            "body_required": bool(body.get("required"))}


# The framework's own validation-error schema gains fields between FastAPI/pydantic releases; the contract is only that
# the 422 body *is* that schema, not its release-specific shape.
_FRAMEWORK_SCHEMAS = frozenset({"HTTPValidationError", "ValidationError"})


def _response_schema(doc: dict, schema: Any) -> Any:
    ref = schema.get("$ref") if isinstance(schema, dict) else None
    if isinstance(ref, str) and ref.rsplit("/", 1)[-1] in _FRAMEWORK_SCHEMAS:
        return {"$framework": ref.rsplit("/", 1)[-1]}
    return normalize_schema(doc, schema)


def response_contract(doc: dict, operation: dict) -> dict[str, Any]:
    """Per status code: the content types served and each one's fully dereferenced schema."""
    contract: dict[str, Any] = {}
    for status, response in operation.get("responses", {}).items():
        response = response if isinstance(response, dict) else {}
        content = response.get("content", {}) if isinstance(response.get("content"), dict) else {}
        contract[str(status)] = {ctype: _response_schema(doc, (media or {}).get("schema", {}))
                                 for ctype, media in sorted(content.items())}
    return contract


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
            expected_responses, actual_responses = response_contract(static, operation), response_contract(live, other)
            for status in sorted(set(expected_responses) & set(actual_responses)):
                if expected_responses[status] != actual_responses[status] and (path, "responses") not in allowed:
                    findings.append(f"{method.upper()} {path}: response body for {status} differs\n    compile-time: {expected_responses[status]}\n    runtime:      {actual_responses[status]}")
            expected, actual = request_contract(static, operation), request_contract(live, other)
            if expected != actual and (path, "request") not in allowed:
                findings.append(f"{method.upper()} {path}: request contract differs\n    compile-time: {expected}\n    runtime:      {actual}")
    return findings
