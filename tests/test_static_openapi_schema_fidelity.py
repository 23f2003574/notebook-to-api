from backend.exporters.static_openapi import build_static_openapi, type_schema


def test_literal_values_keep_their_python_type():
    assert type_schema("Literal[1, 2]") == {"type": "integer", "enum": [1, 2]}
    assert type_schema("Literal[True]") == {"type": "boolean", "const": True}
    assert type_schema("Literal['a', 'b']") == {"type": "string", "enum": ["a", "b"]}


def test_annotated_and_path_are_described():
    assert type_schema("Annotated[int, 'meta']") == {"type": "integer"}
    assert type_schema("pathlib.Path") == {"type": "string", "format": "path"}


def test_untyped_and_decimal_defaults_are_published():
    doc, unsupported = build_static_openapi([{"name": "f", "args": [
        {"name": "y", "has_default": True, "default": 3, "default_is_literal": True},
        {"name": "amt", "type": "decimal.Decimal", "has_default": True, "default": "decimal.Decimal('1.5')", "default_is_literal": False},
    ]}])
    props = doc["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert props["y"]["anyOf"] == [{"type": "integer"}, {"type": "number"}] and props["y"]["default"] == 3
    assert props["amt"]["default"] == "1.5"
    assert unsupported == []


def test_pydantic_field_constraints_are_kept():
    from backend.exporters.static_openapi import collect_models

    models = collect_models(["from pydantic import BaseModel, Field\nclass Item(BaseModel):\n    name: str = Field(..., min_length=2, max_length=10)\n"])
    doc, _ = build_static_openapi([{"name": "f", "args": [{"name": "item", "type": "Item"}]}], models=models)
    name = doc["components"]["schemas"]["Item"]["properties"]["name"]
    assert name["minLength"] == 2 and name["maxLength"] == 10
