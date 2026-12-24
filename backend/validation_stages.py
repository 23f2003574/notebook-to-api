"""The stages behind a notebook "validate" verdict, and which of them actually ran.

A static pass says nothing about whether the notebook imports inside the execution sandbox, so the two are reported
as separate stages: a verdict of "verified" needs every stage to have passed; a stage that did not run, or that could
not judge the notebook, leaves the result "partial" and names why. Infrastructure trouble ("unavailable") is kept apart
from a notebook defect ("failed").
"""
import contextlib
import os
import sys
import tempfile
import threading

STAGE_STATUSES = ("passed", "failed", "unverified", "unavailable", "not_run")


def static_stage(status):
    """`validate`'s own pass/warn/fail verdict as a stage."""
    return {"stage": "static_inspection", "status": {"pass": "passed", "warn": "passed", "fail": "failed"}[status],
            "detail": None if status == "pass" else f"static verdict: {status}"}


def not_run_import_stage():
    return {"stage": "sandbox_import", "status": "not_run",
            "detail": "the notebook was not imported (--static-only, or static validation already failed)"}


def import_stage(notebook_path, only=None, exclude=None):
    """Compile into a scratch directory and import the app under the sandbox the served app uses."""
    from backend.cli import _run_local_compile_smoke_test
    from backend.compiler import compile_notebook, import_validation
    from backend.notebook_location import describe_position, notebook_position

    with tempfile.TemporaryDirectory(prefix="n2a-validate-") as scratch:
        output_dir = os.path.join(scratch, "validated_app")
        try:
            with contextlib.redirect_stdout(sys.stderr):
                compile_notebook(notebook_path, output_dir, only=only, exclude=exclude)
        except Exception as error:  # the compile itself failing is a notebook verdict, not a stage result
            return {"stage": "sandbox_import", "status": "unavailable", "detail": f"could not compile for the check: {error}"}
        with contextlib.redirect_stdout(sys.stderr):
            probe = _run_local_compile_smoke_test("validated_app", output_dir)
        verdict = import_validation(probe, output_dir, "validated_app")
        where = describe_position(notebook_position(verdict["reason"] or "", notebook_path, output_dir))
    detail = None if verdict["status"] == "passed" else f"{verdict['reason']}{where}"
    return {"stage": "sandbox_import", "status": verdict["status"], "detail": detail}


def verification(stages):
    """"verified" when every stage passed, "failed" when one failed, otherwise "partial"."""
    statuses = [stage["status"] for stage in stages]
    if "failed" in statuses:
        return "failed"
    return "verified" if all(status == "passed" for status in statuses) else "partial"


def dependency_stage(notebook_path, code_cells):
    """Resolve every %run and sibling-notebook import (cycles, missing, ambiguous, outside the folder are failures)."""
    from backend.sibling_notebooks import NotebookDependencyError, sibling_notebooks

    try:
        found = sibling_notebooks(notebook_path, code_cells, strict=True)
    except NotebookDependencyError as error:
        return {"stage": "notebook_dependencies", "status": "failed", "detail": str(error), "graph": {}}
    return {"stage": "notebook_dependencies", "status": "passed", "detail": None, "graph": found.graph()}


SEVERITY = {"passed": "info", "failed": "error", "unverified": "warning", "unavailable": "warning", "not_run": "warning"}


def contract_entry(stage, status, message=None, code=None, notebook=None, position=None):
    """One validation result in the shape every consumer reads (CLI JSON, compile metadata, preflight,
    validate-project, the dashboard): a stage that did not run is "not_run", never "passed"."""
    position = position or {}
    return {"stage": stage, "status": status, "severity": SEVERITY.get(status, "warning"), "code": code,
            "notebook": os.path.basename(str(notebook)) if notebook else None,
            "cell": position.get("cell"), "line": position.get("line"), "message": message}


def record_validation(output_dir, entries):
    """Store the compile's validation results in .compile_metadata.json, so later checks know what was verified."""
    import json

    path = os.path.join(output_dir, ".compile_metadata.json")
    try:
        with open(path, encoding="utf-8") as handle:
            metadata = json.load(handle)
    except (OSError, ValueError):
        return False
    metadata["validation"] = entries
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2)
    return True


def recorded_validation(output_dir):
    """The validation entries a compile recorded ([] when the app predates the record or it is unreadable)."""
    import json

    try:
        with open(os.path.join(output_dir, ".compile_metadata.json"), encoding="utf-8") as handle:
            entries = json.load(handle).get("validation")
    except (OSError, ValueError, AttributeError):
        return []
    return entries if isinstance(entries, list) else []


def import_verdict(entries):
    """(status, message) of the recorded sandbox import, for checks that gate a deployment on it."""
    for entry in entries:
        if isinstance(entry, dict) and entry.get("stage") == "sandbox_import":
            where = f" (cell {entry['cell']}, line {entry['line']})" if entry.get("cell") else ""
            return entry.get("status"), f"{entry.get('message') or ''}{where}".strip()
    return None, "the compile recorded no import validation (compiled before it was recorded, or by an older version)"


_SCRATCH_ONLY = "NOTEBOOK_API_ISOLATE_SCRATCH_ONLY"
_SCRATCH_ONLY_LOCK = threading.Lock()
_SCRATCH_ONLY_STATE: dict = {"depth": 0, "previous": None}


@contextlib.contextmanager
def scratch_only_probe():
    """While an import probe runs, the notebook's isolated children may write only to their own scratch directory, as
    in the read-only image (runtime.isolated_execution.readable_roots): a top-level write beside a notebook compiled
    from under /tmp fails at compile time, from the CLI and the dashboard alike. Counted, so overlapping probes in one
    dashboard process keep the setting until the last one ends, and the earlier value comes back exactly."""
    with _SCRATCH_ONLY_LOCK:
        if _SCRATCH_ONLY_STATE["depth"] == 0:
            _SCRATCH_ONLY_STATE["previous"] = os.environ.get(_SCRATCH_ONLY)
            os.environ[_SCRATCH_ONLY] = "1"
        _SCRATCH_ONLY_STATE["depth"] += 1
    try:
        yield
    finally:
        with _SCRATCH_ONLY_LOCK:
            _SCRATCH_ONLY_STATE["depth"] -= 1
            if _SCRATCH_ONLY_STATE["depth"] == 0:
                previous = _SCRATCH_ONLY_STATE["previous"]
                if previous is None:
                    os.environ.pop(_SCRATCH_ONLY, None)
                else:
                    os.environ[_SCRATCH_ONLY] = previous
