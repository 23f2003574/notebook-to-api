"""Schema forms that accept exactly the same values are not drift; a real difference still is."""
from backend.exporters.openapi_contract import compare_contracts, normalize_schema


def _doc(schema):
    return {"paths": {"/f": {"post": {"responses": {"200": {"description": "ok"}},
                                      "requestBody": {"content": {"application/json": {"schema": schema}}}}}}}


def _body(**props):
    return {"type": "object", "properties": props}


def test_additional_properties_empty_schema_equals_true():
    static = _doc(_body(kwargs={"type": "object", "additionalProperties": {}}))
    live = _doc(_body(kwargs={"type": "object", "additionalProperties": True}))
    assert compare_contracts(static, live) == []


def test_integral_float_limits_equal_integers():
    static = _doc(_body(n={"type": "number", "exclusiveMinimum": 0, "multipleOf": 2}))
    live = _doc(_body(n={"type": "number", "exclusiveMinimum": 0.0, "multipleOf": 2.0}))
    assert compare_contracts(static, live) == []
    assert normalize_schema({}, {"minimum": 0.0})["minimum"].__class__ is int


def test_real_differences_are_still_drift():
    assert compare_contracts(_doc(_body(n={"type": "number", "minimum": 0})), _doc(_body(n={"type": "number", "minimum": 0.5})))
    assert compare_contracts(_doc(_body(k={"type": "object", "additionalProperties": {}})),
                             _doc(_body(k={"type": "object", "additionalProperties": False})))
    assert compare_contracts(_doc(_body(k={"type": "object", "additionalProperties": {}})),
                             _doc(_body(k={"type": "object", "additionalProperties": {"type": "integer"}})))


def test_a_single_entry_allof_is_the_schema_it_wraps():
    color = {"type": "string", "enum": ["red", "blue"]}
    static = _doc(_body(c={"allOf": [{"$ref": "#/components/schemas/Color"}], "default": "red"}))
    static["components"] = {"schemas": {"Color": color}}
    live = _doc(_body(c={**color, "default": "red"}))
    assert compare_contracts(static, live) == []


def test_allof_wrappers_that_change_the_schema_are_still_drift():
    # two entries: an intersection, not a wrapper
    assert compare_contracts(_doc(_body(n={"allOf": [{"type": "integer"}, {"minimum": 1}]})), _doc(_body(n={"type": "integer"})))
    # a sibling that collides with the wrapped schema is not merged away
    assert compare_contracts(_doc(_body(n={"allOf": [{"type": "integer", "minimum": 0}], "minimum": 5})),
                             _doc(_body(n={"type": "integer", "minimum": 0})))
    assert compare_contracts(_doc(_body(n={"allOf": [{"type": "integer"}], "default": 1})),
                             _doc(_body(n={"type": "integer", "default": 2})))


def test_an_enum_default_in_a_dataclass_is_not_drift(tmp_path):
    import json

    from tests.live_service import serving
    cells = ("import enum\nfrom dataclasses import dataclass\n",
             "class Color(enum.Enum):\n    RED = 'red'\n    BLUE = 'blue'\n",
             "@dataclass\nclass Paint:\n    color: Color = Color.RED\n",
             "def mix(p: Paint) -> Paint:\n    return p\n")
    with serving(tmp_path, *cells, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served_path):
        served = json.loads(open(served_path).read())
    static = json.loads(open(tmp_path / "livesvc" / "openapi.json").read())
    assert compare_contracts(static, served) == []


def test_an_empty_required_list_equals_none_and_a_real_one_is_compared():
    assert compare_contracts(_doc(_body(p={"type": "object", "required": []})), _doc(_body(p={"type": "object"}))) == []
    assert compare_contracts(_doc(_body(p={"type": "object", "required": ["a"]})), _doc(_body(p={"type": "object"})))
