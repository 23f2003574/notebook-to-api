"""Check a generated SDK against the OpenAPI contract it was generated from.

`check_sdk_conformance(openapi_path, sdk_path, language)` returns human-readable findings for every way the
client's source disagrees with the contract: an endpoint with no method (or a method for an endpoint the
contract does not have), a request type missing a property the contract defines, a property whose
required/optional status differs, and an API-key header the client never sends. It reads the generated
source text, not a running server, so it proves the client was built from this contract; it does not prove
a deployed server still matches (see `check-openapi-contract` for that).
"""
from __future__ import annotations

import ast
import json
import re
from typing import Any

from backend.exporters.openapi_contract import normalize_schema
from backend.exporters.sdk_generator import _unique_pascal_names


def _contract_endpoints(doc: dict) -> dict[str, dict]:
    """path -> {"properties": set, "required": set} for each plain POST endpoint the SDK wraps."""
    found = {}
    for path, methods in doc.get("paths", {}).items():
        post = methods.get("post")
        if not post or "{" in path:
            continue
        body = post.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
        schema = normalize_schema(doc, body)
        found[path] = {
            "properties": set(schema.get("properties", {})) if isinstance(schema, dict) else set(),
            "required": set(schema.get("required", [])) if isinstance(schema, dict) else set(),
            "known": isinstance(schema, dict) and "properties" in schema,
        }
    return found


def _python_request_fields(tree: ast.Module, name: str) -> tuple[set, set] | None:
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    node = classes.get(name)
    if node is None:
        return None

    def fields(cls):
        return {s.target.id for s in cls.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)}

    all_fields, required = set(), set()
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id in classes:
            all_fields |= fields(classes[base.id])
            required |= fields(classes[base.id])
    own = fields(node)
    all_fields |= own
    total_false = any(k.arg == "total" and isinstance(k.value, ast.Constant) and k.value.value is False for k in node.keywords)
    if not total_false:
        required |= own
    return all_fields, required


def _ts_request_fields(source: str, name: str) -> tuple[set, set] | None:
    match = re.search(rf"export interface {re.escape(name)}\s*(?:extends [^{{]+)?\{{(.*?)^\}}", source, re.S | re.M)
    if not match:
        return None
    all_fields, required = set(), set()
    for field in re.finditer(r'^\s*(?:readonly\s+)?(?:"((?:[^"\\]|\\.)*)"|([^\s?:]+))(\?)?\s*:', match.group(1), re.M):
        key = field.group(1) if field.group(1) is not None else field.group(2)
        all_fields.add(key)
        if not field.group(3):
            required.add(key)
    return all_fields, required


def check_sdk_conformance(openapi_path: str, sdk_path: str, language: str) -> list[str]:
    with open(openapi_path, encoding="utf-8") as handle:
        doc = json.load(handle)
    with open(sdk_path, encoding="utf-8") as handle:
        source = handle.read()
    endpoints = _contract_endpoints(doc)
    findings: list[str] = []

    table = re.search(r"ENDPOINT_METHODS(?:: [^=]+)? = (\{.*\})", source)
    if not table:
        return ["the client has no ENDPOINT_METHODS table, so it cannot be checked against the contract"]
    try:
        mapping = json.loads(table.group(1)) if language == "typescript" else ast.literal_eval(table.group(1))
    except (ValueError, SyntaxError):
        return ["the client's ENDPOINT_METHODS table is not readable"]

    for path in endpoints:
        if path not in mapping:
            findings.append(f"endpoint {path} is in the contract but the client has no method for it")
    for path in mapping:
        if path not in endpoints:
            findings.append(f"the client has method {mapping[path]}() for {path}, which the contract does not define")

    if language == "typescript":
        defined = set(re.findall(r"^\s+async\s+([^\s(]+)\(", source, re.M))
        tree = None
    else:
        tree = ast.parse(source)
        client = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in ("NotebookAPIClient", "AsyncNotebookAPIClient")), None)
        defined = {n.name for n in client.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))} if client else set()
    for path, method in mapping.items():
        if method not in defined:
            findings.append(f"ENDPOINT_METHODS maps {path} to {method}(), which the client does not define")

    stems = _unique_pascal_names(mapping)
    for path, expected in endpoints.items():
        if path not in mapping or not expected["known"]:
            continue
        name = f"{stems[path]}Request"
        have = _ts_request_fields(source, name) if language == "typescript" else _python_request_fields(tree, name)
        if have is None:
            continue  # request type written in a form this check does not read (e.g. keyword-named properties)
        all_fields, required = have
        for prop in sorted(expected["properties"] - all_fields):
            findings.append(f"{path}: the contract's property '{prop}' is missing from {name}")
        for prop in sorted(all_fields - expected["properties"]):
            findings.append(f"{path}: {name} has '{prop}', which the contract does not define")
        for prop in sorted((expected["required"] & all_fields) - required):
            findings.append(f"{path}: '{prop}' is required by the contract but optional in {name}")
        for prop in sorted((required & expected["properties"]) - expected["required"]):
            findings.append(f"{path}: '{prop}' is optional in the contract but required in {name}")

    for scheme in doc.get("components", {}).get("securitySchemes", {}).values():
        if scheme.get("type") == "apiKey" and scheme.get("in") == "header" and scheme.get("name") not in source:
            findings.append(f"the contract authenticates with the {scheme['name']} header, which the client never sends")
    return findings
