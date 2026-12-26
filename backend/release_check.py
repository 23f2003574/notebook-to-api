"""`notebook-to-api release-check`: the whole notebook-to-deployment lifecycle as one gate.

Compiles the notebook (which imports it inside the execution sandbox and records the result), then runs the checks a
release depends on against what was written: the recorded validation contract, validate-project, the deployment
preflight and, unless skipped, a live run of the compiled app checked against its own OpenAPI contract, directly and
through each generated client (Python, async Python, TypeScript), and with --reproducible a second, independent compile
that must agree byte for byte (verify-reproducible). Each stage is
reported in the shape of validation_stages.contract_entry; a stage that could not run is "not_run", never "passed".
"""
from __future__ import annotations

import contextvars
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time

from backend import compile_cancellation
from backend.validation_stages import contract_entry, import_verdict, recorded_validation

_STAGE_TIMEOUT = 900
# Who is told about each stage as it finishes, and the "<service>: " its name carries: the dashboard's asynchronous
# release check (backend/dashboard_release_tasks.py) shows stages while the rest still run.
_ON_STAGE: contextvars.ContextVar = contextvars.ContextVar("_ON_STAGE", default=None)
_STAGE_PREFIX: contextvars.ContextVar[str] = contextvars.ContextVar("_STAGE_PREFIX", default="")


def _finished(*entries: dict) -> list[dict]:
    """`entries`, reported to the current listener (if any) under their full stage names."""
    listener = _ON_STAGE.get()
    if listener is not None:
        for entry in entries:
            listener({**entry, "stage": _STAGE_PREFIX.get() + entry["stage"]})
    compile_cancellation.check()  # a cancelled check stops between stages
    return list(entries)


def _cli(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    # Killed with its process group when the caller's scope is cancelled (a plain subprocess.run otherwise).
    return compile_cancellation.run_subprocess([sys.executable, "-m", "backend.cli", *args], cwd=cwd, timeout=_STAGE_TIMEOUT,
                                               env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})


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


def _verdict(stages: list[dict]) -> str:
    """"failed" when a stage failed; "incomplete" when none failed but a stage could not verify everything it was
    asked to (endpoints it could not make up an input for): a release that proved only part of its service is not
    "passed"; otherwise "passed"."""
    if any(s["status"] == "failed" for s in stages):
        return "failed"
    return "incomplete" if any(s["status"] == "unverified" for s in stages) else "passed"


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
        elif result["status"] == "verified" and result.get("unverified"):
            stages.append(contract_entry(stage, "unverified", result["summary"], "endpoints_unverified"))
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
    # Its own session, so the server and every process it started (isolated calls, their children) go as one group.
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port),
                               "--log-level", "warning"], cwd=app_dir, env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True, start_new_session=hasattr(os, "setsid"))
    url = f"http://127.0.0.1:{port}"
    # A cancelled check stops the service at once: a call waiting on it fails fast and the stage loop sees the cancel.
    scope, finished = compile_cancellation.current_scope(), threading.Event()

    def watch() -> None:
        while scope is not None and not finished.is_set():
            if scope.wait(0.1):
                _stop_server(server, force=True)
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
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
                compile_cancellation.check()
                time.sleep(0.25)
        report = check_live_behaviour(contract, url, key)
        if list(report):
            live = contract_entry("live_contract", "failed", f"{report.summary()}: " + "; ".join(report)[:800], "live_contract_broken")
        elif report.unverified:
            live = contract_entry("live_contract", "unverified", report.summary(), "endpoints_unverified")
        else:
            live = contract_entry("live_contract", "passed", report.summary(), None)
        compile_cancellation.check()
        return [live, *_sdk_stages(contract, url, key)]
    finally:
        finished.set()
        _stop_server(server, force=compile_cancellation.cancelled())
        compile_cancellation.check()


