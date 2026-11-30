"""Type-check the security-critical modules and fail on any error that is not in mypy_baseline.json.

Usage: python scripts/check_mypy_baseline.py            check against the baseline
       python scripts/check_mypy_baseline.py --update   rewrite the baseline from the current errors

The modules and flags are in [tool.mypy] in pyproject.toml. Errors are matched by (file, code, message), not
by line number, so editing a file does not churn the baseline. A new error fails the check; so does a
baseline entry that no longer occurs, which forces the baseline to shrink as errors are fixed. Never add an
entry to make a build pass: fix the type, or say in review why it cannot be fixed."""
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "mypy_baseline.json"
ERROR = re.compile(r"^(?P<file>[^:]+):\d+: error: (?P<message>.*?)(?:  \[(?P<code>[a-z0-9-]+)\])?$")


def parse(output: str) -> Counter:
    found: Counter = Counter()
    for line in output.splitlines():
        match = ERROR.match(line.strip())
        if match:
            found[(match["file"], match["code"] or "", match["message"])] += 1
    return found


def load_baseline(path: Path = BASELINE) -> Counter:
    return Counter({(e["file"], e["code"], e["message"]): e["count"] for e in json.loads(path.read_text())})


def compare(found: Counter, baseline: Counter) -> tuple[list[str], list[str]]:
    """(new errors, baseline entries that no longer occur)."""
    new = [f"{f}: {m} [{c}] x{n - baseline[(f, c, m)]}" for (f, c, m), n in sorted(found.items()) if n > baseline[(f, c, m)]]
    gone = [f"{f}: {m} [{c}]" for (f, c, m), n in sorted(baseline.items()) if found[(f, c, m)] < n]
    return new, gone


def run_mypy() -> str:
    # A private cache directory: several runs at once (parallel test workers) must not share one cache,
    # which mypy can crash on when two processes write it together.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="mypy-cache-") as cache:
        done = subprocess.run([sys.executable, "-m", "mypy", "--no-error-summary", "--no-pretty", "--cache-dir", cache],
                              cwd=ROOT, capture_output=True, text=True)
    if done.returncode not in (0, 1):
        raise SystemExit(f"mypy failed to run:\n{done.stdout}{done.stderr}")
    return done.stdout


def main(argv: list[str]) -> int:
    found = parse(run_mypy())
    if "--update" in argv:
        BASELINE.write_text(json.dumps(
            [{"file": f, "code": c, "message": m, "count": n} for (f, c, m), n in sorted(found.items())], indent=2) + "\n")
        print(f"mypy baseline: wrote {sum(found.values())} errors")
        return 0
    new, gone = compare(found, load_baseline())
    for item in new:
        print("mypy: new error:", item)
    for item in gone:
        print("mypy: fixed, remove from mypy_baseline.json (run with --update):", item)
    if not new and not gone:
        print(f"mypy: no new errors ({sum(found.values())} recorded in the baseline)")
    return 1 if new or gone else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
