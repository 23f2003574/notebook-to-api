"""An instance with nothing to serialize is an error, not a successful empty object."""
import json
import urllib.error
import urllib.request

import pytest

from tests.live_service import KEY, serving

SOURCE = '''
from dataclasses import dataclass
class Blank:
    pass
class Point:
    def __init__(self):
        self.x = 1
@dataclass
class Row:
    a: int = 2
def blank() -> dict:
    return Blank()
def nested() -> dict:
    return {"k": [Blank()]}
def point() -> dict:
    return Point()
def row() -> dict:
    return Row()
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
def test_attributeless_instances_fail_and_others_serialize(tmp_path, isolate):
    with serving(tmp_path, SOURCE, NOTEBOOK_API_ISOLATE_EXECUTION=isolate) as (url, _):
        for name in ("blank", "nested"):
            status, body = _call(url, name)
            assert status == 500 and "Blank" in body, (name, status, body)
        assert json.loads(_call(url, "point")[1]) == {"result": {"x": 1}}
        assert json.loads(_call(url, "row")[1]) == {"result": {"a": 2}}
