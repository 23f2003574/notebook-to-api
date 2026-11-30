"""Refuse a release unless CI passed for the exact commit being released.

Usage: python scripts/require_green_ci.py --repo owner/name --sha <40 hex> [--report-only] [--runs-file runs.json]

Asks GitHub for the runs of the test workflow whose head commit is --sha (needs `actions: read`) and passes only
when the most recent completed run of that commit succeeded. A green run of another commit or branch tip never
counts; neither does a run that is still going, a cancelled one or no run at all. --report-only prints the verdict
but exits 0 (used by the rehearsal, which may run on a commit that has no CI yet). --runs-file reads the API's
JSON from disk instead of the network (tests)."""
import argparse
import json
import os
import re
import sys
import urllib.request

WORKFLOW_FILE = "tests.yml"
COMMIT = re.compile(r"^[0-9a-f]{40}$")


def evaluate(runs: list, sha: str) -> tuple[bool, str]:
    """(passed, why) for the workflow runs the API returned."""
    if not COMMIT.match(sha or ""):
        return False, f"{sha!r} is not a full 40-character commit SHA"
    own = [r for r in runs if r.get("head_sha") == sha]
    if not own:
        return False, f"no CI run exists for commit {sha[:12]}"
    finished = [r for r in own if r.get("status") == "completed"]
    if not finished:
        return False, f"CI for commit {sha[:12]} has not finished ({own[0].get('status')})"
    latest = max(finished, key=lambda r: (r.get("updated_at") or "", r.get("run_attempt") or 0))
    if latest.get("conclusion") != "success":
        return False, f"the latest CI run of commit {sha[:12]} concluded {latest.get('conclusion')!r} (run {latest.get('id')})"
    return True, f"CI run {latest.get('id')} passed for commit {sha[:12]}"


def fetch_runs(repo: str, sha: str, token: str) -> list:
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?head_sha={sha}&per_page=100"
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https host
        return json.load(response).get("workflow_runs", [])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--runs-file")
    args = parser.parse_args(argv)
    try:
        if args.runs_file:
            with open(args.runs_file, encoding="utf-8") as handle:
                runs = json.load(handle).get("workflow_runs", [])
        else:
            runs = fetch_runs(args.repo, args.sha, os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", ""))
        passed, why = evaluate(runs, args.sha)
    except Exception as exc:  # noqa: BLE001 - an unanswered question is a refusal, never a pass
        passed, why = False, f"could not determine the CI result: {type(exc).__name__}: {exc}"
    print(("CI gate passed: " if passed else "CI gate REFUSED: ") + why)
    return 0 if passed or args.report_only else 1


if __name__ == "__main__":
    sys.exit(main())
