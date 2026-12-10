"""The compile-time/runtime OpenAPI comparison treats property names literally and compares response bodies."""
from backend.exporters.openapi_contract import compare_contracts, normalize_schema


def _doc(request=None, responses=None, schemas=None):
    op = {"responses": responses if responses is not None else {"200": {"description": "ok"}}}
    if request is not None:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": request}}}
    return {"paths": {"/f": {"post": op}}, "components": {"schemas": schemas or {}}}


def _body(schema, status="200"):
    return {status: {"description": "ok", "content": {"application/json": {"schema": schema}}}}


def _obj(**props):
    return {"type": "object", "properties": props, "required": sorted(props)}


def test_properties_named_title_and_description_are_compared():
    for name in ("title", "description"):
        a = _doc(_obj(**{name: {"type": "string"}}))
        b = _doc(_obj(**{name: {"type": "integer"}}))
        assert any("request contract differs" in f for f in compare_contracts(a, b)), name


def test_annotation_text_is_not_drift():
    a = _doc(_obj(x={"type": "string", "title": "X", "description": "one"}))
    b = _doc(_obj(x={"type": "string", "title": "Other", "description": "two"}))
    assert compare_contracts(a, b) == []


def test_a_missing_or_changed_response_property_is_drift():
    base = _doc(responses=_body(_obj(a={"type": "integer"}, b={"type": "string"})))
    missing = _doc(responses=_body(_obj(a={"type": "integer"})))
    changed = _doc(responses=_body(_obj(a={"type": "integer"}, b={"type": "number"})))
    assert any("response body for 200 differs" in f for f in compare_contracts(base, missing))
    assert any("response body for 200 differs" in f for f in compare_contracts(base, changed))
    assert compare_contracts(base, base) == []


def test_requiredness_and_enums_in_responses_are_compared():
    a = _doc(responses=_body({"type": "object", "properties": {"m": {"enum": ["a", "b"]}}, "required": ["m"]}))
    b = _doc(responses=_body({"type": "object", "properties": {"m": {"enum": ["a", "c"]}}, "required": ["m"]}))
    c = _doc(responses=_body({"type": "object", "properties": {"m": {"enum": ["a", "b"]}}}))
    assert compare_contracts(a, b) and compare_contracts(a, c)


def test_refs_are_dereferenced_nested_and_array_items_compared():
    a = _doc(responses=_body({"type": "array", "items": {"$ref": "#/components/schemas/Item"}}),
             schemas={"Item": _obj(inner={"$ref": "#/components/schemas/Inner"}), "Inner": _obj(n={"type": "integer"})})
    same_inline = _doc(responses=_body({"type": "array", "items": _obj(inner=_obj(n={"type": "integer"}))}))
    drift = _doc(responses=_body({"type": "array", "items": {"$ref": "#/components/schemas/Item"}}),
                 schemas={"Item": _obj(inner={"$ref": "#/components/schemas/Inner"}), "Inner": _obj(n={"type": "string"})})
    assert compare_contracts(a, same_inline) == []
    assert any("response body" in f for f in compare_contracts(a, drift))


def test_recursive_schemas_terminate():
    schemas = {"Node": {"type": "object", "properties": {"next": {"$ref": "#/components/schemas/Node"}}}}
    doc = _doc(responses=_body({"$ref": "#/components/schemas/Node"}), schemas=schemas)
    assert compare_contracts(doc, doc) == []
    assert "$cycle" in str(normalize_schema(doc, {"$ref": "#/components/schemas/Node"}))


def test_every_status_is_compared_independently():
    a = _doc(responses={**_body(_obj(a={"type": "integer"})), **_body(_obj(e={"type": "string"}), "422")})
    b = _doc(responses={**_body(_obj(a={"type": "integer"})), **_body(_obj(e={"type": "integer"}), "422")})
    findings = compare_contracts(a, b)
    assert len(findings) == 1 and "for 422" in findings[0]


def test_content_types_are_compared():
    a = _doc(responses={"200": {"description": "x", "content": {"application/json": {"schema": {"type": "string"}}}}})
    b = _doc(responses={"200": {"description": "x", "content": {"text/plain": {"schema": {"type": "string"}}}}})
    assert compare_contracts(a, b)


def test_framework_validation_error_shape_is_release_specific_not_drift():
    ref = {"$ref": "#/components/schemas/HTTPValidationError"}
    old = _doc(responses=_body(ref, "422"), schemas={"HTTPValidationError": _obj(detail={"type": "array"})})
    new = _doc(responses=_body(ref, "422"), schemas={"HTTPValidationError": _obj(detail={"type": "array"}, extra={})})
    assert compare_contracts(old, new) == []
