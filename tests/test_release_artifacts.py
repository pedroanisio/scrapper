"""Release artifacts are tied to one clean commit and carry verifiable digests."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts.build_release_artifacts import (
    ReleaseIdentity,
    artifact_record,
    assert_release_tag,
    project_version,
    write_manifest,
)


def test_project_version_matches_the_release_metadata() -> None:
    assert project_version(Path.cwd()) == "2.3.0"


def test_artifact_record_contains_size_and_sha256(tmp_path: Path) -> None:
    payload = tmp_path / "scrapper.whl"
    payload.write_bytes(b"release bytes")

    assert artifact_record(payload) == {
        "sha256": hashlib.sha256(b"release bytes").hexdigest(),
        "size": 13,
    }


def test_release_tag_must_point_at_the_exact_commit() -> None:
    identity = ReleaseIdentity(version="2.3.0", commit="abc123", tag="v2.3.0")

    assert_release_tag(identity, {"v2.3.0"})
    with pytest.raises(RuntimeError, match="v2.3.0"):
        assert_release_tag(identity, {"v2.2.0"})


def test_manifest_and_checksums_are_deterministic(tmp_path: Path) -> None:
    wheel = tmp_path / "scrapper-2.3.0-py3-none-any.whl"
    source = tmp_path / "scrapper-2.3.0-source.tar.gz"
    wheel.write_bytes(b"wheel")
    source.write_bytes(b"source")
    identity = ReleaseIdentity(version="2.3.0", commit="abc123", tag="v2.3.0")

    write_manifest(
        tmp_path,
        identity=identity,
        artifacts=(source, wheel),
        image_ids={"scrapper:2.3.0": "sha256:runtime"},
    )

    manifest = json.loads((tmp_path / "release-manifest.json").read_text())
    assert manifest == {
        "schema_version": 1,
        "version": "2.3.0",
        "tag": "v2.3.0",
        "commit": "abc123",
        "artifacts": {
            source.name: artifact_record(source),
            wheel.name: artifact_record(wheel),
        },
        "images": {"scrapper:2.3.0": {"image_id": "sha256:runtime"}},
    }
    lines = (tmp_path / "SHA256SUMS").read_text().splitlines()
    names = [line.split("  ", 1)[1] for line in lines]
    assert names == sorted(names)
    assert set(names) == {source.name, wheel.name}


def test_release_make_targets_include_full_acceptance_and_artifact_build() -> None:
    makefile = Path("Makefile").read_text()

    assert "release-check: check test-final-image" in makefile
    assert "release-artifacts:" in makefile
    assert "scripts/build_release_artifacts.py" in makefile