def _stop_server(server: subprocess.Popen, force: bool = False) -> None:
    """Terminate the live service and its whole process group, then kill whatever is left of it. `force` (a cancelled
    check) kills at once instead of waiting for a graceful shutdown that would wait on the running calls."""
    import signal

    for sig, wait in ((signal.SIGKILL, 10),) if force else ((signal.SIGTERM, 10), (signal.SIGKILL, 10)):
        try:
            os.killpg(server.pid, sig)
        except (OSError, AttributeError):
            (server.terminate if sig == signal.SIGTERM else server.kill)()
        try:
            server.wait(wait)
            break
        except subprocess.TimeoutExpired:
            continue
    try:  # the group may outlive its leader (a forked isolated child): SIGKILL what remains
        os.killpg(server.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        pass


def _reproducible_stage(notebook: str, requested: bool, resolve_versions: bool) -> dict:
    """verify-reproducible as a stage: two compiles of the same inputs, one from a copy, must agree byte for byte and
    the build must hold every input the notebook reads. Not requested, it is not_run, never passed."""
    if not requested:
        return contract_entry("reproducible", "not_run", "not requested (pass --reproducible)", "not_requested")
    result = _cli("verify-reproducible", notebook, "--json", *(["--resolve-versions"] if resolve_versions else []))
    found = _json(result)
    status = found.get("status")
    if status == "reproducible":
        return contract_entry("reproducible", "passed", f"{found.get('files')} generated files are byte-identical across two compiles", None)
    if status == "differs":
        detail = ", ".join(found.get("differing") or []) or "the inputs changed while it ran: " + ", ".join(found.get("inputs_changed_meanwhile") or [])
        return contract_entry("reproducible", "failed", f"two compiles of the same inputs disagree: {detail}"[:800], "not_reproducible")
    if status == "incomplete":
        missing = ", ".join(f"{e.get('input')} ({e.get('reason')})" for e in found.get("omitted_inputs") or [])
        return contract_entry("reproducible", "failed", f"the build leaves out inputs the notebook reads: {missing}"[:800], "inputs_not_shipped")
    return contract_entry("reproducible", "failed", f"verify-reproducible could not compile: {_last_line(result)}", "reproducibility_unusable")


def release_check(notebook: str, output: str, live: bool = True, resolve_versions: bool = False, reproducible: bool = False) -> dict:
    """{"status": "passed" | "failed", "app_dir", "stages": [contract entries]}. After a failed compile the later
    stages are "not_run": there is nothing to check. A folder of notebooks is released as a compile-project."""
    if os.path.isdir(notebook):
        return release_check_project(notebook, output, live=live, resolve_versions=resolve_versions, reproducible=reproducible)
    stages = []
    flags = [] if resolve_versions else ["--no-resolve-versions"]
    compiled = _cli("compile", notebook, "--output", output, *flags)
    if compiled.returncode != 0:
        stages.extend(_finished(contract_entry("compile", "failed", _last_line(compiled), "compile_failed", notebook)))
        stages.extend(_finished(*(contract_entry(name, "not_run", "the compile failed, so there is nothing to check", "compile_failed")
                                  for name in ("sandbox_import", "validate_project", "preflight", *LIVE_STAGES, "reproducible"))))
        return {"status": "failed", "app_dir": output, "stages": stages}
    stages.extend(_finished(contract_entry("compile", "passed", f"compiled into {output}", None, notebook)))
    stages.extend(_service_stages(output, notebook, live))
    stages.extend(_finished(_reproducible_stage(notebook, reproducible, resolve_versions)))
    return {"status": _verdict(stages), "app_dir": output, "stages": stages}


def _service_stages(output: str, notebook: str, live: bool) -> list[dict]:
    """Every stage after the compile, for the app compiled into `output`."""
    stages = []
    recorded = recorded_validation(output)
    status, message = import_verdict(recorded)
    entry = next((e for e in recorded if isinstance(e, dict) and e.get("stage") == "sandbox_import"), None)
    stages.extend(_finished(dict(entry) if entry else contract_entry("sandbox_import", status or "not_run", message, "no_validation_record", notebook)))

    project = _json(_cli("validate-project", "--app-dir", output, "--json"))
    failed_checks = [c for c in project.get("checks", []) if c.get("status") == "fail"]
    if not project:
        stages.extend(_finished(contract_entry("validate_project", "not_run", "validate-project gave no result", "no_result")))
    else:
        stages.extend(_finished(contract_entry("validate_project", "failed" if failed_checks else "passed",
                                     "; ".join(f"{c['check']}: {c['message']}" for c in failed_checks)[:800] or "the project is consistent",
                                     "project_inconsistent" if failed_checks else None)))

    flight = _json(_cli("preflight", "--app-dir", output, "--json"))
    errors = [f for f in flight.get("findings", []) if f.get("severity") == "error"]
    if not flight:
        stages.extend(_finished(contract_entry("preflight", "not_run", "preflight gave no result", "no_result")))
    else:
        stages.extend(_finished(contract_entry("preflight", "failed" if errors else "passed",
                                     "; ".join(f"{f['file']}: {f['message']}" for f in errors)[:800] or "deployment files agree",
                                     "preflight_errors" if errors else None)))

    stages.extend(_finished(*(_live_stages(output) if live else _not_run("skipped with --skip-live", "skipped"))))
    return stages


def release_check_project(folder: str, output: str, live: bool = True, resolve_versions: bool = False, reproducible: bool = False) -> dict:
    """release-check of a folder of notebooks: `compile-project` into `output`, then every stage of a single release
    for each service it compiled, named `<service>: <stage>`. A service that failed to compile fails the release and
    its later stages are not_run; a folder with no notebook fails too, so nothing passes having checked nothing."""
    flags = [] if resolve_versions else ["--no-resolve-versions"]
    compiled = _cli("compile-project", folder, "--output", output, "--json", *flags)
    summary = _json(compiled)
    services = summary.get("services") if isinstance(summary.get("services"), list) else []
    if not services:
        stage = contract_entry("compile_project", "failed", _last_line(compiled) if compiled.returncode else
                               "the folder has no notebook to release", "compile_failed", folder)
        return {"status": "failed", "app_dir": output, "stages": _finished(stage)}
    ok = [s for s in services if s.get("status") == "compiled"]
    stages = _finished(contract_entry("compile_project", "passed" if len(ok) == len(services) else "failed",
                                      f"{len(ok)} of {len(services)} notebook(s) compiled into {output}",
                                      None if len(ok) == len(services) else "compile_failed", folder))
    later = ("sandbox_import", "validate_project", "preflight", *LIVE_STAGES)
    for service in services:
        name, app_dir = str(service.get("name")), os.path.join(output, str(service.get("directory")))
        token = _STAGE_PREFIX.set(f"{name}: ")
        try:
            if service.get("status") != "compiled":
                found = _finished(contract_entry("compile", "failed", f"{service.get('notebook')} did not compile", "compile_failed", service.get("notebook")),
                                  *(contract_entry(stage, "not_run", "the compile failed, so there is nothing to check", "compile_failed") for stage in later))
            else:
                found = _service_stages(app_dir, str(service.get("notebook")), live)
        finally:
            _STAGE_PREFIX.reset(token)
        stages.extend({**entry, "stage": f"{name}: {entry['stage']}"} for entry in found)
    stages.extend(_finished(_reproducible_stage(folder, reproducible, resolve_versions)))  # the whole project, as compile-project builds it
    return {"status": _verdict(stages), "app_dir": output, "stages": stages}
