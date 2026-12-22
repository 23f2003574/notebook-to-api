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


def _sample_value(doc: dict, schema) -> object:
    """A small value that satisfies `schema` (required properties only), used to drive a live call."""
    schema = normalize_schema(doc, schema)
    if not isinstance(schema, dict):
        return None
    for key in ("anyOf", "oneOf"):
        options = [o for o in schema.get(key, []) if not (isinstance(o, dict) and o.get("type") == "null")]
        if options:
            return _sample_value(doc, options[0])
    if "default" in schema:
        return schema["default"]
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "integer":
        return max(int(schema.get("minimum", 0)), 0)
    if kind == "number":
        return float(max(schema.get("minimum", 0), 0))
    if kind == "boolean":
        return False
    if kind == "string":
        return "a"
    if kind == "array":
        return []
    if kind == "object" or "properties" in schema:
        props = schema.get("properties", {})
        return {name: _sample_value(doc, props[name]) for name in schema.get("required", []) if name in props}
    return None


def check_python_sdk_live(openapi_path: str, sdk_path: str, base_url: str, api_key: str | None = None) -> list[str]:
    """Call every endpoint of a running service through the generated synchronous Python client and report the
    ways the client and the service disagree: a route the service does not have (404/405), a rejected API key,
    a body the contract's own schema rejects (422), or a reply that is not the JSON object the contract promises.
    A 5xx is the notebook function failing on the sample input, not a client defect, and is not reported.

    This executes the generated client file in this process (it is code this tool just wrote)."""
    import importlib.util

    with open(openapi_path, encoding="utf-8") as handle:
        doc = json.load(handle)
    with open(sdk_path, encoding="utf-8") as handle:
        table = re.search(r"ENDPOINT_METHODS(?:: [^=]+)? = (\{.*\})", handle.read())
    if not table:
        return ["the client has no ENDPOINT_METHODS table, so it cannot be driven"]
    mapping = ast.literal_eval(table.group(1))
    spec = importlib.util.spec_from_file_location("_nb_live_sdk", sdk_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = module.NotebookAPIClient(base_url, api_key=api_key, max_retries=0)
    findings = []
    for path, method in sorted(mapping.items()):
        post = doc.get("paths", {}).get(path, {}).get("post")
        if not post or "{" in path:
            continue
        body = post.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
        payload = _sample_value(doc, body) if body else {}
        try:
            reply = getattr(client, method)(payload or {})
        except module.requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and status >= 500:
                continue
            reason = {401: "the API key was rejected", 403: "the API key was rejected", 404: "the service has no such route",
                      405: "the service does not accept POST there", 422: "the service rejected a body its own contract allows"}
            findings.append(f"{path}: {method}() got HTTP {status} ({reason.get(status, 'an unexpected client error')})")
            continue
        except Exception as exc:  # noqa: BLE001 - any other failure is a client/service disagreement
            findings.append(f"{path}: {method}() failed with {type(exc).__name__}: {str(exc)[:120]}")
            continue
        if not isinstance(reply, dict):
            findings.append(f"{path}: {method}() returned {type(reply).__name__}, not the JSON object the contract promises")
    return findings


_LIVE_REASONS = {401: "the API key was rejected", 403: "the API key was rejected", 404: "the service has no such route",
                 405: "the service does not accept POST there", 422: "the service rejected a body its own contract allows"}


def _live_plan(openapi_path: str, sdk_path: str) -> tuple[list[tuple[str, str, dict]], list[str]]:
    """The (path, method, sample payload) calls to make, read from the contract and the client's ENDPOINT_METHODS."""
    with open(openapi_path, encoding="utf-8") as handle:
        doc = json.load(handle)
    with open(sdk_path, encoding="utf-8") as handle:
        source = handle.read()
    table = re.search(r"ENDPOINT_METHODS(?:: [^=]+)? = (\{.*\})", source)
    if not table:
        return [], ["the client has no ENDPOINT_METHODS table, so it cannot be driven"]
    try:
        mapping = json.loads(table.group(1))
    except ValueError:
        mapping = ast.literal_eval(table.group(1))
    plan = []
    for path, method in sorted(mapping.items()):
        post = doc.get("paths", {}).get(path, {}).get("post")
        if not post or "{" in path:
            continue
        body = post.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
        plan.append((path, method, (_sample_value(doc, body) if body else {}) or {}))
    return plan, []


def _status_of(exc: BaseException):
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) if response is not None else None
    return status if status is not None else getattr(exc, "status", None)


