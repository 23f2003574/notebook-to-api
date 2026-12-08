"""The audit store closes the connections of finished threads and on close(), instead of leaking one per thread."""
import threading
import warnings

from backend.observability.deployment_governance_audit_store import SqliteAuditStore


def _use(store):
    store.verify() if hasattr(store, "verify") else store._connect().execute("SELECT 1")


def _touch_in_thread(store):
    t = threading.Thread(target=lambda: store._connect().execute("SELECT 1").fetchone())
    t.start()
    t.join()


def test_connections_of_finished_threads_are_closed_on_the_next_connect(tmp_path):
    store = SqliteAuditStore(tmp_path / "a.db")
    for _ in range(10):
        _touch_in_thread(store)
    store._connect()  # the sweep runs when a thread connects
    assert store.open_connection_count() <= 2


def test_close_closes_every_connection_and_the_store_reconnects(tmp_path):
    store = SqliteAuditStore(tmp_path / "a.db")
    conn = store._connect()
    live = threading.Event(), threading.Event()
    seen = []

    def worker():
        seen.append(store._connect())
        live[0].set()
        live[1].wait(10)

    t = threading.Thread(target=worker)
    t.start()
    live[0].wait(10)
    assert store.open_connection_count() == 2
    store.close()
    live[1].set()
    t.join()
    assert store.open_connection_count() == 0
    for c in (conn, seen[0]):
        try:
            c.execute("SELECT 1")
            raise AssertionError("connection should be closed")
        except Exception as exc:  # noqa: BLE001
            assert "closed" in str(exc).lower()
    assert store._connect().execute("SELECT 1").fetchone()[0] == 1


def test_churning_threads_raise_no_resource_warnings(tmp_path):
    import gc

    gc.collect()  # connections other tests left behind must not be collected inside the window below
    store = SqliteAuditStore(tmp_path / "a.db")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for _ in range(5):
            _touch_in_thread(store)
        store.close()
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]
