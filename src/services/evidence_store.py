"""Object-storage boundary for capture evidence.

A blocked page's screenshot is the only record of what blocked us once the
challenge body is discarded. Those bytes belong in an S3-compatible bucket, not
in a Postgres row: ``capture_jobs`` is read on every poll, and a PNG embedded
there would be paid for by every one of those reads. Postgres keeps the object
key; the bucket keeps the image.

Evidence collection is strictly best-effort. Every failure here — an unreachable
endpoint, a missing bucket, a client library that was never installed — degrades
to "no screenshot" and never to "no capture". A capture that rendered is a
capture worth keeping even when its diagnosis is incomplete.
"""

from __future__ import annotations

import io
import logging
import uuid
from datetime import timedelta
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

#: How long a generated evidence URL stays valid. Long enough for an operator to
#: open it from an admin page or an API response, short enough that a leaked URL
#: stops working.
PRESIGNED_URL_TTL = timedelta(minutes=15)

_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


@runtime_checkable
class ObjectStoreClient(Protocol):  # pragma: no cover - structural typing contract
    """The subset of an S3-compatible client this module depends on.

    Parameters are positional-only: ``minio.Minio`` names them ``bucket_name``
    and ``object_name``, so binding by name here would reject the very client
    this protocol describes. Return types are ``Any`` because the real methods
    return richer objects (``ObjectWriteResult``, ``HTTPResponse``) than this
    module reads.
    """

    def bucket_exists(self, bucket: str, /) -> bool: ...

    def make_bucket(self, bucket: str, /) -> Any: ...

    def put_object(
        self,
        bucket: str,
        key: str,
        data: Any,
        length: int,
        /,
        content_type: str = ...,
    ) -> Any: ...

    def get_presigned_url(
        self, method: str, bucket: str, key: str, /, expires: Any = ...
    ) -> str: ...

    def get_object(self, bucket: str, key: str, /) -> Any: ...


@runtime_checkable
class EvidenceSink(Protocol):  # pragma: no cover - structural typing contract
    """What the capture pipeline needs from evidence storage."""

    def put_screenshot(self, *, capture_id: int, payload: bytes | None) -> str | None: ...

    def presigned_url(self, key: str | None) -> str | None: ...

    def fetch(self, key: str | None) -> bytes | None: ...


def build_evidence_key(capture_id: int, content_type: str = "image/png") -> str:
    """Return a unique object key attributing this evidence to one capture.

    The random suffix means a retried challenge adds a second observation rather
    than overwriting the first: evidence is append-only, because the earlier
    screenshot is what shows how the block changed.
    """
    extension = _EXTENSIONS.get(content_type, ".bin")
    return f"captures/{capture_id}/{uuid.uuid4().hex}{extension}"


class EvidenceStore:
    """Store capture evidence in an S3-compatible bucket."""

    def __init__(
        self,
        *,
        client: ObjectStoreClient,
        bucket: str,
        url_ttl: timedelta = PRESIGNED_URL_TTL,
    ) -> None:
        self.client = client
        self.bucket = bucket
        self.url_ttl = url_ttl
        self._bucket_ready = False

    def _ensure_bucket(self) -> None:
        """Create the bucket on first use; remember that it exists.

        A fresh MinIO volume has no bucket, and the deployment's bootstrap step
        can be skipped or run against a different volume, so the writer must not
        assume one is present.
        """
        if self._bucket_ready:
            return
        if not self.client.bucket_exists(self.bucket):
            self.client.make_bucket(self.bucket)
        self._bucket_ready = True

    def put_screenshot(
        self,
        *,
        capture_id: int,
        payload: bytes | None,
        content_type: str = "image/png",
    ) -> str | None:
        """Persist ``payload`` and return its object key, or None if not stored."""
        if not payload:
            return None
        key = build_evidence_key(capture_id, content_type)
        try:
            self._ensure_bucket()
            self.client.put_object(
                self.bucket,
                key,
                io.BytesIO(payload),
                len(payload),
                content_type=content_type,
            )
        except Exception:
            # Best-effort by contract: a capture must never fail because its
            # diagnostic image could not be filed.
            logger.warning(
                "Could not store capture evidence for capture %s; continuing without it",
                capture_id,
                exc_info=True,
            )
            return None
        return key

    def presigned_url(self, key: str | None) -> str | None:
        """Return a time-limited URL for ``key``, or None when unavailable."""
        if not key:
            return None
        try:
            return self.client.get_presigned_url("GET", self.bucket, key, expires=self.url_ttl)
        except Exception:
            logger.debug("Could not sign evidence URL for %s", key, exc_info=True)
            return None

    def fetch(self, key: str | None) -> bytes | None:
        """Return the stored bytes for ``key``, or None when unavailable."""
        if not key:
            return None
        response = None
        try:
            response = self.client.get_object(self.bucket, key)
            payload = response.read()
            return bytes(payload) if payload else None
        except Exception:
            logger.debug("Could not read evidence %s", key, exc_info=True)
            return None
        finally:
            for method in ("close", "release_conn"):
                closer = getattr(response, method, None)
                if closer is not None:
                    try:
                        closer()
                    except Exception:  # pragma: no cover - defensive cleanup
                        logger.debug("Evidence response cleanup failed", exc_info=True)


class NullEvidenceStore:
    """Evidence sink used when object storage is not configured.

    Captures still run and still reach a durable state; they simply keep no
    image. This keeps object storage an optional dependency rather than a
    precondition for capturing anything at all.
    """

    def put_screenshot(
        self,
        *,
        capture_id: int,
        payload: bytes | None,
        content_type: str = "image/png",
    ) -> str | None:
        if payload:
            logger.debug(
                "Object storage is not configured; discarding evidence for capture %s",
                capture_id,
            )
        return None

    def presigned_url(self, key: str | None) -> str | None:
        return None

    def fetch(self, key: str | None) -> bytes | None:
        return None


def build_evidence_store(
    *,
    endpoint: str,
    access_key: str,
    secret_key: str,
    bucket: str,
    secure: bool = False,
    url_ttl_seconds: int | None = None,
) -> EvidenceSink:
    """Build the configured evidence store, degrading to a null sink.

    Returns :class:`NullEvidenceStore` when storage is unconfigured or the
    client library is absent, so a deployment without object storage keeps
    capturing instead of failing at import time.
    """
    if not (endpoint and access_key and secret_key and bucket):
        logger.info("Object storage is not configured; capture evidence will not be retained")
        return NullEvidenceStore()
    try:
        from minio import Minio
    except ModuleNotFoundError:  # pragma: no cover - exercised by deployments without the extra
        logger.warning(
            "minio is not installed; capture evidence will not be retained",
        )
        return NullEvidenceStore()

    host = endpoint.removeprefix("https://").removeprefix("http://").rstrip("/")
    resolved_secure = secure or endpoint.startswith("https://")
    client = Minio(host, access_key=access_key, secret_key=secret_key, secure=resolved_secure)
    ttl = timedelta(seconds=url_ttl_seconds) if url_ttl_seconds else PRESIGNED_URL_TTL
    return EvidenceStore(client=client, bucket=bucket, url_ttl=ttl)
