"""Every backend module is reachable from an entry point: the unwired baseline is empty and stays empty."""
from pathlib import Path

import pytest

from tests.test_no_new_unwired_modules import unwired_modules
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tests" / "unwired_modules_baseline.txt"


def test_the_baseline_lists_no_module():
    listed = [line for line in BASELINE.read_text().splitlines() if line.strip() and not line.startswith("#")]
    assert listed == []


def test_no_backend_module_is_unreachable_under_the_strict_definition():
    assert unwired_modules() == []


@pytest.mark.parametrize("package", ["governance", "storage", "scheduling"])
def test_the_packages_that_only_held_unreachable_modules_are_gone(package):
    assert not (ROOT / "backend" / package).exists()


@pytest.mark.parametrize("path", ["generator/sdk_generator.py", "analyzer/dependency_graph.py"])
def test_the_duplicate_unreachable_generators_are_gone_while_the_wired_sdk_export_remains(path):
    assert not (ROOT / "backend" / path).exists()
    assert (ROOT / "backend" / "exporters" / "sdk_generator.py").is_file()
    import backend.exporters.sdk_generator as exporter

    assert hasattr(exporter, "generate_python_sdk") and hasattr(exporter, "generate_typescript_sdk")
