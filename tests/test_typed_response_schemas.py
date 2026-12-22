"""Pydantic models, dataclasses and TypedDicts in annotations become real schemas, not x-unsupported-type."""
import json
import textwrap

import pytest

from backend.exporters.static_openapi import build_static_openapi, collect_models, type_schema

SOURCE = textwrap.dedent('''
    from dataclasses import dataclass, field
    from typing import List, Optional, TypedDict, NotRequired
    from pydantic import BaseModel, Field

    class Address(BaseModel):
        city: str
        zip: Optional[str] = None

    class Person(BaseModel):
        name: str = Field(..., description="Full name")
        age: int = 0
        address: Address
        tags: List[str] = Field(default_factory=list)

    class Employee(Person):
        salary: float

    @dataclass
    class Point:
        x: float
        y: float = 0.0
        label: str = field(default="p")

    class Opts(TypedDict, total=False):
        verbose: bool

    class Row(TypedDict):
        id: int
        note: NotRequired[str]
''')


def _fn(name, ret, args=()):
    return {"name": name, "return_type": ret, "args": list(args), "docstring": ""}


@pytest.fixture(scope="module")
def models():
    return collect_models([SOURCE, "this is not python(", "%pip install x"])


def test_each_kind_of_model_is_found_with_required_fields(models):
    assert {n: m["kind"] for n, m in models.items()} == {"Address": "pydantic", "Person": "pydantic", "Employee": "pydantic",
                                                         "Point": "dataclass", "Opts": "typeddict", "Row": "typeddict"}
    person = {f["name"]: f for f in models["Person"]["fields"]}
    assert person["name"]["required"] and person["name"]["description"] == "Full name"
    assert not person["age"]["required"] and person["age"]["default"] == 0
    assert person["address"]["required"] and not person["tags"]["required"]
    assert [f["name"] for f in models["Employee"]["fields"]] == ["name", "age", "address", "tags", "salary"]  # inherited
    point = {f["name"]: f for f in models["Point"]["fields"]}
    assert point["x"]["required"] and not point["y"]["required"] and not point["label"]["required"]
    assert not any(f["required"] for f in models["Opts"]["fields"])  # total=False
    row = {f["name"]: f for f in models["Row"]["fields"]}
    assert row["id"]["required"] and not row["note"]["required"] and row["note"]["type"] == "str"


def test_a_model_return_type_is_a_ref_with_nested_models_and_collections(models):
    unsupported = set()
    doc, flagged = build_static_openapi([_fn("who", "Person"), _fn("many", "List[Employee]"), _fn("pt", "Optional[Point]")],
                                        models=models)
    schemas = doc["components"]["schemas"]
    assert set(schemas) - {"HTTPValidationError", "ValidationError"} == {"Address", "Employee", "Person", "Point"}
    assert flagged == [] and not unsupported
    result = lambda n: doc["paths"][f"/{n}"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]  # noqa: E731
    assert result("who") == {"$ref": "#/components/schemas/Person"}
    assert result("many") == {"type": "array", "items": {"$ref": "#/components/schemas/Employee"}}
    assert result("pt") == {"anyOf": [{"$ref": "#/components/schemas/Point"}, {"type": "null"}]}
    person = schemas["Person"]
    assert person["required"] == ["name", "address"]
    assert person["properties"]["address"] == {"$ref": "#/components/schemas/Address"}
    assert person["properties"]["name"]["description"] == "Full name"
    assert schemas["Address"]["properties"]["zip"] == {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}
    json.dumps(doc)  # serialisable


def test_request_arguments_may_be_models_too(models):
    doc, _ = build_static_openapi([_fn("take", "int", [{"name": "p", "type": "Point"}])], models=models)
    body = doc["paths"]["/take"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert body["properties"]["p"] == {"$ref": "#/components/schemas/Point"} and body["required"] == ["p"]
    assert "Point" in doc["components"]["schemas"]


def test_unknown_classes_are_still_flagged_and_unmodelled_documents_have_only_the_standard_schemas():
    doc, flagged = build_static_openapi([_fn("f", "DataFrame")])
    assert flagged == ["DataFrame"] and set(doc["components"]["schemas"]) == {"HTTPValidationError", "ValidationError"}  # only the standard error schemas, no domain models
    assert type_schema("Foo", None, {"Foo": {"kind": "pydantic", "fields": []}}, set()) == {"$ref": "#/components/schemas/Foo"}


def test_a_compile_writes_the_schemas_and_the_sdk_types_them(tmp_path):
    from backend.compiler import compile_notebook_to_api
    from backend.exporters.sdk_generator import generate_python_sdk

    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
                                         "source": SOURCE + "\ndef who() -> Person:\n    return Person(name='a', address=Address(city='c'))\n"}],
                              "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    (tmp_path / "pkg").mkdir()
    compile_notebook_to_api(str(nb), str(tmp_path / "pkg" / "app.py"))
    doc = json.loads((tmp_path / "pkg" / "openapi.json").read_text())
    assert "Person" in doc["components"]["schemas"]
    assert "x-unsupported-type" not in json.dumps(doc)
    out = tmp_path / "client.py"
    generate_python_sdk(str(tmp_path / "pkg" / "openapi.json"), str(out))
    sdk = out.read_text()
    compile(sdk, "sdk", "exec")
    assert "Person" in sdk
    assert "def who(self, payload: Optional[WhoRequest] = None)" in sdk  # nothing to send: no mandatory payload
