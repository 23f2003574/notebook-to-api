import ast
import json

from backend.exporters import sdk_generator as sg
from backend.exporters.async_python_sdk import to_async_source

NAMES = ["日本", "中国", "café", "naïve_模型", "Ünïcode", "class", "x²", "9号", "a-b"]


def _openapi(tmp_path, names):
    paths = {f"/{n}": {"post": {"x": 1, "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}}}} for n in names}
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps({"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": paths}))
    return str(path)


def test_unicode_names_survive_in_method_names():
    assert sg._method_name_from_path("/日本") == "日本"
    assert sg._method_name_from_path("/café") == "café"
    assert sg._method_name_from_path("/naïve-模型") == "naïve_模型"
    assert sg._method_name_from_path("/class") == "class_"  # keyword handling unchanged
    assert sg._method_name_from_path("/9号") == "_9号"
    assert sg._method_name_from_path("/x²") == "x2"  # NFKC, as Python itself normalises identifiers
    assert sg._method_name_from_path("/list-items") == "list_items"  # ASCII behaviour unchanged


def test_collisions_are_deterministic_and_keep_the_mapping():
    paths = {"/日本": {"post": {"x": 1}}, "/日_本": {"post": {"x": 1}}, "/日-本": {"post": {"x": 1}}}
    first = sg._build_method_names(paths, frozenset())
    assert first == sg._build_method_names(paths, frozenset())
    assert sorted(first.values()) == ["日_本", "日_本_2", "日本"]
    assert len(set(first.values())) == 3


def test_python_sync_and_async_clients_are_valid_and_document_the_mapping(tmp_path):
    spec = _openapi(tmp_path, NAMES)
    out = tmp_path / "client.py"
    sg.generate_python_sdk(spec, str(out))
    tree = ast.parse(out.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NotebookAPIClient")
    methods = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)}
    mapping = ast.literal_eval(next(n.value for n in cls.body if isinstance(n, ast.Assign) and n.targets[0].id == "ENDPOINT_METHODS"))
    assert mapping["/日本"] == "日本" and mapping["/café"] == "café" and mapping["/class"] == "class_"
    assert set(mapping.values()) <= methods
    async_tree = ast.parse(to_async_source(out.read_text(encoding="utf-8")))
    acls = next(n for n in async_tree.body if isinstance(n, ast.ClassDef) and n.name == "AsyncNotebookAPIClient")
    assert {n.name for n in acls.body if isinstance(n, ast.AsyncFunctionDef)} >= set(mapping.values())


def test_typescript_client_has_unicode_methods_and_mapping(tmp_path):
    out = tmp_path / "client.ts"
    sg.generate_typescript_sdk(_openapi(tmp_path, NAMES), str(out))
    text = out.read_text(encoding="utf-8")
    assert 'static readonly ENDPOINT_METHODS' in text and '"/日本": "日本"' in text
    assert "async 日本(" in text and "async café(" in text
