import multiprocessing as mp
import time

import pytest
from fastapi import HTTPException

import backend.routes.upload as upload

TARGET = {"context": None, "namespace": "ns", "deployment": "app"}


def _hold(upload_dir, ready, release):
    upload.UPLOAD_DIR = upload_dir
    with upload._cluster_target_lock(TARGET):
        ready.set()
        release.wait(20)


def test_a_second_process_is_refused_while_a_rollback_holds_the_target(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path))
    ready, release = mp.Event(), mp.Event()
    holder = mp.get_context("fork").Process(target=_hold, args=(str(tmp_path), ready, release))
    holder.start()
    try:
        assert ready.wait(10)
        with pytest.raises(HTTPException) as caught:
            with upload._cluster_target_lock(TARGET, wait_seconds=0.2):
                pytest.fail("entered while another process held the lock")
        assert caught.value.status_code == 409 and caught.value.headers["Retry-After"]
        with upload._cluster_target_lock({**TARGET, "deployment": "other"}, wait_seconds=0.2):
            pass  # a different workload is independent
    finally:
        release.set()
        holder.join(10)
    with upload._cluster_target_lock(TARGET, wait_seconds=1):
        pass  # released with the holder


def test_no_cluster_means_no_lock():
    started = time.monotonic()
    with upload._cluster_target_lock(None):
        pass
    assert time.monotonic() - started < 0.5
