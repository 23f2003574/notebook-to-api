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

from backend import compile_cancellation
from backend.exporters.openapi_contract import _target, normalize_schema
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
    # An index signature (`[key: string]: unknown`, the body of a request without parameters) names no field.
    for field in re.finditer(r'^\s*(?:readonly\s+)?(?:"((?:[^"\\]|\\.)*)"|([^\s?:\[]+))(\?)?\s*:', match.group(1), re.M):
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


def check_sdk_package_conformance(openapi_path: str, package_dir: str) -> list[str]:
    """check_sdk_conformance for every client module of a generated installable package."""
    from pathlib import Path

    findings = []
    clients = 0
    for path in sorted(Path(package_dir).rglob("*")):
        if path.suffix not in (".py", ".ts") or not path.is_file() or "node_modules" in path.parts or path.name.endswith(".d.ts"):
            continue
        if not re.search(r"ENDPOINT_METHODS(?:: [^=]+)? = \{", path.read_text(encoding="utf-8")):
            continue
        clients += 1
        found = check_sdk_conformance(openapi_path, str(path), "typescript" if path.suffix == ".ts" else "python")
        findings += [f"{path.relative_to(package_dir)}: {finding}" for finding in found]
    return findings if clients else ["the package holds no client with an ENDPOINT_METHODS table"]


class LiveReport(list):
    """What a live check found wrong (the list itself; empty means nothing), and how much it really checked.

    `verified` holds the endpoints that answered as documented; `unverified` maps the others to why nothing could be
    concluded, normally because the notebook function failed on the made-up sample input. When endpoints exist and
    none could be verified, that is itself a finding: a service where every call fails must not pass."""

    def __init__(self) -> None:
        super().__init__()
        self.verified: list[str] = []
        self.unverified: dict[str, str] = {}
        self.failed: list[str] = []  # endpoints that answered against their contract

    def fail(self, path: str, finding: str) -> None:
        """Record a finding about one endpoint, so the summary counts that endpoint as checked and broken."""
        self.append(finding)
        if path not in self.failed:
            self.failed.append(path)

    def close(self) -> LiveReport:
        if not self and not self.verified:
            if self.unverified:
                self.append(f"no endpoint could be verified: none of the {len(self.unverified)} called answered successfully ("
                            + "; ".join(f"{path}: {reason}" for path, reason in self.unverified.items()) + ")")
            else:
                self.append("the contract has no endpoint to call, so nothing was verified")
        return self

    def summary(self) -> str:
        failed = [path for path in self.failed if path not in self.verified]
        total = len(set(self.verified) | set(self.unverified) | set(failed))
        text = f"{len(set(self.verified))} of {total} endpoint(s) verified"
        if failed:
            text += f"; {len(failed)} answered against the contract: " + ", ".join(failed)
        if self.unverified:
            text += "; NOT verified: " + "; ".join(f"{path} ({reason})" for path, reason in self.unverified.items())
        return text


class NoSample(ValueError):
    """No valid sample input can be made up for a schema, so its endpoint cannot be checked."""


_FORMAT_SAMPLES = {
    "date": "2024-01-15", "date-time": "2024-01-15T12:00:00", "time": "12:00:00", "duration": "PT1M",
    "uuid": "12345678-1234-4234-8234-123456789abc", "byte": "YQ==", "base64": "YQ==", "base64url": "YQ==", "binary": "a",
    "email": "user@example.com", "uri": "https://example.com/", "hostname": "example.com",
    "ipv4": "192.0.2.1", "ipv6": "2001:db8::1", "ipv4network": "192.0.2.0/24", "ipv6network": "2001:db8::/32",
    "ipv4interface": "192.0.2.1/24", "ipv6interface": "2001:db8::1/32", "decimal": "1", "path": "a", "file-path": "a",
}


