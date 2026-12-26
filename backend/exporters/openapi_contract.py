"""Compare a compile-time OpenAPI document with the one a running generated app serves.

Used by CI (and available to operators) to catch unintended drift between `openapi.json` written at compile time and
`/openapi.json` served at runtime. Ordering and runtime-only documentation text (schema titles, descriptions, x- extensions) are not drift;
operations, authentication, status codes, request fields and response bodies (names compared literally, requiredness,
types, defaults, enums, nesting, array items) are.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from backend.exporters.sdk_conformance import LiveReport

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
            if value:  # `required: []` says nothing more than leaving it out
                out[key] = sorted(value)
        elif key in _NUMERIC_KEYWORDS and isinstance(value, float) and value.is_integer():
            out[key] = int(value)  # `0.0` and `0` are one limit; Pydantic and the compiler spell some limits differently
        else:
            out[key] = value
    if out.get("additionalProperties") in ({}, True):  # the empty schema (and `true`) accept anything, as leaving it out does
        del out["additionalProperties"]
    if out.get("items") == {}:  # items that may be anything say no more than leaving `items` out
        del out["items"]
    wrapped = out.get("allOf")
    if isinstance(wrapped, list) and len(wrapped) == 1 and isinstance(wrapped[0], dict):
        # `{allOf: [S], default: d}` (how a $ref is given a sibling default) means exactly `{...S, default: d}`;
        # merged only when no keyword would collide, so a real difference is still compared.
        rest = {k: v for k, v in out.items() if k != "allOf"}
        if not set(rest) & set(wrapped[0]):
            return {**wrapped[0], **rest}
    return out


_NUMERIC_KEYWORDS = frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                               "minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"})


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


_JSON_TYPES = {"string": str, "boolean": bool, "array": list, "object": dict, "null": type(None)}


def schema_violation(doc: dict, schema: Any, value: Any, where: str = "$") -> str | None:
    """The first way `value` breaks `schema` (type, enum, required, properties, items, anyOf/oneOf), or None. Only
    the keywords the generated contract uses are read; an empty schema accepts anything."""
    schema = normalize_schema(doc, schema)
    if not isinstance(schema, dict) or not schema:
        return None
    for key in ("anyOf", "oneOf"):
        if key in schema:
            if any(schema_violation(doc, option, value, where) is None for option in schema[key]):
                return None
            return f"{where}: {value!r} matches none of the {len(schema[key])} allowed forms"
    if "enum" in schema and value not in schema["enum"]:
        return f"{where}: {value!r} is not one of {schema['enum']}"
    if "const" in schema and value != schema["const"]:
        return f"{where}: {value!r} is not {schema['const']!r}"
    kind = schema.get("type")
    if isinstance(kind, list):
        if any(schema_violation(doc, {**schema, "type": option}, value, where) is None for option in kind):
            return None
        return f"{where}: expected one of {kind}, got {type(value).__name__}"
    if kind == "integer":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif kind == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif kind in _JSON_TYPES:
        ok = isinstance(value, _JSON_TYPES[kind])
    else:
        ok = True
    if not ok:
        return f"{where}: expected {kind}, got {type(value).__name__}"
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                return f"{where}: required property '{name}' is missing"
        for name, sub in schema.get("properties", {}).items():
            if name in value:
                found = schema_violation(doc, sub, value[name], f"{where}.{name}")
                if found:
                    return found
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            for name in [n for n in value if n not in schema.get("properties", {})][:50]:
                found = schema_violation(doc, extra, value[name], f"{where}.{name}")
                if found:
                    return found
    if isinstance(value, list):
        prefix = schema.get("prefixItems", [])
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            return f"{where}: has {len(value)} items, outside the documented length"
        for index, (sub, item) in enumerate(zip(prefix, value, strict=False)):
            found = schema_violation(doc, sub, item, f"{where}[{index}]")
            if found:
                return found
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value[:50]):
            if index < len(schema.get("prefixItems", [])):
                continue
            found = schema_violation(doc, schema["items"], item, f"{where}[{index}]")
            if found:
                return found
    return None


def is_service_route(path: str) -> bool:
    """A route every generated app has, as opposed to one made from a notebook function (`/tasks_total` is one)."""
    return path.split("/")[1] in {"tasks", "auth", "cache", "deprecations", "metrics"}


# How long a live check waits for a background task: the operation's own task timeout plus this margin, or the
# fallback when the contract gives none (or nonsense), never longer than the caller's task_timeout cap.
TASK_WAIT_MARGIN_SECONDS = 10.0
TASK_WAIT_FALLBACK_SECONDS = 30.0
TASK_POLL_FIRST_SECONDS = 0.1
TASK_POLL_MAX_SECONDS = 2.0


def task_wait_seconds(operation: dict | None, cap: float | None = None) -> float:
    """Seconds to wait for a task of `operation`: its x-notebook-to-api-timeout-seconds plus a margin when that is a
    positive finite number, else the fixed fallback; capped by `cap` when one is given."""
    import math

    declared = (operation or {}).get("x-notebook-to-api-timeout-seconds")
    valid = isinstance(declared, (int, float)) and not isinstance(declared, bool) and math.isfinite(declared) and declared > 0
    wait = float(declared) + TASK_WAIT_MARGIN_SECONDS if valid else TASK_WAIT_FALLBACK_SECONDS
    if cap is not None and cap > 0:
        wait = min(wait, float(cap))
    return wait


def check_live_behaviour(openapi_path: str, base_url: str, api_key: str | None = None, timeout: float = 30.0,
                         task_timeout: float | None = 600.0) -> LiveReport:
    """Call every plain POST endpoint of the running service with a payload built from the contract's own request
    schema and compare what comes back with the contract: the status must be one the operation documents, and a
    200 body must satisfy the documented response schema. A 5xx, or a background task that fails, is the notebook
    failing on the sample input: that endpoint is reported as unverified, and a service where no endpoint could be
    verified fails the check (see LiveReport). This tests behaviour, unlike comparing two OpenAPI documents.
    A background task is polled (with backoff) for as long as its operation allows it to run, see task_wait_seconds;
    `task_timeout` caps that wait, and a task still running at the cap is unverified, not failed."""
    import json

    import httpx

    from backend.exporters.sdk_conformance import LiveReport, NoSample, _sample_value

    with open(openapi_path, encoding="utf-8") as handle:
        doc = json.load(handle)
    headers = {"X-API-Key": api_key} if api_key else {}
    findings = LiveReport()
    background: list = []
    from backend import compile_cancellation

    with httpx.Client(base_url=base_url, headers=headers, timeout=timeout) as client:
        for path, methods in sorted(doc.get("paths", {}).items()):
            compile_cancellation.check()  # a cancelled release check stops between calls
            post = methods.get("post")
            if not post or "{" in path or is_service_route(path):
                continue
            body_schema = post.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
            try:
                payload = _sample_value(doc, body_schema) if body_schema else {}
            except NoSample as exc:
                findings.unverified[path] = str(exc)
                continue
            try:
                reply = client.post(path, json=payload or {})
            except httpx.HTTPError as exc:
                findings.fail(path, f"POST {path}: no answer ({type(exc).__name__}: {exc})")
                continue
            if reply.status_code in (401, 403):
                findings.append(f"POST {path}: the service rejected the API key ({reply.status_code}); set NOTEBOOK_API_KEY to a valid key")
                break
            if reply.status_code >= 500:
                findings.unverified[path] = f"HTTP {reply.status_code} on the sample input: {reply.text[:300]}"
                continue
            documented = post.get("responses", {})
            if str(reply.status_code) not in documented and "default" not in documented:
                findings.fail(path, f"POST {path}: answered {reply.status_code}, which the contract does not document")
                continue
            if reply.status_code == 200:
                schema = documented.get("200", {}).get("content", {}).get("application/json", {}).get("schema")
                try:
                    data = reply.json()
                except ValueError:
                    findings.fail(path, f"POST {path}: 200 body is not JSON")
                    continue
                found = schema_violation(doc, schema, data) if schema else None
                if found:
                    findings.fail(path, f"POST {path}: 200 body breaks the documented schema ({found})")
                elif isinstance(data, dict) and data.get("task_id") and data.get("status") == "processing":
                    background.append((path, data["task_id"]))
                else:
                    findings.verified.append(path)
            else:
                findings.fail(path, f"POST {path}: answered {reply.status_code} to a request its own contract allows ({reply.text[:160]})")
        findings += _check_service_routes(doc, client, api_key, background, findings, task_timeout)
    return findings.close()


def _check_service_routes(doc: dict, client, api_key: str | None, background: list, report: LiveReport,
                          task_timeout: float | None = 600.0) -> list[str]:
    """The routes every generated service has besides the notebook endpoints: GET routes (health, readiness, info,
    config, metrics, auth, deprecations), the path-parameter task routes, the cache clear, the API-key gate and the
    lifecycle of background tasks started by the POST pass. These are service defects, so a 5xx is reported here."""
    import time
    import uuid

    import httpx

    findings = []
    # The static contract may not list the service routes every generated app has, so they are always probed.
    paths = {path: dict(methods) for path, methods in doc.get("paths", {}).items()}
    for path in ("/health", "/ready", "/metrics", "/tasks", "/auth/status", "/uptime"):
        paths.setdefault(path, {}).setdefault("get", {})
    paths.setdefault("/tasks/{task_id}", {}).setdefault("get", {})
    paths.setdefault("/cache", {}).setdefault("delete", {})
    for path, methods in sorted(paths.items()):
        get = methods.get("get")
        if not get and get != {} or "{" in path:
            continue
        try:
            reply = client.get(path)
        except httpx.HTTPError as exc:
            findings.append(f"GET {path}: no answer ({type(exc).__name__}: {exc})")
            continue
        if reply.status_code in (401, 403):
            findings.append(f"GET {path}: the service rejected the API key ({reply.status_code})")
            continue
        if reply.status_code != 200:
            findings.append(f"GET {path}: answered {reply.status_code}, expected 200" + (f" ({reply.text[:100]})" if reply.status_code >= 500 else ""))
            continue
        schema = (get.get("responses", {}).get("200", {}).get("content", {}).get("application/json") or {}).get("schema")
        if "json" in reply.headers.get("content-type", ""):
            try:
                data = reply.json()
            except ValueError:
                findings.append(f"GET {path}: 200 body is not JSON")
                continue
            found = schema_violation(doc, schema, data) if schema else None
            if found:
                findings.append(f"GET {path}: 200 body breaks the documented schema ({found})")
            if path == "/metrics" and not isinstance(data.get("total_tasks"), int):
                findings.append("GET /metrics: no integer total_tasks counter")
    if "/tasks/{task_id}" in paths:
        reply = client.get(f"/tasks/{uuid.uuid4().hex}")
        if reply.status_code != 404:
            findings.append(f"GET /tasks/<unknown id>: answered {reply.status_code}, expected 404")
    if "delete" in paths.get("/cache", {}):
        reply = client.delete("/cache")
        if reply.status_code != 200 or "cleared" not in (reply.json() if "json" in reply.headers.get("content-type", "") else {}):
            findings.append(f"DELETE /cache: answered {reply.status_code} without a 'cleared' count")
    # The API-key gate: a real key must be required, and a wrong one refused.
    status = client.get("/auth/status") if "/auth/status" in paths else None
    if api_key and status is not None and status.status_code == 200 and status.json().get("authentication") == "enabled":
        gated = next((p for p, m in sorted(paths.items()) if "post" in m and "{" not in p and not is_service_route(p)), None)
        if gated:
            for label, headers in (("no key", {}), ("a wrong key", {"X-API-Key": api_key + "-wrong"})):
                bare = httpx.post(str(client.base_url).rstrip("/") + gated, json={}, headers=headers, timeout=client.timeout)
                if bare.status_code != 401:
                    findings.append(f"POST {gated}: answered {bare.status_code} with {label}, expected 401")
    from backend import compile_cancellation

    for path, task_id in background:
        final = None
        wait = task_wait_seconds(doc.get("paths", {}).get(path, {}).get("post"), task_timeout)
        deadline = time.monotonic() + wait
        interval = TASK_POLL_FIRST_SECONDS
        while True:
            compile_cancellation.check()
            try:
                # A poll may not outlast the cap: a service that cannot answer while its task runs leaves the task unverified.
                reply = client.get(f"/tasks/{task_id}", timeout=max(deadline - time.monotonic(), 1.0))
            except httpx.TimeoutException:
                report.unverified[path] = (f"its background task {task_id} was still running after {wait:g} s "
                                           "(the service did not answer the status poll in time)")
                break
            if reply.status_code != 200:
                findings.append(f"POST {path} started task {task_id} but GET /tasks/{{id}} answered {reply.status_code}")
                break
            final = reply.json()
            if final.get("status") in ("completed", "failed", "cancelled"):
                promised = (doc.get("paths", {}).get(path, {}).get("post") or {}).get("x-notebook-to-api-result-schema")
                broken = schema_violation(doc, promised, final.get("result")) if final["status"] == "completed" and promised else None
                if broken:  # the task "completed", but with a result its own contract does not allow
                    report.fail(path, f"POST {path}: background task {task_id} completed with a result that breaks the "
                                      f"documented result schema ({broken})")
                elif final["status"] == "completed":
                    report.verified.append(path)
                else:
                    report.unverified[path] = f"its background task {final['status']} on the sample input: {str(final.get('error', ''))[:160]}"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Not a failure: the task may well finish later, within the time its own contract allows.
                report.unverified[path] = (f"its background task {task_id} was still "
                                           f"{final.get('status') if final else 'unknown'} after {wait:g} s")
                break
            time.sleep(min(interval, remaining))
            interval = min(interval * 1.5, TASK_POLL_MAX_SECONDS)
    if background and "/tasks" in paths:
        listing = client.get("/tasks")
        if listing.status_code == 200 and not isinstance(listing.json().get("completed_tasks", 0), int):
            findings.append("GET /tasks: completed_tasks is not a count")
    return findings
