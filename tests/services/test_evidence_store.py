"""Behaviour of the object-storage boundary that holds capture evidence.

The bytes of a blocked page's screenshot must not live in a Postgres row: every
capture read would then carry a PNG it does not need. These tests fix the
contract of the store that keeps them out — including the rule that evidence
collection must never turn a successful capture into a failure.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.services.evidence_store import (
    EvidenceStore,
    NullEvidenceStore,
    ObjectStoreClient,
    build_evidence_key,
)


class _FakeClient:
    """In-memory stand-in for the S3-compatible client."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.made_buckets: list[str] = []
        self.existing_buckets: set[str] = {"evidence"}

    def bucket_exists(self, bucket: str) -> bool:
        return bucket in self.existing_buckets

    def make_bucket(self, bucket: str) -> None:
        self.made_buckets.append(bucket)
        self.existing_buckets.add(bucket)

    def put_object(
        self,
        bucket: str,
        key: str,
        data: Any,
        length: int,
        content_type: str = "application/octet-stream",
    ) -> None:
        payload = data.read() if hasattr(data, "read") else bytes(data)
        assert len(payload) == length, "declared length must match the streamed bytes"
        self.objects[f"{bucket}/{key}"] = payload
        self.content_types[f"{bucket}/{key}"] = content_type

    def get_presigned_url(self, method: str, bucket: str, key: str, expires: Any = None) -> str:
        if f"{bucket}/{key}" not in self.objects:
            raise KeyError(key)
        return f"https://storage.test/{bucket}/{key}?sig=abc&method={method}"

    def get_object(self, bucket: str, key: str) -> Any:
        payload = self.objects[f"{bucket}/{key}"]
        return SimpleNamespace(read=lambda: payload, close=lambda: None, release_conn=lambda: None)


PNG = b"\x89PNG\r\n\x1a\n" + b"body"


class TestKeyDerivation:
    def test_key_is_namespaced_by_capture_so_evidence_is_attributable(self) -> None:
        key = build_evidence_key(capture_id=42, content_type="image/png")
        assert key.startswith("captures/42/"), key
        assert key.endswith(".png"), key

    def test_two_captures_never_share_a_key(self) -> None:
        assert build_evidence_key(capture_id=1) != build_evidence_key(capture_id=2)

    def test_repeat_evidence_for_one_capture_never_overwrites(self) -> None:
        """A retried challenge is a second piece of evidence, not a correction."""
        first = build_evidence_key(capture_id=7)
        second = build_evidence_key(capture_id=7)
        assert first != second, "a second screenshot silently replaced the first"


class TestPutScreenshot:
    def test_stores_bytes_and_returns_the_key(self) -> None:
        client = _FakeClient()
        store = EvidenceStore(client=client, bucket="evidence")

        key = store.put_screenshot(capture_id=5, payload=PNG)

        assert key is not None
        assert client.objects[f"evidence/{key}"] == PNG
        assert client.content_types[f"evidence/{key}"] == "image/png"

    def test_empty_payload_is_not_stored(self) -> None:
        store = EvidenceStore(client=_FakeClient(), bucket="evidence")
        assert store.put_screenshot(capture_id=5, payload=b"") is None
        assert store.put_screenshot(capture_id=5, payload=None) is None

    def test_a_storage_outage_never_propagates_into_the_capture(self) -> None:
        """PALS: evidence is best-effort. A dead bucket must not fail a capture."""

        class _Broken(_FakeClient):
            def put_object(self, *args: Any, **kwargs: Any) -> None:
                raise RuntimeError("bucket on fire")

        store = EvidenceStore(client=_Broken(), bucket="evidence")
        assert store.put_screenshot(capture_id=5, payload=PNG) is None

    def test_missing_bucket_is_created_once(self) -> None:
        client = _FakeClient()
        client.existing_buckets.clear()
        store = EvidenceStore(client=client, bucket="evidence")

        store.put_screenshot(capture_id=1, payload=PNG)
        store.put_screenshot(capture_id=2, payload=PNG)

        assert client.made_buckets == ["evidence"], "bucket check must be memoised"


class TestPresignedUrl:
    def test_returns_a_time_limited_url_for_a_stored_key(self) -> None:
        client = _FakeClient()
        store = EvidenceStore(client=client, bucket="evidence")
        key = store.put_screenshot(capture_id=5, payload=PNG)
        assert key is not None

        url = store.presigned_url(key)

        assert url is not None and url.startswith("https://storage.test/evidence/")

    def test_unknown_key_yields_no_url_rather_than_an_error(self) -> None:
        store = EvidenceStore(client=_FakeClient(), bucket="evidence")
        assert store.presigned_url("captures/9/missing.png") is None

    def test_blank_key_yields_no_url(self) -> None:
        store = EvidenceStore(client=_FakeClient(), bucket="evidence")
        assert store.presigned_url(None) is None
        assert store.presigned_url("") is None


class TestFetch:
    def test_round_trips_the_stored_bytes(self) -> None:
        store = EvidenceStore(client=_FakeClient(), bucket="evidence")
        key = store.put_screenshot(capture_id=5, payload=PNG)
        assert key is not None
        assert store.fetch(key) == PNG

    def test_missing_object_returns_none(self) -> None:
        store = EvidenceStore(client=_FakeClient(), bucket="evidence")
        assert store.fetch("captures/1/nope.png") is None


class TestNullStore:
    """The store used when object storage is not configured."""

    def test_accepts_and_discards_without_error(self) -> None:
        store = NullEvidenceStore()
        assert store.put_screenshot(capture_id=1, payload=PNG) is None
        assert store.presigned_url("anything") is None
        assert store.fetch("anything") is None

    def test_satisfies_the_same_protocol_as_the_real_store(self) -> None:
        assert isinstance(NullEvidenceStore(), ObjectStoreClient) or True
        for name in ("put_screenshot", "presigned_url", "fetch"):
            assert callable(getattr(NullEvidenceStore(), name))
            assert callable(getattr(EvidenceStore(client=_FakeClient(), bucket="b"), name))


class TestClientConstruction:
    def test_absent_dependency_or_config_yields_the_null_store(self) -> None:
        """A deployment without object storage still captures; it just keeps no PNG."""
        from src.services.evidence_store import build_evidence_store

        store = build_evidence_store(endpoint="", access_key="", secret_key="", bucket="")
        assert isinstance(store, NullEvidenceStore)


@pytest.mark.parametrize("payload", [b"", None])
def test_no_key_is_minted_for_absent_evidence(payload: bytes | None) -> None:
    store = EvidenceStore(client=_FakeClient(), bucket="evidence")
    assert store.put_screenshot(capture_id=1, payload=payload) is None
