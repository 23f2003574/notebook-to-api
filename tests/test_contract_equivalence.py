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
