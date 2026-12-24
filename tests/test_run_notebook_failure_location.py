"""A failure inside a `%run` notebook names that notebook, its code cell and line, in both execution modes."""
import json
import urllib.error
import urllib.request

import pytest

from tests.live_service import KEY, serving, write_notebook

HELPER = ("LIMIT = 3\n", "def inner(n):\n    return 1 / n\n")
MAIN = ("%run helper.ipynb\n", "def outer(n: int) -> float:\n    return inner(n)\n")


def _failure(url):
    request = urllib.request.Request(f"{url}/outer", data=json.dumps({"n": 0}).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=60)
    return caught.value.headers.get("X-Error-Location") or "", caught.value.headers.get("X-Error-Type")


@pytest.mark.parametrize("isolated", ["1", "0"])
def test_location_names_the_run_notebook_cell_and_line(tmp_path, isolated):
    write_notebook(tmp_path / "helper.ipynb", *HELPER)
    with serving(tmp_path, *MAIN, NOTEBOOK_API_ISOLATE_EXECUTION=isolated, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        location, error_type = _failure(url)
    assert error_type == "ZeroDivisionError"
    assert "(helper.ipynb cell 2, line 2)" in location, location
    assert location.startswith("helper.py:") and " in inner " in location


def test_only_shipped_notebooks_are_read(tmp_path):
    from backend.runtime.isolated_execution import _run_notebook_location

    other = tmp_path / "plain.py"
    other.write_text("# --- from x.ipynb, code cell 1 ---\nboom()\n")
    assert _run_notebook_location(str(other), 2, "f") is None
    shipped = tmp_path / "_notebooks" / "x.py"
    shipped.parent.mkdir()
    shipped.write_text(other.read_text())
    assert _run_notebook_location(str(shipped), 2, "f") == "x.py:2 in f (x.ipynb cell 1, line 1)"
    assert _run_notebook_location(str(shipped), 1, "f") is None  # the marker line itself belongs to no cell
