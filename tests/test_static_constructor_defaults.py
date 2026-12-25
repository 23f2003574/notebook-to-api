"""Field and parameter defaults written as standard-library constructor calls (date, datetime, Decimal, empty
sets, tuples, lists and dicts) are published by the compile-time contract exactly as the running app serves them,
so release acceptance passes on such notebooks. Nothing is evaluated: a call of the notebook's own stays out."""
import json

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from backend.exporters.static_openapi import _constructor_default
from backend.release_check import release_check
from tests.live_service import serving, write_notebook

CELLS = (
    "import datetime\nfrom dataclasses import dataclass, field\nfrom decimal import Decimal\nfrom pydantic import BaseModel, Field\n",
    "@dataclass\nclass Opts:\n    tags: frozenset = frozenset()\n    s: set = field(default_factory=set)\n    t: tuple = ()\n"
    "    pair: tuple = tuple([1, 2])\n    when: datetime.date = datetime.date(2024, 1, 2)\n    rate: Decimal = Decimal('1.5')\n",
    "class M(BaseModel):\n    xs: list[int] = Field(default_factory=list)\n    when: datetime.datetime = datetime.datetime(2024, 1, 2, 3, 4)\n"
    "    rate: Decimal = Decimal('2.5')\n    frozen: frozenset[int] = frozenset()\n    names: list[str] = list(['a', 'b'])\n"
    "    extra: dict = dict()\n",
    "def o(x: Opts) -> Opts:\n    return x\n",
    "def m(x: M) -> M:\n    return x\n",
    "def p(when: datetime.date = datetime.date(2024, 1, 2), rate: Decimal = Decimal('1.5'), tags: frozenset = frozenset(),\n"
    "      at: datetime.datetime = datetime.datetime(2024, 5, 6, 7, 8, 9)) -> int:\n    return 1\n",
)


def test_constructor_defaults_match_the_served_contract(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served_path):
        served = json.loads(open(served_path).read())
    static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
    assert not compare_contracts(static, served)
    opts = static["components"]["schemas"]["Opts"]["properties"]
    assert (opts["tags"]["default"], opts["t"]["default"], opts["pair"]["default"]) == ([], [], [1, 2])
    assert (opts["when"]["default"], opts["rate"]["default"]) == ("2024-01-02", "1.5") and "default" not in opts["s"]
    model = static["components"]["schemas"]["M"]["properties"]
    assert model["when"]["default"] == "2024-01-02T03:04:00" and model["names"]["default"] == ["a", "b"]
    assert model["extra"]["default"] == {} and model["frozen"]["default"] == []
    body = normalize_schema(static, static["paths"]["/p"]["post"]["requestBody"]["content"]["application/json"]["schema"])
    assert body["properties"]["tags"]["default"] == [] and body["properties"]["at"]["default"] == "2024-05-06T07:08:09"


def test_release_acceptance_passes_with_constructor_defaults(tmp_path):
    notebook = write_notebook(tmp_path / "defaults.ipynb", *CELLS)
    result = release_check(str(notebook), str(tmp_path / "app"), live=False)
    stages = {s["stage"]: s for s in result["stages"]}
    assert stages["validate_project"]["status"] == "passed", stages["validate_project"]


def test_only_literal_standard_constructors_are_resolved():
    assert _constructor_default("datetime.date(2024, 1, 2)") == (True, "2024-01-02")
    assert _constructor_default("Decimal(3)") == (True, "3")
    for unsafe in ("make_default()", "date(YEAR, 1, 2)", "Decimal('NaN')", "set([1, 2])", "os.system('x')",
                   "datetime.datetime(2024, 1, 2, tzinfo=None)", "dict(**opts)", "date(2024, 13, 1)", "frozenset"):
        assert _constructor_default(unsafe) == (False, None), unsafe


def test_an_unresolvable_default_is_left_out_not_guessed(tmp_path):
    with serving(tmp_path, "from dataclasses import dataclass\n", "def make():\n    return 7\n",
                 "@dataclass\nclass C:\n    n: int = make()\n", "def c(x: C) -> int:\n    return x.n\n",
                 NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0"):
        pass
    static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
    assert "default" not in static["components"]["schemas"]["C"]["properties"]["n"]
