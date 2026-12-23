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

STAGE_STATUSES = ("passed", "failed", "unverified", "unavailable", "not_run")


def static_stage(status):
    """`validate`'s own pass/warn/fail verdict as a stage."""
    return {"stage": "static_inspection", "status": {"pass": "passed", "warn": "passed", "fail": "failed"}[status],
            "detail": None if status == "pass" else f"static verdict: {status}"}


def not_run_import_stage():
    return {"stage": "sandbox_import", "status": "not_run",
            "detail": "the notebook was not imported; pass --check-imports to run it inside the execution sandbox"}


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
