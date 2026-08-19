"""Build commit-bound Python and Docker artifacts for a tagged release."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ReleaseIdentity:
    """Immutable version, commit, and tag coordinates for one release."""

    version: str
    commit: str
    tag: str


def project_version(root: Path) -> str:
    """Read and cross-check the package version from both source surfaces."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(project["project"]["version"])
    package = (root / "src/__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"$', package, re.MULTILINE)
    if match is None or match.group(1) != version:
        raise RuntimeError("pyproject.toml and src.__version__ do not agree")
    return version


def artifact_record(path: Path) -> dict[str, int | str]:
    """Return the byte size and SHA-256 digest of one release artifact."""
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        for block in iter(lambda: artifact.read(1024 * 1024), b""):
            digest.update(block)
    return {"sha256": digest.hexdigest(), "size": path.stat().st_size}


def assert_release_tag(identity: ReleaseIdentity, tags_at_head: set[str]) -> None:
    """Fail unless the expected version tag points at the release commit."""
    if identity.tag not in tags_at_head:
        raise RuntimeError(
            f"Expected {identity.tag} to point at release commit {identity.commit}; "
            f"found {sorted(tags_at_head)}"
        )


def write_manifest(
    output_dir: Path,
    *,
    identity: ReleaseIdentity,
    artifacts: Sequence[Path],
    image_ids: dict[str, str],
) -> None:
    """Write deterministic JSON identity metadata and payload checksums."""
    artifact_records = {artifact.name: artifact_record(artifact) for artifact in sorted(artifacts)}
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "version": identity.version,
        "tag": identity.tag,
        "commit": identity.commit,
        "artifacts": artifact_records,
        "images": {tag: {"image_id": image_id} for tag, image_id in sorted(image_ids.items())},
    }
    (output_dir / "release-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    checksums = [f"{record['sha256']}  {name}" for name, record in sorted(artifact_records.items())]
    (output_dir / "SHA256SUMS").write_text("\n".join(checksums) + "\n", encoding="utf-8")


def _capture(root: Path, *command: str) -> str:
    result = subprocess.run(
        command,
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _run(root: Path, *command: str) -> None:
    subprocess.run(command, cwd=root, check=True)


def _identity(root: Path) -> ReleaseIdentity:
    status = _capture(root, "git", "status", "--porcelain", "--untracked-files=no")
    if status:
        raise RuntimeError("Tracked worktree changes exist; commit them before building a release")
    version = project_version(root)
    commit = _capture(root, "git", "rev-parse", "HEAD")
    identity = ReleaseIdentity(version=version, commit=commit, tag=f"v{version}")
    tags = set(_capture(root, "git", "tag", "--points-at", "HEAD").splitlines())
    assert_release_tag(identity, tags)
    return identity


def build_release(root: Path, output_dir: Path) -> ReleaseIdentity:
    """Build package/source payloads and tagged Docker images, then record identity."""
    identity = _identity(root)
    output_dir.mkdir(parents=True, exist_ok=True)
    if any(output_dir.iterdir()):
        raise RuntimeError(f"Release output directory is not empty: {output_dir}")

    _run(root, "uv", "build", "--out-dir", str(output_dir))
    source_archive = output_dir / f"scrapper-{identity.version}-source.tar.gz"
    _run(
        root,
        "git",
        "archive",
        "--format=tar.gz",
        f"--prefix=scrapper-{identity.version}/",
        f"--output={source_archive}",
        "HEAD",
    )

    targets = {
        f"scrapper:{identity.version}": "final",
        f"scrapper-capture:{identity.version}": "capture",
        f"scrapper-interaction:{identity.version}": "interaction",
    }
    image_ids: dict[str, str] = {}
    for tag, target in targets.items():
        _run(root, "docker", "build", "--target", target, "--tag", tag, ".")
        image_ids[tag] = _capture(root, "docker", "image", "inspect", "--format", "{{.Id}}", tag)

    payloads = tuple(
        path
        for path in output_dir.iterdir()
        if path.suffix == ".whl" or path.name.endswith(".tar.gz")
    )
    write_manifest(
        output_dir,
        identity=identity,
        artifacts=payloads,
        image_ids=image_ids,
    )
    return identity


def main(argv: Sequence[str] | None = None) -> int:
    """Run the release build from the repository root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Artifact directory (default: artifacts/release/v<version>)",
    )
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    version = project_version(root)
    output_dir = args.output_dir or root / "artifacts/release" / f"v{version}"
    identity = build_release(root, output_dir)
    print(f"Built {identity.tag} artifacts for {identity.commit} in {output_dir}")
    return 0


if __name__ == "__main__":  # pragma: no cover - command-line entrypoint
    raise SystemExit(main())
