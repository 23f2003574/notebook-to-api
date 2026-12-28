"""A background task reports how far it is with notebook_progress(fraction, message): GET /tasks/{id} shows
`progress` {fraction, message, updated_at} while it runs, in the in-process and the isolated mode, clamped and
bounded, kept by the persisted task store, and handed to the SDKs' on_progress callbacks."""
import json
import threading
import time
import urllib.request

import pytest

from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk
from tests.live_service import KEY, serving

NOTEBOOK = ("import time, os\n\n# notebook-to-api: background\n"
            "def crunch(n: int) -> int:\n"
            "    gate = os.environ.get('GATE_DIR', '/nonexistent')\n"
            "    notebook_progress(0.25, 'loading')\n"
            "    for _ in range(300):\n"
            "        if os.path.exists(os.path.join(gate, 'step1')):\n            break\n"
            "        time.sleep(0.05)\n"
            "    notebook_progress(7, 'x' * 1000)\n"
            "    for _ in range(300):\n"
            "        if os.path.exists(os.path.join(gate, 'step2')):\n            break\n"
            "        time.sleep(0.05)\n"
            "    return n\n\n"
            "def plain(n: int) -> int:\n    notebook_progress(0.5)\n    return n\n")


def _get(url, path):
    request = urllib.request.Request(url + path, headers={"X-API-Key": KEY})
    return json.loads(urllib.request.urlopen(request, timeout=30).read())


def _post(url, path, body):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(request, timeout=30).read())


def _until(fetch, check, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = fetch()
        if check(value):
            return value
        time.sleep(0.05)
    raise AssertionError(f"never reached: {value}")


@pytest.mark.parametrize("isolated", ["0", "1"])
def test_progress_is_shown_while_the_task_runs_and_kept(tmp_path, isolated):
    gate = tmp_path / "gate"
    gate.mkdir()
    store = tmp_path / "tasks.json"
    with serving(tmp_path, NOTEBOOK, GATE_DIR=str(gate), NOTEBOOK_API_ISOLATE_EXECUTION=isolated,
                 NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0", NOTEBOOK_API_ISOLATE_WRITE_ALLOW=str(tmp_path),
                 NOTEBOOK_API_TASK_STORE_PATH=str(store)) as (url, _):
        task_id = _post(url, "/crunch", {"n": 3})["task_id"]
        first = _until(lambda: _get(url, f"/tasks/{task_id}"), lambda t: (t.get("progress") or {}).get("fraction") == 0.25)
        assert first["status"] == "processing" and first["progress"]["message"] == "loading"
        assert isinstance(first["progress"]["updated_at"], float)
        (gate / "step1").touch()
        second = _until(lambda: _get(url, f"/tasks/{task_id}"), lambda t: (t.get("progress") or {}).get("fraction") == 1.0)
        assert len(second["progress"]["message"]) == 200  # clamped to 1.0, message bounded
        journal = tmp_path / "tasks.json.journal"
        deadline = time.monotonic() + 15  # the store writes progress a moment after the API shows it
        while True:
            persisted = (store.read_text() if store.exists() else "") + (journal.read_text() if journal.exists() else "")
            if '"fraction": 1.0' in persisted or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        assert '"fraction": 1.0' in persisted
        (gate / "step2").touch()
        done = _until(lambda: _get(url, f"/tasks/{task_id}"), lambda t: t["status"] != "processing")
        assert done["status"] == "completed" and done["result"] == 3
        # outside a background task the call does nothing
        assert _post(url, "/plain", {"n": 4}) == {"result": 4}


def test_the_sdks_hand_progress_to_a_callback(tmp_path):
    gate = tmp_path / "gate"
    gate.mkdir()
    with serving(tmp_path, NOTEBOOK, GATE_DIR=str(gate), NOTEBOOK_API_ISOLATE_EXECUTION="0") as (url, served):
        generate_python_sdk(served, str(tmp_path / "client.py"))
        generate_typescript_sdk(served, str(tmp_path / "client.ts"))
        import importlib.util

        spec = importlib.util.spec_from_file_location("progress_client", tmp_path / "client.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        client = module.NotebookAPIClient(url, api_key=KEY)
        seen = []

        def release():
            _until(lambda: seen, lambda s: bool(s))
            (gate / "step1").touch()
            _until(lambda: seen, lambda s: len(s) >= 2)
            (gate / "step2").touch()

        helper = threading.Thread(target=release)
        helper.start()
        assert client.crunch_result({"n": 5}, poll_interval=0.05, timeout=30, on_progress=seen.append) == 5
        helper.join(30)
        assert [p["fraction"] for p in seen][:2] == [0.25, 1.0]
        ts = (tmp_path / "client.ts").read_text()
        assert "onProgress?: (progress: TaskProgress) => void" in ts and "export interface TaskProgress" in ts