def _live_finding(path: str, method: str, status, kind: str, message: str) -> str | None:
    if status is not None and isinstance(status, int):
        if status >= 500:
            return None
        return f"{path}: {method}() got HTTP {status} ({_LIVE_REASONS.get(status, 'an unexpected client error')})"
    return f"{path}: {method}() failed with {kind}: {message[:120]}"


def check_python_async_sdk_live(openapi_path: str, sdk_path: str, base_url: str, api_key: str | None = None) -> list[str]:
    """`check_python_sdk_live` for the generated asynchronous (httpx) client: every endpoint is awaited through
    AsyncNotebookAPIClient. Executes the generated client file in this process."""
    import asyncio
    import importlib.util

    plan, problems = _live_plan(openapi_path, sdk_path)
    if problems:
        return problems
    spec = importlib.util.spec_from_file_location("_nb_live_async_sdk", sdk_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    async def drive() -> list[str]:
        findings = []
        async with module.AsyncNotebookAPIClient(base_url, api_key=api_key, max_retries=0) as client:
            for path, method, payload in plan:
                try:
                    reply = await getattr(client, method)(payload)
                except Exception as exc:  # noqa: BLE001 - any failure is a client/service disagreement
                    finding = _live_finding(path, method, _status_of(exc), type(exc).__name__, str(exc))
                    if finding:
                        findings.append(finding)
                    continue
                if not isinstance(reply, dict):
                    findings.append(f"{path}: {method}() returned {type(reply).__name__}, not the JSON object the contract promises")
        return findings

    return asyncio.run(drive())


_TS_RUNNER = """
import { NotebookAPIClient } from %(sdk)s;
const plan = JSON.parse(process.env.N2A_PLAN as string);
const client: any = new NotebookAPIClient(process.env.N2A_BASE as string, { apiKey: process.env.N2A_KEY || undefined, maxRetries: 0 });
const out: any[] = [];
for (const [path, method, payload] of plan) {
  try {
    const reply = await client[method](payload);
    out.push({ path, method, ok: true, object: reply !== null && typeof reply === "object" && !Array.isArray(reply) });
  } catch (error: any) {
    out.push({ path, method, ok: false, status: error?.status ?? null, kind: error?.name ?? "Error", message: String(error?.message ?? error) });
  }
}
console.log("N2A_RESULT " + JSON.stringify(out));
"""


def check_typescript_sdk_live(openapi_path: str, sdk_path: str, base_url: str, api_key: str | None = None) -> list[str]:
    """`check_python_sdk_live` for the generated TypeScript client, run under Node (type stripping, no build step)."""
    import os
    import shutil
    import subprocess
    import tempfile

    plan, problems = _live_plan(openapi_path, sdk_path)
    if problems:
        return problems
    node = shutil.which("node")
    if not node:
        return ["node is not installed, so the TypeScript client cannot be driven live"]
    with tempfile.TemporaryDirectory() as scratch:
        runner = os.path.join(scratch, "runner.ts")
        with open(runner, "w", encoding="utf-8") as handle:
            handle.write(_TS_RUNNER % {"sdk": json.dumps("file://" + os.path.abspath(sdk_path))})
        env = dict(os.environ, N2A_PLAN=json.dumps(plan), N2A_BASE=base_url, N2A_KEY=api_key or "")
        # --experimental-strip-types is the flag on Node 22; newer Node strips types by default and accepts it.
        proc = subprocess.run([node, "--experimental-strip-types", "--no-warnings", runner], capture_output=True, text=True,
                              env=env, timeout=600, cwd=scratch)
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("N2A_RESULT ")), None)
    if line is None:
        return [f"the TypeScript client could not be run: {(proc.stderr or proc.stdout).strip()[-300:]}"]
    findings = []
    for item in json.loads(line[len("N2A_RESULT "):]):
        if item["ok"]:
            if not item["object"]:
                findings.append(f"{item['path']}: {item['method']}() returned something other than the JSON object the contract promises")
            continue
        finding = _live_finding(item["path"], item["method"], item.get("status"), item["kind"], item["message"])
        if finding:
            findings.append(finding)
    return findings
