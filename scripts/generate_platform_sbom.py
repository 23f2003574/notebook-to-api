"""Write the CycloneDX SBOM of the platform's own runtime dependencies from requirements.lock.

Usage: python scripts/generate_platform_sbom.py [--commit SHA] [--output FILE]

The commit defaults to $GITHUB_SHA, then `git rev-parse HEAD`. The document is validated before it is written
and checked against the lock (same packages, versions and hashes); the output is deterministic for a given
lock and commit."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.generator.sbom_generator import build_platform_sbom, parse_locked_requirements, validate_sbom  # noqa: E402


def verify(document: dict, lock_text: str) -> None:
    locked = {(n, v): h for n, v, h in parse_locked_requirements(lock_text)}
    listed = {(c["name"], c["version"]): sorted(x["content"] for x in c["hashes"]) for c in document["components"]}
    if listed != locked:
        raise SystemExit("the SBOM does not match the lock: " + ", ".join(sorted(map(str, set(listed) ^ set(locked)))[:5]))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--commit")
    parser.add_argument("--output", default="platform-sbom.cdx.json")
    args = parser.parse_args(argv)
    commit = args.commit or os.environ.get("GITHUB_SHA") or subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    lock_text = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    document = build_platform_sbom(lock_text, commit)
    validate_sbom(document)
    verify(document, lock_text)
    Path(args.output).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {args.output}: {len(document['components'])} components from requirements.lock at {commit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