def _sample_number(schema: dict, integer: bool) -> int | float:
    """The number nearest to zero inside the schema's bounds, a multiple of `multipleOf` when there is one."""
    import math

    step = schema.get("multipleOf") or (1 if integer else None)
    low, high = schema.get("minimum", -math.inf), schema.get("maximum", math.inf)
    above, below = schema.get("exclusiveMinimum", -math.inf), schema.get("exclusiveMaximum", math.inf)

    def fits(value) -> bool:
        return low <= value <= high and above < value < below

    floor, ceiling = max(low, above), min(high, below)
    if step:
        near = 0 if floor <= 0 <= ceiling else (math.ceil(floor / step) if floor > 0 else math.floor(ceiling / step))
        candidates = [n * step for n in (near, near + 1, near - 1)]
    else:
        middle = (floor + ceiling) / 2 if math.isfinite(floor) and math.isfinite(ceiling) else 0.0
        candidates = [0.0, float(floor), float(ceiling), floor + 1.0, ceiling - 1.0, middle]
    for candidate in candidates:
        if math.isfinite(candidate) and fits(candidate):
            return int(candidate) if integer else float(candidate)
    raise NoSample(f"no number satisfies its limits {({k: v for k, v in schema.items() if k != 'type'})}")


_PATTERN_SAMPLE_LIMIT = 1000  # characters; a pattern needing more gets no sample


class _NoPatternSample(Exception):
    pass


def _class_char(items: list) -> str:
    """One character in a parsed [...] character class (or \\d, \\w, \\s, a literal or a range)."""
    import re._constants as const  # type: ignore[import-not-found]

    negate = bool(items) and items[0][0] is const.NEGATE
    members = items[1:] if negate else items

    def inside(char: str) -> bool:
        for op, arg in members:
            if op is const.LITERAL and ord(char) == arg:
                return True
            if op is const.RANGE and arg[0] <= ord(char) <= arg[1]:
                return True
            if op is const.CATEGORY:
                tests = {const.CATEGORY_DIGIT: str.isdigit, const.CATEGORY_NOT_DIGIT: lambda c: not c.isdigit(),
                         const.CATEGORY_WORD: lambda c: c.isalnum() or c == "_",
                         const.CATEGORY_NOT_WORD: lambda c: not (c.isalnum() or c == "_"),
                         const.CATEGORY_SPACE: str.isspace, const.CATEGORY_NOT_SPACE: lambda c: not c.isspace()}
                if arg in tests and tests[arg](char):
                    return True
        return False

    candidates = [chr(arg) for op, arg in members if op is const.LITERAL]
    candidates += [chr(arg[0]) for op, arg in members if op is const.RANGE]
    candidates += list("a0A_ -.zZ9xX!@#")
    found = next((c for c in candidates if inside(c) != negate), None)
    if found is None:
        raise _NoPatternSample("a character class no simple character satisfies")
    return found


def _pattern_text(parsed, depth: int = 0) -> str:
    """The shortest text the parsed pattern describes: literals, classes, the minimum of each quantifier, the first
    branch of each alternation. Lookarounds and backreferences are refused."""
    import re._constants as const  # type: ignore[import-not-found]

    if depth > 50:
        raise _NoPatternSample("the pattern nests too deeply")
    out = []
    for op, arg in parsed:
        if op is const.LITERAL:
            out.append(chr(arg))
        elif op is const.NOT_LITERAL:
            out.append("a" if arg != ord("a") else "b")
        elif op is const.ANY:
            out.append("a")
        elif op is const.IN:
            out.append(_class_char(arg))
        elif op in (const.MAX_REPEAT, const.MIN_REPEAT, getattr(const, "POSSESSIVE_REPEAT", None)):
            low, _high, sub = arg
            out.append(_pattern_text(sub, depth + 1) * low)
        elif op is const.SUBPATTERN:
            out.append(_pattern_text(arg[-1], depth + 1))
        elif op is getattr(const, "ATOMIC_GROUP", None):
            out.append(_pattern_text(arg, depth + 1))
        elif op is const.BRANCH:
            out.append(_pattern_text(arg[1][0], depth + 1))
        elif op is const.AT:
            continue
        elif op in (const.ASSERT, const.ASSERT_NOT):
            raise _NoPatternSample("lookaround assertions are not sampled")
        elif op in (const.GROUPREF, getattr(const, "GROUPREF_EXISTS", None)):
            raise _NoPatternSample("backreferences are not sampled")
        else:
            raise _NoPatternSample(f"the pattern construct {op} is not sampled")
        if sum(len(part) for part in out) > _PATTERN_SAMPLE_LIMIT:
            raise _NoPatternSample("the shortest match is too long")
    return "".join(out)


