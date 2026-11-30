"""An OpenAPI 3.1 document built at compile time from the notebook's analysed functions.

SDK generation and API-gateway import need the contract, not the running app. The compiled app can only
produce its own schema by importing the notebook, which needs every library the notebook imports; this builder
uses the signatures, annotations and docstrings the compiler already extracted, so it works anywhere. Type
annotations it cannot express (a DataFrame, a custom class) become an unconstrained schema marked
``x-unsupported-type`` instead of being dropped silently, and the compile reports them. The output is
deterministic: the same functions give the same bytes."""
from __future__ import annotations

import re
from typing import Any

GENERATED_BY = "compile-time analysis"
_SCALARS = {"int": {"type": "integer"}, "float": {"type": "number"}, "str": {"type": "string"},
            "bool": {"type": "boolean"}, "bytes": {"type": "string", "format": "byte"}, "None": {"type": "null"},
            "NoneType": {"type": "null"}, "Any": {}, "object": {}, "dict": {"type": "object"}, "Dict": {"type": "object"},
            "list": {"type": "array"}, "List": {"type": "array"}, "tuple": {"type": "array"}, "Tuple": {"type": "array"},
            "set": {"type": "array", "uniqueItems": True}, "Set": {"type": "array", "uniqueItems": True}}


def _split_top(text: str, sep: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for char in text:
        depth += char == "["
        depth -= char == "]"
        if char == sep and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    parts.append(current.strip())
    return parts


def _json_safe(value: Any) -> bool:
    """Whether `value` can be written to JSON (bytes, sets and the like cannot, and are left out)."""
    import json

    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def type_schema(annotation: Any, unsupported: set[str] | None = None) -> dict:
    """The JSON Schema for a Python annotation given as text; unknown types are unconstrained and flagged."""
    text = str(annotation or "Any").strip().strip("'\"")
    unions = _split_top(text, "|")
    if len(unions) > 1:
        return _any_of([type_schema(part, unsupported) for part in unions])
    match = re.fullmatch(r"(?:typing\.)?(\w+)\[(.*)\]", text)
    if match:
        name, inner = match.groups()
        args = _split_top(inner, ",")
        if name in ("Optional", "Union"):
            return _any_of([type_schema(a, unsupported) for a in args] + ([{"type": "null"}] if name == "Optional" else []))
        if name in ("list", "List", "set", "Set", "Sequence", "Iterable"):
            return {**_SCALARS.get(name, {"type": "array"}), "items": type_schema(args[0], unsupported)}
        if name in ("dict", "Dict", "Mapping"):
            return {"type": "object", "additionalProperties": type_schema(args[-1], unsupported)}
        if name in ("tuple", "Tuple"):
            if len(args) == 2 and args[1] == "...":
                return {"type": "array", "items": type_schema(args[0], unsupported)}
            return {"type": "array", "prefixItems": [type_schema(a, unsupported) for a in args],
                    "minItems": len(args), "maxItems": len(args)}
        if name == "Literal":
            return {"enum": [a.strip("'\"") for a in args]}
    bare = text.removeprefix("typing.")
    if bare in _SCALARS:
        return dict(_SCALARS[bare])
    if unsupported is not None:
        unsupported.add(text)
    return {"x-unsupported-type": text}


def _any_of(options: list[dict]) -> dict:
    unique = []
    for option in options:
        if option not in unique:
            unique.append(option)
    return unique[0] if len(unique) == 1 else {"anyOf": unique}


def build_static_openapi(functions: list[dict], title: str = "Notebook API", version: str = "1.0.0",
                         tags: dict[str, str] | None = None, deprecated: dict[str, Any] | None = None) -> tuple[dict, list[str]]:
    """(document, sorted unsupported annotations). `tags` maps function name to its tag, `deprecated` is the
    compiler's {name: reason} mapping."""
    unsupported: set[str] = set()
    paths: dict[str, dict] = {}
    for func in functions:
        name = func["name"]
        props, required = {}, []
        for arg in func.get("args", []):
            if arg.get("kind") in ("var_positional", "var_keyword"):
                continue
            schema = type_schema(arg.get("type"), unsupported)
            if arg.get("description"):
                schema["description"] = arg["description"]
            if arg.get("has_default") and arg.get("default_is_literal", True) and _json_safe(arg.get("default")):
                schema["default"] = arg.get("default")
            props[arg["name"]] = schema
            if not arg.get("has_default"):
                required.append(arg["name"])
        body = {"type": "object", "properties": props, "required": required}
        doc = (func.get("docstring") or "").strip()
        operation: dict[str, Any] = {
            "operationId": name, "summary": doc.splitlines()[0] if doc else name,
            "tags": [(tags or {}).get(name, "General")],
            "requestBody": {"required": bool(required), "content": {"application/json": {"schema": body}}},
            "responses": {"200": {"description": "Successful Response", "content": {"application/json": {
                "schema": {"type": "object", "properties": {"result": type_schema(func.get("return_type"), unsupported)}}}}}},
        }
        if doc:
            operation["description"] = doc
        if deprecated and name in deprecated:
            operation["deprecated"] = True
        paths[f"/{name}"] = {"post": operation}
    document = {"openapi": "3.1.0", "info": {"title": title, "version": version, "x-generated-by": GENERATED_BY},
                "paths": paths}
    return document, sorted(unsupported)
