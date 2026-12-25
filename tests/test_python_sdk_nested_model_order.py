"""The generated Python SDK defines the TypedDict of a nested model before the model that names it, so importing the
client works and a call with nested models goes through it."""
import importlib.util
import json
import sys

import pytest

from backend.exporters.sdk_generator import generate_python_sdk
from tests.live_service import KEY, serving

NB = """
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel


class Leaf(BaseModel):
    v: int


class Branch(BaseModel):
    leaf: Leaf
    leaves: list[Leaf] = []


class Tree(BaseModel):
    branch: Branch
    by_name: dict[str, Leaf] = {}


@dataclass
class Forest:
    trees: list[Tree]
    total: Decimal


def grow(tree: Tree) -> Tree:
    return tree


def forest(trees: list[Tree]) -> Forest:
    return Forest(trees, Decimal("1.5"))
"""


@pytest.fixture(scope="module")
def sdk(tmp_path_factory):
    base = tmp_path_factory.mktemp("sdkorder")
    with serving(base, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served):
        target = base / "client.py"
        generate_python_sdk(str(base / "livesvc" / "openapi.json"), str(target))
        yield url, target


def _load(path):
    spec = importlib.util.spec_from_file_location("nested_order_client", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # a TypedDict naming a class defined further down raised NameError here
    return module


def test_every_class_is_defined_before_one_that_names_it(sdk):
    _, target = sdk
    text = target.read_text()
    for outer, inner in [("TreeType", "BranchType"), ("BranchType", "LeafType"), ("ForestResultType", "TreeOutputType")]:
        if f"class {outer}" in text and f"class {inner}" in text:
            assert text.index(f"class {inner}") < text.index(f"class {outer}"), (outer, inner)


def test_the_client_imports_and_calls_an_endpoint_with_nested_models(sdk):
    url, target = sdk
    module = _load(target)
    client = module.NotebookAPIClient(base_url=url, api_key=KEY)
    tree = {"branch": {"leaf": {"v": 1}, "leaves": [{"v": 2}]}, "by_name": {"a": {"v": 3}}}
    assert client.grow({"tree": tree})["result"]["branch"]["leaves"] == [{"v": 2}]
    assert json.loads(json.dumps(client.forest({"trees": [tree]})))["result"]["total"] in (1.5, "1.5")