def pattern_sample(pattern: str) -> str:
    """A short string that fully matches `pattern` (checked with re.fullmatch), or NoSample saying why none is made."""
    import re._parser as parser  # type: ignore[import-not-found]

    try:
        sample = _pattern_text(parser.parse(pattern))
    except _NoPatternSample as exc:
        raise NoSample(f"no sample for the pattern {pattern}: {exc}") from None
    except (re.error, RecursionError, ValueError, TypeError, IndexError) as exc:
        raise NoSample(f"no sample for the pattern {pattern}: {exc}") from None
    if re.fullmatch(pattern, sample) is None:
        raise NoSample(f"no sample for the pattern {pattern}: the built text does not match it")
    return sample


def _fits(schema: dict, value: object) -> bool:
    if not isinstance(value, str):
        return False
    if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
        return False
    try:
        return not schema.get("pattern") or re.search(schema["pattern"], value) is not None
    except re.error:
        return False


def _within_bounds(schema: dict, value: object) -> bool:
    """`value` respects the numeric limits of `schema` (schema_violation reads only types and shapes)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return True
    checks = (("minimum", lambda v, b: v >= b), ("maximum", lambda v, b: v <= b),
              ("exclusiveMinimum", lambda v, b: v > b), ("exclusiveMaximum", lambda v, b: v < b))
    if not all(check(value, schema[key]) for key, check in checks if isinstance(schema.get(key), (int, float))):
        return False
    step = schema.get("multipleOf")
    return not isinstance(step, (int, float)) or not step or (value / step) == int(value / step)


def _sample_string(schema: dict) -> str:
    # The contract's own examples first: they are what the author says a valid value looks like.
    given = [*(schema.get("examples") if isinstance(schema.get("examples"), list) else []), schema.get("example")]
    example = next((value for value in given if _fits(schema, value)), None)
    if example is not None:
        return str(example)
    sample = _FORMAT_SAMPLES.get(schema.get("format") or schema.get("contentEncoding") or "")
    if sample is None:
        sample = "a" * max(1, schema.get("minLength", 1))
        if "maxLength" in schema:
            sample = sample[:schema["maxLength"]]
    pattern = schema.get("pattern")
    try:
        if pattern and not re.search(pattern, sample):
            sample = next((c for c in ("0", "1", "A", "abc", "1.0") if re.search(pattern, c)), None)
    except re.error:
        raise NoSample(f"the pattern {pattern} is not a valid regular expression") from None
    if sample is None:
        sample = pattern_sample(pattern)
        if not _fits(schema, sample):
            raise NoSample(f"no sample for the pattern {pattern} fits its length limits")
    return sample


def _sample_value(doc: dict, schema, depth: int = 0) -> object:
    """A small value that satisfies `schema` (required properties only), used to drive a live call. Raises NoSample
    when none can be made up, which is a limit of this check and not a defect of the service."""
    if depth > 30:
        raise NoSample("its input type contains itself without an end")
    if not isinstance(schema, dict):
        return None
    if isinstance(schema.get("$ref"), str):
        target = _target(doc, schema["$ref"])
        return _sample_value(doc, {**target, **{k: v for k, v in schema.items() if k != "$ref"}}, depth + 1)
    if "x-unsupported-type" in schema:
        raise NoSample(f"the contract does not describe the type {schema['x-unsupported-type']}")
    from backend.exporters.openapi_contract import schema_violation

    # The contract's own examples (OpenAPI 3.1 `examples`, then the older `example`), when they satisfy the schema.
    # Only scalar ones: an object example (such as the generated app's own request example) is checked field by
    # field below instead, since its limits are not all verifiable here.
    plain = {key: value for key, value in schema.items() if key not in ("examples", "example")}
    given = [*(schema.get("examples") if isinstance(schema.get("examples"), list) else []),
             *([schema["example"]] if "example" in schema else [])]
    for value in given:
        if isinstance(value, (dict, list)):
            continue
        if schema_violation(doc, plain, value) is None and _within_bounds(schema, value) and (
                not isinstance(value, str) or schema.get("type") != "string" or _fits(schema, value)):
            return value
    if "default" in schema:
        return schema["default"]
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    for key in ("anyOf", "oneOf"):
        options = [o for o in schema.get(key, []) if not (isinstance(o, dict) and o.get("type") == "null")]
        problem = None
        for option in options:
            try:
                return _sample_value(doc, option, depth + 1)
            except NoSample as exc:
                problem = exc
        if problem:
            raise problem
    if len(schema.get("allOf", [])) == 1:
        return _sample_value(doc, schema["allOf"][0], depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):  # `["string", "null"]`
        kind = next((k for k in kind if k != "null"), "null")
    if kind in ("integer", "number"):
        return _sample_number(schema, kind == "integer")
    if kind == "boolean":
        return False
    if kind == "string":
        return _sample_string(schema)
    if kind == "array":
        items = [_sample_value(doc, item, depth + 1) for item in schema.get("prefixItems", [])]
        wanted = schema.get("minItems", 0)
        if len(items) < wanted:
            item = _sample_value(doc, schema.get("items", {}), depth + 1)
            items += [item + n if schema.get("uniqueItems") and isinstance(item, int) else item for n in range(wanted - len(items))]
        return items
    if kind == "object" or "properties" in schema:
        props = schema.get("properties", {})
        return {name: _sample_value(doc, props[name], depth + 1) for name in schema.get("required", []) if name in props}
    return None


def _load_client(sdk_path: str, name: str):
    """Import a generated client by path, whatever its file is called (`--output client` has no .py suffix)."""
    import importlib.util
    from importlib.machinery import SourceFileLoader

    spec = importlib.util.spec_from_file_location(name, sdk_path, loader=SourceFileLoader(name, sdk_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {sdk_path} as a Python module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LIVE_REASONS = {401: "the API key was rejected", 403: "the API key was rejected", 404: "the service has no such route",
                 405: "the service does not accept POST there", 422: "the service rejected a body its own contract allows"}


class _LivePlan:
    """The calls to make, read from the contract and the client's ENDPOINT_METHODS, and what the answers meant."""

    def __init__(self, openapi_path: str, sdk_path: str) -> None:
        self.report = LiveReport()
        self.calls: list[tuple[str, str, dict]] = []
        with open(openapi_path, encoding="utf-8") as handle:
            self.doc = json.load(handle)
        with open(sdk_path, encoding="utf-8") as handle:
            source = handle.read()
        table = re.search(r"ENDPOINT_METHODS(?:: [^=]+)? = (\{.*\})", source)
        if not table:
            self.report.append("the client has no ENDPOINT_METHODS table, so it cannot be driven")
            return
        try:
            mapping = json.loads(table.group(1))
        except ValueError:
            mapping = ast.literal_eval(table.group(1))
        for path, method in sorted(mapping.items()):
            post = self.doc.get("paths", {}).get(path, {}).get("post")
            if not post or "{" in path:
                continue
            body = post.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
            try:
                self.calls.append((path, method, (_sample_value(self.doc, body) if body else {}) or {}))
            except NoSample as exc:
                self.report.unverified[path] = str(exc)

    def answered(self, path: str, method: str, reply) -> None:
        from backend.exporters.openapi_contract import is_service_route, schema_violation

        if not isinstance(reply, dict):
            self.report.fail(path, f"{path}: {method}() returned {type(reply).__name__}, not the JSON object the contract promises")
            return
        responses = self.doc["paths"][path]["post"].get("responses", {})
        schema = responses.get("200", {}).get("content", {}).get("application/json", {}).get("schema")
        found = schema_violation(self.doc, schema, reply) if schema else None
        if found:
            self.report.fail(path, f"{path}: {method}() returned a body that breaks the documented schema ({found})")
        elif not is_service_route(path):  # an app's own maintenance routes say nothing about the notebook
            self.report.verified.append(path)

    def failed(self, path: str, method: str, status, kind: str, message: str) -> None:
        if isinstance(status, int) and status >= 500:
            self.report.unverified[path] = f"HTTP {status} on the sample input: {message[:300]}"
        elif isinstance(status, int):
            self.report.fail(path, f"{path}: {method}() got HTTP {status} ({_LIVE_REASONS.get(status, 'an unexpected client error')})")
        else:
            self.report.fail(path, f"{path}: {method}() failed with {kind}: {message[:120]}")


