"""Every way the rollout check can fail puts the previous image back and reports restoration separately."""
import types

import pytest
from fastapi import HTTPException

from backend.routes import upload

TARGET = {"namespace": "p", "deployment": "app", "container": "app", "context": None, "dry_run": False}


def _run(monkeypatch, rollout_failures, restore_fails=False):
    calls = []

    def fake(args, cwd, timeout=None):
        calls.append((list(args), timeout))
        if "rollout" in args:
            failure = rollout_failures.pop(0) if rollout_failures else None
            if isinstance(failure, BaseException):
                raise failure
            return types.SimpleNamespace(returncode=failure or 0, stdout="", stderr="boom" if failure else "")
        if "set" in args and restore_fails and args[-1] == "app=img:old":
            return types.SimpleNamespace(returncode=1, stdout="", stderr="denied")
        out = "app" if "containers[*].name" in " ".join(args) else "img:old"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(upload, "_run_kubectl", fake)
    try:
        result = upload._apply_rollback_to_cluster(TARGET, "img:new", ".")
        return result, None, calls
    except HTTPException as exc:
        return None, exc, calls


def _sets(calls):
    return [c[0][-1] for c in calls if "set" in c[0]]


@pytest.mark.parametrize("failure", [HTTPException(504, "timed out"), HTTPException(503, "kubectl missing"), RuntimeError("unexpected"), 1])
def test_every_failed_verification_restores_the_previous_image(monkeypatch, failure):
    _, exc, calls = _run(monkeypatch, [failure])
    assert exc.status_code == 502 and exc.headers["X-Rollback-Restored"] == "true"
    assert _sets(calls) == ["app=img:new", "app=img:old"]
    assert "was restored" in exc.detail and "did not complete" in exc.detail


def test_a_failed_restore_is_reported_and_never_claimed(monkeypatch):
    _, exc, calls = _run(monkeypatch, [HTTPException(504, "timed out")], restore_fails=True)
    assert exc.headers["X-Rollback-Restored"] == "false" and "FAILED" in exc.detail and "timed out" in exc.detail


def test_a_restore_whose_own_rollout_times_out_is_not_reported_restored(monkeypatch):
    _, exc, _ = _run(monkeypatch, [1, HTTPException(504, "late")])
    assert exc.headers["X-Rollback-Restored"] == "false" and "needs attention" in exc.detail or "FAILED" in exc.detail


def test_a_successful_rollout_does_not_restore(monkeypatch):
    result, exc, calls = _run(monkeypatch, [])
    assert exc is None and result["applied"] is True and _sets(calls) == ["app=img:new"]


def test_the_rollout_wait_outlives_kubectls_own_timeout(monkeypatch):
    _, _, calls = _run(monkeypatch, [])
    timeout = next(t for a, t in calls if "rollout" in a)
    assert timeout == upload.KUBECTL_TIMEOUT_SECONDS + upload.KUBECTL_ROLLOUT_GRACE_SECONDS


def test_a_timed_out_set_image_is_restored_and_reported(monkeypatch):
    from types import SimpleNamespace as NS

    from fastapi import HTTPException

    import backend.routes.upload as upload

    calls = []

    def fake(args, cwd, timeout=None):
        calls.append(list(args))
        joined = " ".join(args)
        if "containers[*].name" in joined:
            return NS(returncode=0, stdout="app", stderr="")
        if "jsonpath" in joined:
            return NS(returncode=0, stdout="old:1", stderr="")
        if "set" in args and not any("old:1" in a for a in args):
            raise HTTPException(status_code=504, detail="set image timed out")
        return NS(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(upload, "_run_kubectl", fake)
    target = {"context": None, "namespace": "ns", "deployment": "app", "container": "app", "dry_run": False}
    with pytest.raises(HTTPException) as caught:
        upload._apply_rollback_to_cluster(target, "reg/app@sha256:" + "a" * 64, ".")
    assert caught.value.status_code == 502
    assert caught.value.headers["X-Rollback-Restored"] == "true"
    assert any("app=old:1" in " ".join(c) for c in calls)
