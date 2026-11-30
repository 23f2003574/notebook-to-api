"""Write the build provenance of a release: an in-toto statement naming what was built, from what, and by which run.

Usage: python scripts/build_provenance.py --tag v1.2.3 --commit <sha> --image-id sha256:<id> \
           --image dist/image.tar --sbom dist/sbom.cdx.json --output dist/provenance.intoto.json

The subjects are the image archive and the SBOM with their SHA-256. The predicate (SLSA provenance v1 shape) records
the source commit, the digest-pinned base images, the hash of requirements.lock, the immutable image id and the
workflow run (GITHUB_WORKFLOW_REF, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT). It is not signed: it states what the
workflow claims, next to checksums that let anyone verify the files. Refuses a commit, image id or SBOM that does
not match, exactly as release_manifest.py does."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_manifest as rm  # noqa: E402

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://slsa.dev/provenance/v1"
BUILD_TYPE = "https://github.com/23f2003574/notebook-to-api/release@v1"


def build_statement(tag: str, commit: str, image_id: str, artifacts: dict, environ=None, root: Path = rm.ROOT) -> dict:
    env = os.environ if environ is None else environ
    # Reuses the manifest's checks: tag, commit, image id, artifacts present, SBOM from this commit and lock.
    manifest = rm.build_manifest(tag, commit, image_id, artifacts, root)
    missing = [n for n in ("GITHUB_WORKFLOW_REF", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT") if not env.get(n)]
    if missing:
        raise rm.ReleaseError(f"the workflow identity is unknown (missing {', '.join(missing)})")
    repo = env.get("GITHUB_REPOSITORY", "")
    return {
        "_type": STATEMENT_TYPE,
        "subject": [{"name": a["name"], "digest": {"sha256": a["sha256"]}} for a in manifest["artifacts"]],
        "predicateType": PREDICATE_TYPE,
        "predicate": {
            "buildDefinition": {
                "buildType": BUILD_TYPE,
                "externalParameters": {"tag": tag, "workflow": env["GITHUB_WORKFLOW_REF"]},
                "resolvedDependencies": [
                    {"uri": f"git+https://github.com/{repo}", "digest": {"gitCommit": commit}},
                    {"uri": "requirements.lock", "digest": {"sha256": manifest["lock_sha256"]}},
                    *({"uri": image.split("@")[0], "digest": {"sha256": image.split("@sha256:")[1]}}
                      for image in manifest["base_images"]),
                ],
            },
            "runDetails": {
                "builder": {"id": env["GITHUB_WORKFLOW_REF"]},
                "metadata": {"invocationId": f"https://github.com/{repo}/actions/runs/{env['GITHUB_RUN_ID']}/attempts/{env['GITHUB_RUN_ATTEMPT']}"},
                "byproducts": [{"name": "image-id", "digest": {"sha256": image_id.removeprefix("sha256:")}}],
            },
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in ("tag", "commit", "image-id", "image", "sbom", "output"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    try:
        statement = build_statement(args.tag, args.commit, args.image_id, {"image": args.image, "sbom": args.sbom})
    except rm.ReleaseError as exc:
        print(f"provenance refused: {exc}")
        return 1
    Path(args.output).write_text(json.dumps(statement, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("wrote", args.output)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(rm.ROOT))
    sys.exit(main())
