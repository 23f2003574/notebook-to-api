"""Fail when a security-critical module's coverage floor is lowered, or a module leaves the gate, without a recorded reason.

    python scripts/check_coverage_ratchet.py --base-ref origin/main

scripts/check_coverage_floors.py holds the measured coverage to the floors in coverage_floors.json; this holds the floors
themselves. A floor may rise freely. Lowering one, or dropping a module, needs a waiver in coverage_floor_waivers.json:

    {"waivers": [{"module": "backend/x.py", "from": 85, "to": 77, "reason": "why, in at least 20 characters",
                  "reference": "#123 or an https:// link to the tracking issue", "expires": "2027-01-15"}]}

A waiver names one module and one reduction (`from` is the base floor, the new floor may not be below `to`), carries a
reason and a tracking reference, and expires within 90 days, so a reduction is a loan, not a decision nobody revisits.
Waivers that are malformed, expired or unused fail the check; there is no blanket waiver. A module added to the gate
starts at MIN_NEW_FLOOR or above. The module list must also match [tool.coverage.report] include in pyproject.toml."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIN_NEW_FLOOR = 80
MAX_WAIVER_DAYS = 90
WAIVER_KEYS = {"module", "from", "to", "reason", "reference", "expires"}
REFERENCE = re.compile(r"^(#\d+|https://\S+)$")


def _waiver_problems(waivers: object, base: dict, today: date) -> tuple[list[str], dict]:
    """The problems with the waiver file's contents, and the valid waivers by module."""
    if not isinstance(waivers, dict) or set(waivers) != {"waivers"} or not isinstance(waivers["waivers"], list):
        return ['coverage_floor_waivers.json must be {"waivers": [...]}'], {}
    problems, valid = [], {}
    for index, waiver in enumerate(waivers["waivers"]):
        name = f"waiver #{index + 1}"
        if not isinstance(waiver, dict) or set(waiver) != WAIVER_KEYS:
            problems.append(f"{name}: must have exactly the keys {sorted(WAIVER_KEYS)}")
            continue
        name = f"waiver for {waiver['module']}"
        if waiver["module"] not in base:
            problems.append(f"{name}: not a module of the base floors (waivers are per module, never blanket)")
        elif waiver["module"] in valid:
            problems.append(f"{name}: listed twice")
        if not (isinstance(waiver["from"], int) and isinstance(waiver["to"], int) and 0 <= waiver["to"] < waiver["from"] <= 100):
            problems.append(f"{name}: `from` and `to` must be integers with 0 <= to < from <= 100")
        elif waiver["module"] in base and base[waiver["module"]] != waiver["from"]:
            problems.append(f"{name}: `from` is {waiver['from']} but the base floor is {base[waiver['module']]}")
        if not isinstance(waiver["reason"], str) or len(waiver["reason"].strip()) < 20:
            problems.append(f"{name}: `reason` must say why, in at least 20 characters")
        if not isinstance(waiver["reference"], str) or not REFERENCE.match(waiver["reference"]):
            problems.append(f"{name}: `reference` must be an issue number such as #123 or an https:// link")
        try:
            expires = date.fromisoformat(waiver["expires"])
        except (TypeError, ValueError):
            problems.append(f"{name}: `expires` must be an ISO date (YYYY-MM-DD)")
        else:
            if expires < today:
                problems.append(f"{name}: expired on {expires}; restore the floor or renew it with a new reason")
            elif expires > today + timedelta(days=MAX_WAIVER_DAYS):
                problems.append(f"{name}: expires {expires}, more than {MAX_WAIVER_DAYS} days away")
        valid.setdefault(waiver["module"], waiver)
    return problems, valid


def check(base: dict, current: dict, waivers: object, today: date, measured: list[str] | None = None) -> list[str]:
    """Every way `current` lowers or loosens `base` without a valid waiver, plus every problem with the waivers."""
    problems, valid = _waiver_problems(waivers, base, today)
    used = set()
    for module, floor in sorted(base.items()):
        new = current.get(module)
        if new is not None and new >= floor:
            continue
        waiver = valid.get(module)
        if waiver is None:
            problems.append(f"{module}: floor {'removed' if new is None else f'lowered from {floor} to {new}'} with no waiver "
                            "in coverage_floor_waivers.json")
        elif (new or 0) < waiver["to"]:
            problems.append(f"{module}: floor is {new}, below the {waiver['to']} its waiver allows")
        else:
            used.add(module)
    for module in sorted(set(valid) - used):
        problems.append(f"waiver for {module}: unused (its floor was not lowered); remove it")
    for module, floor in sorted(current.items()):
        if module not in base and floor < MIN_NEW_FLOOR:
            problems.append(f"{module}: a new module must start at a floor of at least {MIN_NEW_FLOOR}, not {floor}")
    if measured is not None and set(measured) != set(current):
        problems.append("coverage_floors.json and [tool.coverage.report] include differ: "
                        + ", ".join(sorted(set(measured) ^ set(current))))
    return problems


def _base_floors(ref: str, root: Path) -> dict | None:
    shown = subprocess.run(["git", "show", f"{ref}:coverage_floors.json"], cwd=root, capture_output=True, text=True)
    if shown.returncode != 0:
        return None
    return json.loads(shown.stdout)


def main(argv: list[str] | None = None, root: Path = ROOT, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-ref", required=True, help="git ref holding the floors to compare with (the PR's base)")
    args = parser.parse_args(argv)
    if re.fullmatch(r"0+", args.base_ref):
        print("coverage ratchet: no base commit (a new branch); nothing to compare")
        return 0
    base = _base_floors(args.base_ref, root)
    if base is None:
        print(f"coverage ratchet: {args.base_ref} has no coverage_floors.json; every floor is new")
        base = {}
    current = json.loads((root / "coverage_floors.json").read_text())
    waivers = json.loads((root / "coverage_floor_waivers.json").read_text())
    measured = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["coverage"]["report"]["include"]
    problems = check(base, current, waivers, today or date.today(), measured)
    for problem in problems:
        print("coverage ratchet:", problem)
    if not problems:
        print(f"coverage ratchet: no floor lowered against {args.base_ref} ({len(current)} modules)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