def _status_of(exc: BaseException):
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) if response is not None else None
    return status if status is not None else getattr(exc, "status", None)


def check_python_sdk_live(openapi_path: str, sdk_path: str, base_url: str, api_key: str | None = None) -> LiveReport:
    """Call every endpoint of a running service through the generated synchronous Python client and report the
    ways the client and the service disagree: a route the service does not have (404/405), a rejected API key,
    a body the contract's own schema rejects (422), or a reply that breaks the documented response schema.
    A 5xx is the notebook function failing on the sample input: not a client defect, but not a verified endpoint
    either (see LiveReport).

    This executes the generated client file in this process (it is code this tool just wrote)."""
    plan = _LivePlan(openapi_path, sdk_path)
    if plan.calls:
        try:
            module = _load_client(sdk_path, "_nb_live_sdk")
        except ImportError as exc:  # the client needs `requests`, which this tool itself does not
            plan.report.append(f"the client cannot be run here: {exc}")
            return plan.report
        client = module.NotebookAPIClient(base_url, api_key=api_key, max_retries=0)
        for path, method, payload in plan.calls:
            compile_cancellation.check()  # a cancelled release check stops between calls
            try:
                reply = getattr(client, method)(payload)
            except Exception as exc:  # noqa: BLE001 - any failure is a client/service disagreement
                plan.failed(path, method, _status_of(exc), type(exc).__name__, str(exc))
            else:
                plan.answered(path, method, reply)
    return plan.report.close()


