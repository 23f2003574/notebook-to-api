"""How a float *result* appears in the contract, given what NOTEBOOK_API_NON_FINITE makes of NaN and infinity.

JSON has no such numbers, so the app sends null (the default), one of the strings "NaN", "Infinity" and "-Infinity",
or refuses ("strict"). The published result schema says so, at any depth. Request fields and integers are unaffected:
a model used both as input and in a result gets a separate `<Name>Output` schema for the result.

These functions build the compile-time openapi.json and are copied as they are into every generated app, which is why
they use nothing but their own arguments.
"""
import json


def _nb_result_number(schema, mode):
    """`schema`, somewhere inside a result, with every number allowing the app's stand-in for a non-finite one, and
    every bytes value (base64 in a request) described as it is sent: UTF-8 text, or a data: URI."""
    if isinstance(schema, list):
        return [_nb_result_number(item, mode) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if schema.get("type") == "string" and schema.get("contentEncoding") == "base64":
        sent = {key: value for key, value in schema.items() if key not in ("format", "contentEncoding")}
        sent["description"] = ("Bytes, sent as UTF-8 text when they decode as UTF-8, otherwise as a data: URI "
                                "(data:<mime>;base64,<base64>); not plain base64.")
        return sent
    extra = {"type": "null"} if mode == "null" else {"type": "string", "enum": ["NaN", "Infinity", "-Infinity"]}
    out = {}
    for key, value in schema.items():
        if key in ("properties", "$defs", "patternProperties") and isinstance(value, dict):
            out[key] = {name: _nb_result_number(sub, mode) for name, sub in value.items()}
        elif key in ("items", "additionalProperties", "prefixItems", "allOf"):
            out[key] = _nb_result_number(value, mode)
        elif key in ("anyOf", "oneOf") and isinstance(value, list):
            options = []
            for option in value:
                changed = _nb_result_number(option, mode)
                is_number = isinstance(option, dict) and option.get("type") == "number"
                options += changed["anyOf"] if is_number and "anyOf" in changed else [changed]
            seen = [option for index, option in enumerate(options) if option not in options[:index]]
            if extra["type"] == "string" and {"type": "string"} in seen:
                seen = [option for option in seen if option != extra]
            if {"type": "null"} in seen:  # last, as everywhere else in the contract
                seen = [option for option in seen if option != {"type": "null"}] + [{"type": "null"}]
            out[key] = seen
        else:
            out[key] = value
    if mode in ("null", "string") and schema.get("type") == "number" and "enum" not in schema and "const" not in schema:
        outer = {key: out.pop(key) for key in ("title", "description", "default", "examples", "deprecated") if key in out}
        return {"anyOf": [out, extra], **outer}
    return out


def _nb_schema_refs(node, components, found):
    """The names of every component schema `node` leads to, added to `found`."""
    if isinstance(node, list):
        for item in node:
            _nb_schema_refs(item, components, found)
    elif isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            name = ref.rsplit("/", 1)[-1]
            if name in components and name not in found:
                found.add(name)
                _nb_schema_refs(components[name], components, found)
        for key, value in node.items():
            if key not in ("example", "examples", "default", "enum", "const"):
                _nb_schema_refs(value, components, found)
    return found


def _nb_non_finite_results(document, mode):
    """Apply the policy to the result schemas of every notebook endpoint in `document`, in place. Bytes are published
    in the request form (base64, as _decode_b64_bytes reads them) everywhere, then in their sent form in results."""

    def as_request_bytes(node):
        if isinstance(node, list):
            return [as_request_bytes(item) for item in node]
        if not isinstance(node, dict):
            return node
        out = {key: as_request_bytes(value) if key not in ("example", "examples", "default", "enum", "const") else value
               for key, value in node.items()}
        if out.get("type") == "string" and (out.get("format") == "binary" or out.get("contentMediaType") == "application/octet-stream"):
            out = {key: value for key, value in out.items() if key != "contentMediaType"}
            out.update({"format": "byte", "contentEncoding": "base64"})
        return out

    document["components"] = as_request_bytes(document.get("components") or {})
    document["paths"] = as_request_bytes(document.get("paths") or {})
    components = document.setdefault("components", {}).setdefault("schemas", {})
    holders, inputs = [], set()
    for item in document.get("paths", {}).values():
        operation = item.get("post") if isinstance(item, dict) else None
        if not isinstance(operation, dict):
            continue
        _nb_schema_refs(operation.get("requestBody", {}), components, inputs)
        if operation.get("operationId") is None:
            continue
        if "x-notebook-to-api-result-schema" in operation:
            holders.append((operation, "x-notebook-to-api-result-schema"))
        success = (operation.get("responses", {}).get("200", {}).get("content") or {}).get("application/json", {}).get("schema")
        if isinstance(success, dict) and "result" in (success.get("properties") or {}):
            holders.append((success["properties"], "result"))
    outputs = set()
    for holder, key in holders:
        _nb_schema_refs(holder[key], components, outputs)
    changed = {name: _nb_result_number(components[name], mode) for name in sorted(outputs)}
    affected = {name for name in changed if changed[name] != components[name]}
    while True:  # a model holding an affected model is affected too, but only when it needs a new name to refer to
        renamed = affected & inputs
        more = {name for name in outputs - affected if _nb_schema_refs(components[name], components, set()) & renamed}
        if not more:
            break
        affected |= more
    names = {}
    for name in sorted(affected & inputs):
        candidate = name + "Output"
        while candidate in components or candidate in names.values():
            candidate += "_"
        names[name] = candidate

    def point(node):
        if isinstance(node, list):
            return [point(value) for value in node]
        if not isinstance(node, dict):
            return node
        return {key: "#/components/schemas/" + names[value.rsplit("/", 1)[-1]]
                if key == "$ref" and isinstance(value, str) and value.rsplit("/", 1)[-1] in names
                and value.startswith("#/components/schemas/") else point(value) for key, value in node.items()}

    for name in sorted(affected):
        schema = point(changed[name])
        if name in names and schema.get("title") == name:
            schema["title"] = names[name]
        components[names.get(name, name)] = json.loads(json.dumps(schema, default=str))
    for holder, key in holders:
        holder[key] = point(_nb_result_number(holder[key], mode))
    document["components"]["schemas"] = dict(sorted(components.items()))
    return document
