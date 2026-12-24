"""Results never leak private attributes, and unsupported objects fail with a readable error in both modes."""
import json
import urllib.error
import urllib.request

import pytest

from tests.live_service import KEY, serving

SOURCE = '''
from dataclasses import dataclass
class Priv:
    def __init__(self):
        self._token = "hunter2"
        self.ok = 1
class OnlyPrivate:
    def __init__(self):
        self._token = "hunter2"
class Slotted:
    __slots__ = ("a", "_b")
    def __init__(self):
        self.a = 1
        self._b = "hidden"
@dataclass
class Row:
    a: int = 2
def priv() -> dict:
    return Priv()
def nested_priv() -> list:
    return [{"k": Priv()}]
def only_private() -> dict:
    return OnlyPrivate()
def slotted() -> dict:
    return Slotted()
def bare() -> dict:
    return object()
def row() -> dict:
    return Row()
def plain() -> dict:
    return {"_kept": 1}
'''


def _call(url, name):
    request = urllib.request.Request(f"{url}/{name}", data=b"{}", method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode()


@pytest.mark.parametrize("isolate", ["0", "1"])
def test_private_state_is_never_returned(tmp_path, isolate):
    with serving(tmp_path, SOURCE, NOTEBOOK_API_ISOLATE_EXECUTION=isolate, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        assert json.loads(_call(url, "priv")[1]) == {"result": {"ok": 1}}
        assert json.loads(_call(url, "nested_priv")[1]) == {"result": [{"k": {"ok": 1}}]}
        assert json.loads(_call(url, "slotted")[1]) == {"result": {"a": 1}}
        status, body = _call(url, "only_private")
        assert status == 500 and "OnlyPrivate" in body and "hunter2" not in body
        status, body = _call(url, "bare")
        assert status == 500 and "'object'" in body and "vars()" not in body, body
        assert json.loads(_call(url, "row")[1]) == {"result": {"a": 2}}
        assert json.loads(_call(url, "plain")[1]) == {"result": {"_kept": 1}}  # dict keys are data, not private state