def check_python_async_sdk_live(openapi_path: str, sdk_path: str, base_url: str, api_key: str | None = None) -> LiveReport:
    """`check_python_sdk_live` for the generated asynchronous (httpx) client: every endpoint is awaited through
    AsyncNotebookAPIClient. Executes the generated client file in this process."""
    import asyncio

    plan = _LivePlan(openapi_path, sdk_path)

    async def drive() -> None:
        try:
            module = _load_client(sdk_path, "_nb_live_async_sdk")
        except ImportError as exc:
            plan.report.append(f"the client cannot be run here: {exc}")
            return
        async with module.AsyncNotebookAPIClient(base_url, api_key=api_key, max_retries=0) as client:
            for path, method, payload in plan.calls:
                compile_cancellation.check()
                try:
                    reply = await getattr(client, method)(payload)
                except Exception as exc:  # noqa: BLE001 - any failure is a client/service disagreement
                    plan.failed(path, method, _status_of(exc), type(exc).__name__, str(exc))
                else:
                    plan.answered(path, method, reply)

    if plan.calls:
        asyncio.run(drive())
    return plan.report.close()


_TS_RUNNER = """
import { NotebookAPIClient } from %(sdk)s;
const plan = JSON.parse(process.env.N2A_PLAN as string);
const client: any = new NotebookAPIClient(process.env.N2A_BASE as string, { apiKey: process.env.N2A_KEY || undefined, maxRetries: 0 });
const out: any[] = [];
for (const [path, method, payload] of plan) {
  try {
    const reply = await client[method](payload);
    out.push({ path, method, ok: true, reply: reply ?? null });
  } catch (error: any) {
    out.push({ path, method, ok: false, status: error?.status ?? null, kind: error?.name ?? "Error", message: String(error?.message ?? error) });
  }
}
console.log("N2A_RESULT " + JSON.stringify(out));
"""


def check_typescript_sdk_live(openapi_path: str, sdk_path: str, base_url: str, api_key: str | None = None) -> LiveReport:
    """`check_python_sdk_live` for the generated TypeScript client, run under Node (type stripping, no build step)."""
    import os
    import shutil
    import tempfile

    plan = _LivePlan(openapi_path, sdk_path)
    if not plan.calls:
        return plan.report.close()
    node = shutil.which("node")
    if not node:
        plan.report.append("node is not installed, so the TypeScript client cannot be driven live")
        return plan.report
    with tempfile.TemporaryDirectory() as scratch:
        runner = os.path.join(scratch, "runner.ts")
        with open(runner, "w", encoding="utf-8") as handle:
            handle.write(_TS_RUNNER % {"sdk": json.dumps("file://" + os.path.abspath(sdk_path))})
        env = dict(os.environ, N2A_PLAN=json.dumps(plan.calls), N2A_BASE=base_url, N2A_KEY=api_key or "")
        # --experimental-strip-types is the flag on Node 22; newer Node strips types by default and accepts it.
        # Its own process group, killed as soon as a release check is cancelled (see compile_cancellation).
        proc = compile_cancellation.run_subprocess([node, "--experimental-strip-types", "--no-warnings", runner],
                                                   timeout=600, env=env, cwd=scratch)
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("N2A_RESULT ")), None)
    if line is None:
        plan.report.append(f"the TypeScript client could not be run: {(proc.stderr or proc.stdout).strip()[-300:]}")
        return plan.report
    for item in json.loads(line[len("N2A_RESULT "):]):
        if item["ok"]:
            plan.answered(item["path"], item["method"], item["reply"])
        else:
            plan.failed(item["path"], item["method"], item.get("status"), item["kind"], item["message"])
    return plan.report.close()
