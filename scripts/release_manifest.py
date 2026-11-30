"""Write SHA256SUMS and release-manifest.json for a tagged release, refusing anything inconsistent.

Usage: python scripts/release_manifest.py --tag v1.2.3 --commit <sha> --image-id sha256:<id> \\
           --image dist/image.tar --sbom dist/sbom.cdx.json --output-dir dist

Checks before anything is written: the tag is a plain vMAJOR.MINOR.PATCH version, the commit is a full SHA,
the image id is an immutable sha256 id (never a tag), every artifact exists and is not empty, and the SBOM
names the same commit and the same requirements.lock this checkout has. The manifest lists each artifact
with its SHA-256 and size, the digest-pinned base images, the source commit and the SBOM reference."""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAG = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")


class ReleaseError(ValueError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def sbom_identity(path: Path) -> dict:
    props = {p["name"]: p["value"] for p in json.loads(path.read_text()).get("metadata", {}).get("properties", [])}
    return {"commit": props.get("notebook-to-api:source-commit"), "lock_sha256": props.get("notebook-to-api:lock-sha256")}


def build_manifest(tag: str, commit: str, image_id: str, artifacts: dict, root: Path = ROOT) -> dict:
    """`artifacts` maps a role ("image", "sbom") to a file path. Raises ReleaseError on any inconsistency."""
    if not TAG.match(tag):
        raise ReleaseError(f"{tag!r} is not a release tag (expected vMAJOR.MINOR.PATCH)")
    if not COMMIT.match(commit):
        raise ReleaseError(f"{commit!r} is not a full 40-character commit SHA")
    if not IMAGE_ID.match(image_id):
        raise ReleaseError(f"{image_id!r} is not an immutable sha256 image id")
    files = {}
    for role in ("image", "sbom"):
        path = Path(artifacts.get(role, ""))
        if not path.is_file() or path.stat().st_size == 0:
            raise ReleaseError(f"the {role} artifact {str(path)!r} is missing or empty")
        files[role] = path
    if artifacts.get("provenance"):
        path = Path(artifacts["provenance"])
        if not path.is_file() or path.stat().st_size == 0:
            raise ReleaseError(f"the provenance artifact {str(path)!r} is missing or empty")
        files["provenance"] = path
    lock_sha256 = sha256_file(root / "requirements.lock")
    identity = sbom_identity(files["sbom"])
    if identity["commit"] != commit or identity["lock_sha256"] != lock_sha256:
        raise ReleaseError("the SBOM was not generated from this commit and requirements.lock")
    from backend.generator.dashboard_deployment import DEFAULT_NODE_IMAGE, DEFAULT_PYTHON_IMAGE

    return {
        "tag": tag, "source_commit": commit, "lock_sha256": lock_sha256,
        "image_id": image_id, "base_images": [DEFAULT_NODE_IMAGE, DEFAULT_PYTHON_IMAGE],
        "sbom": files["sbom"].name,
        "artifacts": [{"name": p.name, "role": role, "sha256": sha256_file(p), "bytes": p.stat().st_size}
                      for role, p in sorted(files.items())],
    }


def write_outputs(manifest: dict, output_dir: Path) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    sums = output_dir / "SHA256SUMS"
    sums.write_text("".join(f"{a['sha256']}  {a['name']}\n" for a in manifest["artifacts"]), encoding="utf-8")
    path = output_dir / "release-manifest.json"
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return [sums, path]


def main(argv=None) -> int:
    sys.path.insert(0, str(ROOT))
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in ("tag", "commit", "image-id", "image", "sbom", "output-dir"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--provenance", help="the build provenance file to list and checksum as well")
    args = parser.parse_args(argv)
    try:
        manifest = build_manifest(args.tag, args.commit, args.image_id,
                                  {"image": args.image, "sbom": args.sbom, "provenance": args.provenance})
    except ReleaseError as exc:
        print(f"release refused: {exc}")
        return 1
    for path in write_outputs(manifest, Path(args.output_dir)):
        print("wrote", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
