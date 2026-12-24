"""A runtime failure names the notebook code cell and line, in the X-Error-Location header and on failed tasks."""
import json
import time
import urllib.error
import urllib.request

import pytest

from tests.live_service import KEY, serving

CELLS = (
    "import math\nSCALE = 2\n",
    "# a comment line\ndef boom(x: int) -> int:\n    y = x * SCALE\n    return 1 // (y - y)\n",
    "%env MODE=fast\n# notebook-to-api: background\ndef slow(n: int) -> int:\n    raise ValueError('bad')\n",
)


def _post(url, name, body):
    request = urllib.request.Request(f"{url}/{name}", data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, json.loads(err.read())


@pytest.mark.parametrize("isolate", ["0", "1"])
def test_request_and_task_failures_name_the_notebook_cell_and_line(tmp_path, isolate):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_EXECUTION=isolate) as (url, _):
        status, headers, _ = _post(url, "boom", {"x": 3})
        assert status == 500 and headers["x-error-location"].endswith("(notebook cell 2, line 4)")
        task_id = _post(url, "slow", {"n": 1})[2]["task_id"]
        for _ in range(100):
            request = urllib.request.Request(f"{url}/tasks/{task_id}", headers={"X-API-Key": KEY})
            task = json.loads(urllib.request.urlopen(request, timeout=30).read())
            if task["status"] != "processing":
                break
            time.sleep(0.1)
        assert task["status"] == "failed" and task["error_location"].endswith("(notebook cell 3, line 4)")


def test_the_compile_writes_a_map_for_every_runtime_line(tmp_path):
    from backend.compiler import compile_notebook
    from tests.live_service import write_notebook

    compile_notebook(str(write_notebook(tmp_path / "nb.ipynb", *CELLS)), str(tmp_path / "app"))
    runtime = tmp_path / "app" / "runtime"
    mapping = json.loads((runtime / "notebook_line_map.json").read_text())
    module = (runtime / "notebook_module.py").read_text().split("\n")
    assert len(mapping) == len(module)
    raising = next(i for i, text in enumerate(module) if "1 // (y - y)" in text)
    assert mapping[raising] == [2, 4]
    assert all(entry is None for entry, text in zip(mapping, module) if "_nb_" in text and "def " in text)


def test_without_a_map_the_location_keeps_the_module_line(tmp_path):
    from backend.notebook_location import write_line_map

    assert write_line_map(str(tmp_path / "missing.ipynb"), str(tmp_path)) is False
    assert not (tmp_path / "runtime" / "notebook_line_map.json").exists()
