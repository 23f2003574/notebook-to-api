from backend.exporters.static_openapi import build_static_openapi, type_schema


def test_annotated_field_limits_reach_the_compile_time_schema():
    assert type_schema("Annotated[int, Field(ge=1, le=5)]") == {"type": "integer", "minimum": 1, "maximum": 5}
    assert type_schema("Annotated[str, Field(min_length=2, pattern='^a')]") == {
        "type": "string", "minLength": 2, "pattern": "^a"}


def test_annotated_limits_survive_optional_and_function_parameters():
    schema = type_schema("Optional[Annotated[int, Field(gt=0)]]")
    assert {"type": "integer", "exclusiveMinimum": 0} in schema["anyOf"]
    document, _ = build_static_openapi([{"name": "f", "args": [{"name": "n", "type": "Annotated[int, Field(ge=1, le=5)]"}]}])
    body = document["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert body["properties"]["n"] == {"type": "integer", "minimum": 1, "maximum": 5}


def test_non_literal_limits_are_left_out():
    assert type_schema("Annotated[int, Field(ge=LIMIT)]") == {"type": "integer"}
