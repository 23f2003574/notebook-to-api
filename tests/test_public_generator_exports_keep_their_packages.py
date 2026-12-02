"""The cloud, marketplace, platform, project and workflow packages are live: a public export uses them."""
import importlib
from pathlib import Path

import pytest

from tests.test_no_new_unwired_modules import BASELINE, unwired_modules
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("cloud", "marketplace", "platform", "project", "workflow")
MODULES = sorted(
    ".".join(path.relative_to(ROOT).with_suffix("").parts)
    for package in PACKAGES for path in (ROOT / "backend" / package).glob("*.py") if path.name != "__init__.py"
)


def test_the_guard_follows_the_imports_of_public_generator_exports():
    unwired = set(unwired_modules())
    assert not [m for m in MODULES if m in unwired]
    assert not [m for m in BASELINE.read_text().split() if m.split(".")[1:2] and m.split(".")[1] in PACKAGES]


def test_the_exporting_generator_really_uses_them():
    source = (ROOT / "backend/generator/pipeline_schema_generator.py").read_text()
    for package in PACKAGES:
        assert f"from backend.{package} import" in source, package


@pytest.mark.parametrize("module", MODULES)
def test_every_module_still_imports(module):
    importlib.import_module(module)


def test_the_public_export_still_resolves():
    from backend.generator import PipelineSchemaGenerator
    assert PipelineSchemaGenerator.__module__ == "backend.generator.pipeline_schema_generator"


def test_the_remaining_baseline_is_the_set_that_nothing_reaches():
    assert set(BASELINE.read_text().split("\n")) - {"", *[l for l in BASELINE.read_text().split("\n") if l.startswith("#")]} == set(unwired_modules())
