import os
import threading

from backend.runtime import isolated_execution as ie


def test_a_child_forked_while_another_thread_holds_a_module_lock_can_still_take_it():
    held, release = threading.Event(), threading.Event()

    def holder():
        with ie._ACTIVE_LOCK:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    try:
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                got = ie._ACTIVE_LOCK.acquire(timeout=1) and ie._FORK_LOCK.acquire(timeout=1) and ie._METRICS_LOCK.acquire(timeout=1)
                os.write(write, b"1" if got else b"0")
            finally:
                os._exit(0)
        os.close(write)
        assert os.read(read, 1) == b"1"
        os.waitpid(pid, 0)
    finally:
        release.set()
        thread.join(5)
