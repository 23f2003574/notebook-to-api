"""`notebook-to-api release-check`: the whole notebook-to-deployment lifecycle as one gate.

Compiles the notebook (which imports it inside the execution sandbox and records the result), then runs the checks a
release depends on against what was written: the recorded validation contract, validate-project, the deployment
preflight and, unless skipped, a live run of the compiled app checked against its own OpenAPI contract, directly and
through each generated client (Python, async Python, TypeScript). Each stage is
reported in the shape of validation_stages.contract_entry; a stage that could not run is "not_run", never "passed".
"""
from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import time

from backend.validation_stages import contract_entry, import_verdict, recorded_validation

_STAGE_TIMEOUT = 900


def _cli(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], capture_output=True, text=True, cwd=cwd,
                          timeout=_STAGE_TIMEOUT, env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})


def _json(result: subprocess.CompletedProcess) -> dict:
    try:
        found = json.loads(result.stdout)
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _last_line(result: subprocess.CompletedProcess) -> str:
    text = (result.stderr or result.stdout or "").strip()
    return text.splitlines()[-1][:500] if text else f"exited with {result.returncode}"


# The generated clients, each driven against the running app: (stage, check_sdk_compatibility component).
SDK_STAGES = (("sdk_python", "python"), ("sdk_python_async", "python-async"), ("sdk_typescript", "typescript"))
LIVE_STAGES = ("live_contract", *(stage for stage, _ in SDK_STAGES))


def _not_run(message: str, code: str) -> list[dict]:
    return [contract_entry(name, "not_run", message, code) for name in LIVE_STAGES]


def _sdk_stages(contract: str, url: str, key: str) -> list[dict]:
    """One stage per generated client: passed when it called every endpoint as the contract says, failed on a mismatch
    or a failing call, not_run when it could not be driven here (the TypeScript client without Node)."""
    from backend.sdk_compat import check_sdk_compatibility

    try:
        found = {r["component"]: r for r in check_sdk_compatibility(contract, url, key, include_http=False)["components"]}
    except Exception as exc:  # noqa: BLE001 - a client that cannot be generated is a failed stage, not a crash
        return [contract_entry(stage, "failed", f"the client could not be checked: {type(exc).__name__}: {exc}"[:800],
                               "sdk_check_error") for stage, _ in SDK_STAGES]
    stages = []
    for stage, component in SDK_STAGES:
        result = found.get(component)
        if result is None or result["status"] == "unsupported":
            reason = "; ".join(result["findings"]) if result else "the client was not checked"
            stages.append(contract_entry(stage, "not_run", reason[:800], "sdk_unsupported"))
        elif result["status"] == "verified":
            stages.append(contract_entry(stage, "passed", result["summary"], None))
        else:
            stages.append(contract_entry(stage, "failed", f"{result['summary']}: " + "; ".join(result["findings"])[:800],
                                         f"sdk_{result['status']}"))
    return stages


def _live_stages(app_dir: str) -> list[dict]:
    """live_contract and the SDK stages, all against one run of the compiled app."""
    from backend.exporters.openapi_contract import check_live_behaviour

    contract = os.path.join(app_dir, "openapi.json")
    if not os.path.isfile(contract):
        return _not_run("the compile wrote no openapi.json to check the service against", "no_contract")
    key = secrets.token_hex(16)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "NOTEBOOK_API_KEY": key, "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "0",
           "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port),
                               "--log-level", "warning"], cwd=app_dir, env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True)
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 120
        while True:
            try:
                probe = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                probe.request("GET", "/health")
                answered = probe.getresponse().status
                probe.close()
                if answered == 200:
                    break
                raise OSError(f"/health answered {answered}")
            except (http.client.HTTPException, OSError):
                if server.poll() is not None or time.monotonic() > deadline:
                    detail = (server.stderr.read() if server.poll() is not None and server.stderr else "") or "it never answered /health"
                    return [contract_entry("live_contract", "failed", f"the compiled app did not start: {detail.strip()[-300:]}",
                                           "service_not_started"),
                            *_not_run("the compiled app did not start", "service_not_started")[1:]]
                time.sleep(0.25)
        report = check_live_behaviour(contract, url, key)
        if list(report):
            live = contract_entry("live_contract", "failed", f"{report.summary()}: " + "; ".join(report)[:800], "live_contract_broken")
        else:
            live = contract_entry("live_contract", "passed", report.summary(), None)
        return [live, *_sdk_stages(contract, url, key)]
    finally:
        server.terminate()
        try:
            server.wait(30)
        except subprocess.TimeoutExpired:
            server.kill()


def release_check(notebook: str, output: str, live: bool = True, resolve_versions: bool = False) -> dict:
    """{"status": "passed" | "failed", "app_dir", "stages": [contract entries]}. After a failed compile the later
    stages are "not_run": there is nothing to check."""
    stages = []
    flags = [] if resolve_versions else ["--no-resolve-versions"]
    compiled = _cli("compile", notebook, "--output", output, *flags)
    if compiled.returncode != 0:
        stages.append(contract_entry("compile", "failed", _last_line(compiled), "compile_failed", notebook))
        for name in ("sandbox_import", "validate_project", "preflight", *LIVE_STAGES):
            stages.append(contract_entry(name, "not_run", "the compile failed, so there is nothing to check", "compile_failed"))
        return {"status": "failed", "app_dir": output, "stages": stages}
    stages.append(contract_entry("compile", "passed", f"compiled into {output}", None, notebook))

    recorded = recorded_validation(output)
    status, message = import_verdict(recorded)
    entry = next((e for e in recorded if isinstance(e, dict) and e.get("stage") == "sandbox_import"), None)
    stages.append(dict(entry) if entry else contract_entry("sandbox_import", status or "not_run", message, "no_validation_record", notebook))

    project = _json(_cli("validate-project", "--app-dir", output, "--json"))
    failed_checks = [c for c in project.get("checks", []) if c.get("status") == "fail"]
    if not project:
        stages.append(contract_entry("validate_project", "not_run", "validate-project gave no result", "no_result"))
    else:
        stages.append(contract_entry("validate_project", "failed" if failed_checks else "passed",
                                     "; ".join(f"{c['check']}: {c['message']}" for c in failed_checks)[:800] or "the project is consistent",
                                     "project_inconsistent" if failed_checks else None))

    flight = _json(_cli("preflight", "--app-dir", output, "--json"))
    errors = [f for f in flight.get("findings", []) if f.get("severity") == "error"]
    if not flight:
        stages.append(contract_entry("preflight", "not_run", "preflight gave no result", "no_result"))
    else:
        stages.append(contract_entry("preflight", "failed" if errors else "passed",
                                     "; ".join(f"{f['file']}: {f['message']}" for f in errors)[:800] or "deployment files agree",
                                     "preflight_errors" if errors else None))

    stages.extend(_live_stages(output) if live else _not_run("skipped with --skip-live", "skipped"))
    failed = any(s["status"] == "failed" for s in stages)
    return {"status": "failed" if failed else "passed", "app_dir": output, "stages": stages}
