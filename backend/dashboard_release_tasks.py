"""Release acceptance (`notebook-to-api release-check`) started from the dashboard and run in the background.

POST /api/release-checks answers at once with a task id; GET /api/release-checks/{id} shows each stage as it
finishes (the same stage entries the CLI reports), then the verdict; DELETE cancels it. A cancelled check stops at
the next stage boundary or while a CLI step runs (that step's whole process group is killed, see
compile_cancellation.run_subprocess); a compiled app started for the live stages is always stopped. The check runs in
a scratch folder of its own, removed when it ends, so it never touches the dashboard's compiled apps.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import uuid

from backend import compile_cancellation, release_check

_TASKS: dict[str, dict] = {}
_LOCK = threading.Lock()
_KEEP_FINISHED = 50


def max_running() -> int:
    """How many release checks may run at once (NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS, default 2)."""
    try:
        return max(1, int(os.environ.get("NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS", "2")))
    except ValueError:
        return 2


class Busy(Exception):
    """As many release checks as allowed are already running."""


def _public(task: dict) -> dict:
    return {key: (list(value) if isinstance(value, list) else value) for key, value in task.items() if not key.startswith("_")}


def start(notebooks: list[str], live: bool = True) -> dict:
    """Start a release check of one notebook (a single release) or of several (a compile-project release). `notebooks`
    are paths the caller has already resolved and checked."""
    with _LOCK:
        if sum(t["status"] in ("running", "cancelling") for t in _TASKS.values()) >= max_running():
            raise Busy
        finished = sorted((t for t in _TASKS.values() if t["finished_at"]), key=lambda t: t["finished_at"])
        for old in finished[: max(0, len(finished) - _KEEP_FINISHED + 1)]:
            _TASKS.pop(old["task_id"], None)
        task_id = uuid.uuid4().hex
        task = {"task_id": task_id, "kind": "project" if len(notebooks) > 1 else "notebook",
                "notebooks": [os.path.basename(n) for n in notebooks], "live": live, "status": "running",
                "verdict": None, "stages": [], "error": None, "started_at": time.time(), "finished_at": None,
                "_scope": None, "_ready": threading.Event()}
        _TASKS[task_id] = task
    threading.Thread(target=_run, args=(task, list(notebooks), live), daemon=True, name=f"release-check-{task_id[:8]}").start()
    task["_ready"].wait(5)
    return _public(task)


def _run(task: dict, notebooks: list[str], live: bool) -> None:
    task["_scope"] = compile_cancellation.install()
    task["_ready"].set()
    workdir = tempfile.mkdtemp(prefix="n2a-release-check-")
    token = release_check._ON_STAGE.set(lambda entry: task["stages"].append(entry))
    try:
        output = os.path.join(workdir, "app")
        if len(notebooks) == 1:
            result = release_check.release_check(notebooks[0], output, live=live)
        else:
            folder = os.path.join(workdir, "notebooks")
            os.makedirs(folder)
            for path in notebooks:
                shutil.copy2(path, os.path.join(folder, os.path.basename(path)))
            result = release_check.release_check_project(folder, output, live=live)
        task["stages"][:] = result["stages"]  # the final word, in the CLI's order
        ended = {"status": result["status"], "verdict": result["status"]}
    except compile_cancellation.CompileCancelled:
        ended = {"status": "cancelled"}
    except Exception as exc:  # reported on the task: a release check that could not run is never "passed"
        ended = {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
    finally:
        release_check._ON_STAGE.reset(token)
        shutil.rmtree(workdir, ignore_errors=True)
    # finished_at first: a poller that sees the final status also sees when it ended
    task["finished_at"] = time.time()
    task.update(ended)


def get(task_id: str) -> dict | None:
    task = _TASKS.get(task_id)
    return _public(task) if task else None


def cancel(task_id: str) -> dict | None:
    """Ask a running check to stop; None when there is no such task. A finished task is returned unchanged."""
    task = _TASKS.get(task_id)
    if task is None:
        return None
    if task["status"] == "running" and task["_scope"] is not None:
        task["status"] = "cancelling"
        task["_scope"].set()
    return _public(task)
