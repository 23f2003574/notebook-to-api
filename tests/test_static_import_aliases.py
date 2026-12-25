"""The compile-time openapi.json reads the notebook's import aliases (`import typing as t`, `from datetime import date
as Day`) without evaluating anything, so aliased annotations are typed exactly as the running app types them."""
import json

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import build_static_openapi, import_aliases, type_schema
from tests.live_service import serving

ALIASED = ("import typing as t\nimport datetime as dt\nfrom datetime import date as Day\nimport decimal\nimport uuid as u\n"
           "import typing_extensions as te\nimport collections.abc as cabc\n")
FUNCS = ("def a(x: t.Optional[int] = None, y: t.List[str] = []) -> t.Dict[str, int]:\n    return {'n': len(y)}\n\n"
         "def b(d: Day, k: u.UUID) -> str:\n    return str(d) + str(k)\n\n"
         "def c(m: decimal.Decimal) -> decimal.Decimal:\n    return m\n\n"
         "def e(w: dt.date) -> dt.timedelta:\n    return dt.timedelta(days=1)\n\n"
         "def f(s: cabc.Sequence[int], z: te.Literal['p', 'q'] = 'p') -> t.Tuple[int, str]:\n    return (len(s), z)\n")


def test_import_aliases_map_local_names_to_qualified_names():
    found = import_aliases([ALIASED])
    assert found["t"] == "typing" and found["dt"] == "datetime" and found["Day"] == "datetime.date"
    assert found["u"] == "uuid" and found["te"] == "typing_extensions" and found["cabc"] == "collections.abc"
    assert "decimal" not in found  # a plain `import decimal` names itself


def test_later_definitions_shadow_an_alias_deterministically():
    found = import_aliases(["import typing as t\nfrom datetime import date as Day\n", "t = 3\nclass Day:\n    pass\n"])
    assert "t" not in found and "Day" not in found
    assert import_aliases(["t = 3\n", "import typing as t\n"]) == {"t": "typing"}


def test_aliased_annotations_are_typed_and_nothing_is_unsupported():
    functions = [{"name": "g", "args": [{"name": "x", "type": "t.Optional[int]", "has_default": True, "default": None},
                                          {"name": "d", "type": "Day"}],
                  "return_type": "t.List[dt.datetime]", "docstring": ""}]
    document, unsupported = build_static_openapi(functions, aliases=import_aliases([ALIASED]))
    assert unsupported == []
    text = json.dumps(document)
    assert '"format": "date"' in text and '"format": "date-time"' in text and "x-unsupported-type" not in text
    # Without the aliases the same annotations stay flagged, and nothing outside a build keeps them.
    _, flagged = build_static_openapi(functions)
    assert "Day" in flagged
    assert "x-unsupported-type" in type_schema("t.Optional[int]")


def test_a_notebook_class_named_like_an_alias_wins():
    models = {"Day": {"kind": "model", "fields": []}}
    functions = [{"name": "g", "args": [{"name": "d", "type": "Day"}], "return_type": "str", "docstring": ""}]
    document, _ = build_static_openapi(functions, models=models, aliases={"Day": "datetime.date"})
    assert "#/components/schemas/Day" in json.dumps(document)


def test_aliased_notebook_contract_matches_the_served_app(tmp_path):
    with serving(tmp_path, ALIASED, FUNCS) as (_url, served):
        static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
        assert "x-unsupported-type" not in json.dumps(static)
        assert compare_contracts(static, json.loads(open(served).read())) == []
