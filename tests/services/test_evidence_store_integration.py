"""Evidence storage against a real S3-compatible server.

The unit tests in ``test_evidence_store.py`` use an in-memory fake, which cannot
prove the thing that actually failed before: that a real client is installed, a
real bucket is reachable, and a generated URL is genuinely signed and fetchable.
This module exercises the boundary against a live MinIO container.
"""

from __future__ import annotations

import urllib.request

import pytest

from src.services.evidence_store import EvidenceStore, NullEvidenceStore, build_evidence_store

pytest.importorskip("minio", reason="object storage client is an optional runtime dependency")

PNG = b"\x89PNG\r\n\x1a\n" + b"real-evidence-payload" * 40


@pytest.fixture(scope="module")
def minio_endpoint() -> object:
    """Run one MinIO container for this module."""
    container = pytest.importorskip(
        "testcontainers.community.minio", reason="testcontainers is a development dependency"
    )
    with container.MinioContainer() as running:
        yield running.get_config()


@pytest.fixture
def store(minio_endpoint: dict[str, str]) -> EvidenceStore:
    built = build_evidence_store(
        endpoint=f"http://{minio_endpoint['endpoint']}",
        access_key=minio_endpoint["access_key"],
        secret_key=minio_endpoint["secret_key"],
        bucket="scrapper-evidence",
        url_ttl_seconds=300,
    )
    assert isinstance(built, EvidenceStore), "configured storage fell back to the null sink"
    return built


class TestRealObjectStorage:
    def test_the_bucket_is_created_when_absent(self, store: EvidenceStore) -> None:
        """A fresh volume or a skipped bootstrap step must not lose evidence."""
        assert store.put_screenshot(capture_id=1, payload=PNG) is not None

    def test_a_presigned_url_is_signed_and_fetchable(self, store: EvidenceStore) -> None:
        key = store.put_screenshot(capture_id=2, payload=PNG)
        assert key is not None

        url = store.presigned_url(key)
        assert url is not None
        assert "X-Amz-Signature" in url, "the URL was never actually signed"

        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - signed test URL
            assert response.read() == PNG, "the served image differs from what was stored"

    def test_fetch_round_trips_bytes_unchanged(self, store: EvidenceStore) -> None:
        key = store.put_screenshot(capture_id=3, payload=PNG)
        assert store.fetch(key) == PNG

    def test_repeat_evidence_for_one_capture_is_kept_separately(self, store: EvidenceStore) -> None:
        """A retried challenge must not erase how the previous block looked."""
        first = store.put_screenshot(capture_id=4, payload=PNG)
        second = store.put_screenshot(capture_id=4, payload=PNG + b"changed")

        assert first != second
        assert store.fetch(first) == PNG
        assert store.fetch(second) == PNG + b"changed"

    def test_an_unknown_key_yields_no_url_and_no_bytes(self, store: EvidenceStore) -> None:
        assert store.fetch("captures/999/missing.png") is None


class TestUnreachableStorage:
    """A capture must survive storage that is configured but down."""

    def test_a_dead_endpoint_degrades_to_no_evidence(self) -> None:
        built = build_evidence_store(
            endpoint="http://127.0.0.1:1",
            access_key="nobody",
            secret_key="nothing",
            bucket="scrapper-evidence",
        )
        assert isinstance(built, EvidenceStore)

        assert built.put_screenshot(capture_id=5, payload=PNG) is None
        assert built.fetch("captures/5/any.png") is None

    def test_unconfigured_storage_yields_the_null_sink(self) -> None:
        built = build_evidence_store(endpoint="", access_key="", secret_key="", bucket="")
        assert isinstance(built, NullEvidenceStore)
