"""A task is never visible as final without its finish time (so retention never judges it by its creation time)."""
import threading
import time

from tests.test_task_retention import _boot


def test_cancelling_a_finished_task_is_one_registry_write(tmp_path, monkeypatch):
    module = _boot(tmp_path, monkeypatch)
    module.TASKS["t"] = {"status": "completed", "created_at": time.time() - 1000, "finished_at": time.time() - 500, "result": {"x": 1}}
    assert module._cancel_finished_task("t") is True
    task = module.TASKS["t"]
    assert task["status"] == "cancelled" and "result" not in task and time.time() - task["finished_at"] < 5
    assert module._cancel_finished_task("gone") is False


def test_cancel_landing_after_completion_never_exposes_a_final_task_without_finish_time(tmp_path, monkeypatch):
    module = _boot(tmp_path, monkeypatch)
    problems, stop = [], threading.Event()

    def evictor():
        while not stop.is_set():
            module._evict_expired_tasks()

    def observer():
        while not stop.is_set():
            for task in list(module.TASKS.values()):
                snapshot = dict(task)
                if snapshot.get("status") in ("completed", "failed", "cancelled") and "finished_at" not in snapshot:
                    problems.append(snapshot)
                if snapshot.get("status") == "cancelled" and "result" in snapshot:
                    problems.append(snapshot)

    def canceller():
        for i in range(400):
            tid = f"c{i}"
            module.TASKS[tid] = {"status": "completed", "created_at": time.time() - 1000, "finished_at": time.time() - 1000, "result": i}
            module._cancel_finished_task(tid)
            module.TASKS.pop(tid, None)

    workers = [threading.Thread(target=evictor) for _ in range(2)] + [threading.Thread(target=observer)]
    for t in workers:
        t.start()
    main = threading.Thread(target=canceller)
    main.start()
    main.join(60)
    stop.set()
    for t in workers:
        t.join(10)
    assert not problems and not main.is_alive()


def test_every_terminal_write_in_the_generated_app_goes_through_one_update(tmp_path, monkeypatch):
    module = _boot(tmp_path, monkeypatch)
    source = open(module.__file__).read()
    assert "TASKS[task_id]['status'] = 'cancelled'" not in source
    assert "_cancel_finished_task(task_id)" in source
