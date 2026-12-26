"""A parameter nobody annotated that the function uses like a DataFrame takes records and is handed a frame."""
import json

from backend.compiler import compile_notebook
from backend.parser.ast_parser import extract_functions_from_code
from tests.live_service import write_notebook

CODE = '''
def engineer(df):
    df = df.copy()
    return df.groupby("a").size()


def plain(items, n):
    return items[:n]


def with_default(df=None):
    return df.fillna(0)
'''


def _types(code):
    return {f["name"]: {a["name"]: a["type"] for a in f["args"]} for f in extract_functions_from_code(code)}


def test_only_a_required_parameter_used_through_dataframe_members_is_a_frame():
    types = _types(CODE)
    assert types["engineer"] == {"df": "pd.DataFrame"}
    assert types["plain"] == {"items": None, "n": None}  # slicing and indexing are not DataFrame-only
    assert types["with_default"] == {"df": None}  # optional: callers may rely on the default


def test_the_published_contract_takes_records(tmp_path):
    out = tmp_path / "app"
    compile_notebook(str(write_notebook(tmp_path / "nb.ipynb", CODE)), str(out))
    doc = json.loads((out / "openapi.json").read_text())
    schema = doc["paths"]["/engineer"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["df"]
    assert schema["properties"]["df"] == {"x-unsupported-type": "pd.DataFrame"}  # the same as a parameter annotated pd.DataFrame
