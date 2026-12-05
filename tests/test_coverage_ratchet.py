"""scripts/check_coverage_ratchet.py: a coverage floor may rise, but not fall (or leave the gate) without a scoped waiver."""
import importlib.util
import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_coverage_ratchet", ROOT / "scripts" / "check_coverage_ratchet.py")
ratchet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ratchet)

TODAY = date(2026, 12, 5)
BASE = {"backend/a.py": 85, "backend/b.py": 90}


def waiver(**changes):
    entry = {"module": "backend/a.py", "from": 85, "to": 80, "reason": "a refactor moves code out of the gate",
             "reference": "#42", "expires": "2027-01-15"}
    entry.update(changes)
    return {"waivers": [entry]}


def run(current, waivers=None, measured=None):
    return ratchet.check(BASE, current, waivers or {"waivers": []}, TODAY, measured)


def test_unchanged_and_raised_floors_pass():
    assert run(dict(BASE)) == []
    assert run({"backend/a.py": 90, "backend/b.py": 90}) == []


def test_lowering_without_a_waiver_fails():
    assert "lowered from 85 to 80" in run({"backend/a.py": 80, "backend/b.py": 90})[0]


def test_removing_a_module_without_a_waiver_fails():
    assert "removed" in run({"backend/a.py": 85})[0]


def test_a_scoped_waiver_allows_the_reduction_but_no_further():
    assert run({"backend/a.py": 80, "backend/b.py": 90}, waiver()) == []
    assert "below the 80" in run({"backend/a.py": 79, "backend/b.py": 90}, waiver())[0]


def test_a_waiver_does_not_cover_another_module():
    problems = run({"backend/a.py": 85, "backend/b.py": 80}, waiver())
    assert any("backend/b.py" in p and "no waiver" in p for p in problems)
    assert any("unused" in p for p in problems)


@pytest.mark.parametrize("changes, text", [
    ({"reason": "too short"}, "reason"),
    ({"reference": "see chat"}, "reference"),
    ({"expires": "2026-12-01"}, "expired"),
    ({"expires": "2027-06-01"}, "more than 90 days"),
    ({"expires": "soon"}, "ISO date"),
    ({"from": 88}, "base floor is 85"),
    ({"module": "*"}, "never blanket"),
    ({"to": 85}, "to < from"),
])
def test_invalid_waivers_fail(changes, text):
    problems = run({"backend/a.py": 80, "backend/b.py": 90}, waiver(**changes))
    assert any(text in p for p in problems), problems


def test_a_malformed_waiver_file_fails():
    assert run(dict(BASE), {"entries": []})
    assert run(dict(BASE), {"waivers": [{"module": "backend/a.py"}]})


def test_unused_waiver_fails():
    assert any("unused" in p for p in run(dict(BASE), waiver()))


def test_new_modules_start_high_and_the_include_list_must_match():
    assert any("at least 80" in p for p in run({**BASE, "backend/c.py": 50}))
    assert run({**BASE, "backend/c.py": 80}, measured=[*BASE, "backend/c.py"]) == []
    assert any("differ" in p for p in run(dict(BASE), measured=["backend/a.py"]))


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                   cwd=root, check=True, capture_output=True)


def test_main_compares_with_the_base_ref(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text('[tool.coverage.report]\ninclude = ["backend/a.py"]\n')
    (tmp_path / "coverage_floor_waivers.json").write_text('{"waivers": []}')
    (tmp_path / "coverage_floors.json").write_text(json.dumps({"backend/a.py": 85}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    assert ratchet.main(["--base-ref", "HEAD"], tmp_path, TODAY) == 0
    (tmp_path / "coverage_floors.json").write_text(json.dumps({"backend/a.py": 70}))
    assert ratchet.main(["--base-ref", "HEAD"], tmp_path, TODAY) == 1
    assert "lowered from 85 to 70" in capsys.readouterr().out
    assert ratchet.main(["--base-ref", "0" * 40], tmp_path, TODAY) == 0


def test_the_repository_floors_pass_against_themselves():
    assert ratchet.main(["--base-ref", "HEAD"]) == 0


def test_workflow_runs_the_ratchet_with_read_only_pinned_actions():
    text = (ROOT / ".github" / "workflows" / "tests.yml").read_text()
    job = text.split("  coverage-ratchet:")[1].split("\n  test:")[0]
    assert "check_coverage_ratchet.py --base-ref" in job and "fetch-depth: 0" in job
    assert all("@" in line and len(line.split("@")[1].split()[0]) == 40
               for line in job.splitlines() if "uses:" in line)
    assert "write" not in job
