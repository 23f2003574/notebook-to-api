"""Refuse a release unless every checksummed artifact carries a valid build attestation for this commit and workflow.

Usage: python scripts/verify_attestations.py --repo owner/name --commit <40 hex> --dir dist [--workflow release.yml]

For every file listed in <dir>/SHA256SUMS this runs `gh attestation verify <file> --repo ... --signer-workflow ...
--source-digest <commit> --format json` and then checks the verified statement itself: its subject digest is the
SHA-256 of the file on disk, it was built from the same commit, and the signing workflow is this repository's release
workflow. A missing attestation, a different artifact, another commit or another workflow is a failure. Nothing is
published and nothing is created. Verification is done by the GitHub CLI against GitHub's attestation store."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

COMMIT = re.compile(r"^[0-9a-f]{40}$")


class AttestationError(Exception):
    pass


def read_sums(directory: Path) -> dict:
    sums = directory / "SHA256SUMS"
    if not sums.is_file():
        raise AttestationError("SHA256SUMS is missing, so there is nothing to attest")
    entries = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line.strip())
        if match:
            entries[match.group(2)] = match.group(1)
    if not entries:
        raise AttestationError("SHA256SUMS lists no files")
    return entries


def check_results(name: str, expected_sha256: str, commit: str, workflow: str, results) -> list:
    """Problems with the verification results `gh attestation verify --format json` printed for one file."""
    if not isinstance(results, list) or not results:
        return [f"{name}: no verified attestation"]
    problems = []
    for item in results:
        statement = ((item or {}).get("verificationResult") or {}).get("statement") or {}
        digests = {s.get("digest", {}).get("sha256") for s in statement.get("subject", [])}
        predicate = statement.get("predicate") or {}
        definition = predicate.get("buildDefinition") or {}
        commits = {d.get("digest", {}).get("gitCommit") for d in definition.get("resolvedDependencies", [])}
        workflow_path = ((definition.get("externalParameters") or {}).get("workflow") or {}).get("path", "")
        if expected_sha256 in digests and commit in commits and workflow_path.endswith(f".github/workflows/{workflow}"):
            return []
        if expected_sha256 not in digests:
            problems.append(f"{name}: the attestation is for a different artifact")
        elif commit not in commits:
            problems.append(f"{name}: the attestation is for another commit")
        else:
            problems.append(f"{name}: the attestation was not made by .github/workflows/{workflow}")
    return problems


def verify(directory: Path, repo: str, commit: str, workflow: str = "release.yml", run=subprocess.run) -> list:
    if not COMMIT.match(commit or ""):
        return [f"{commit!r} is not a full 40-character commit SHA"]
    problems = []
    for name, digest in sorted(read_sums(directory).items()):
        path = directory / name
        if not path.is_file():
            problems.append(f"{name}: listed in SHA256SUMS but missing")
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"{name}: does not match SHA256SUMS")
            continue
        done = run(["gh", "attestation", "verify", str(path), "--repo", repo,
                    "--signer-workflow", f"{repo}/.github/workflows/{workflow}", "--source-digest", commit,
                    "--format", "json"], capture_output=True, text=True)
        if done.returncode != 0:
            problems.append(f"{name}: gh attestation verify failed: {(done.stderr or '').strip()[-200:]}")
            continue
        try:
            results = json.loads(done.stdout or "[]")
        except ValueError:
            results = None
        problems += check_results(name, digest, commit, workflow, results)
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--dir", default="dist")
    parser.add_argument("--workflow", default="release.yml")
    args = parser.parse_args(argv)
    try:
        problems = verify(Path(args.dir), args.repo, args.commit, args.workflow)
    except (AttestationError, OSError) as exc:
        problems = [str(exc)]
    for problem in problems:
        print(f"attestation REFUSED: {problem}")
    if not problems:
        print(f"attestations verified for every artifact in {args.dir}/SHA256SUMS (commit {args.commit[:12]})")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
