"""One local command that runs the gates CI's fast `invariants` job runs, in the same order, before a commit.

Usage: python scripts/preflight.py [--no-sbom] [--coverage-json coverage.json]

Gates (each is the exact command the workflow runs, so a green preflight means a green invariants job):
  lint       ruff check backend tests
  locks      python scripts/lock_requirements.py --check
  mypy       python scripts/check_mypy_baseline.py
  invariants pytest -q -m invariant -k "not pip_installs"      (INVARIANT_SELECTION: the marker, never a file list)
  sbom       python scripts/generate_platform_sbom.py ... to a temporary directory
  coverage   python scripts/check_coverage_floors.py <coverage.json>   (only when a coverage report is given)
It reads the repository and writes only to a temporary directory; it never edits a file, installs anything or
changes configuration. Exit status 0 only when every gate passed. It is not a substitute for the full suite."""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The one definition of "the invariant tests": CI's job and this script both select by marker.
INVARIANT_SELECTION = ["-m", "invariant", "-k", "not pip_installs"]


def gates(sbom_output: str, coverage_json: str | None = None, sbom: bool = True) -> list:
    py = sys.executable
    commands = [
        ("lint", [py, "-m", "ruff", "check", "backend", "tests"]),
        ("locks", [py, "scripts/lock_requirements.py", "--check"]),
        ("mypy", [py, "scripts/check_mypy_baseline.py"]),
        ("invariants", [py, "-m", "pytest", "-q", *INVARIANT_SELECTION]),
    ]
    if sbom:
        commands.append(("sbom", [py, "scripts/generate_platform_sbom.py", "--commit", _head(), "--output", sbom_output]))
    if coverage_json:
        commands.append(("coverage", [py, "scripts/check_coverage_floors.py", coverage_json]))
    return commands


def _head() -> str:
    done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else "0" * 40


def main(argv=None, run=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--no-sbom", action="store_true", help="skip generating the platform SBOM")
    parser.add_argument("--coverage-json", help="also check the per-file coverage floors of this `coverage json` report")
    args = parser.parse_args(argv)
    failed = []
    with tempfile.TemporaryDirectory() as scratch:
        for name, command in gates(str(Path(scratch) / "platform-sbom.cdx.json"), args.coverage_json, not args.no_sbom):
            print(f"== {name}: {' '.join(command[1:] if command[0] == sys.executable else command)}", flush=True)
            if run(command, cwd=ROOT).returncode != 0:
                failed.append(name)
                print(f"-- {name} FAILED", flush=True)
    print("preflight FAILED: " + ", ".join(failed) if failed else "preflight passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
