"""Ingest an externally rendered document without claiming it was captured here.

Scrapper's evidentiary contract is that a stored capture was rendered by its own
credential-free browser, validated against public-only network policy on every
subresource, and classified against anti-bot challenges. A document handed to us
by Firecrawl satisfies none of that: a different engine fetched it, possibly
through a stealth proxy, with no subresource policy enforcement.

So an ingested document is persisted through the *same* durable boundary as a
capture — one transaction storing HTML, the capture row, its transition, and the
extraction outbox event — while being permanently marked as externally sourced in
``capture_provenance``. Extraction and HXL extractors then run unchanged, because
they read the stored HTML and do not care who fetched it, and every surface that
reports a capture can still tell an operator that this one was never policy-checked.

The precedent is the noVNC handoff, which imports an operator-reviewed page on
that operator's authority because re-classifying it would reject a page that is
demonstrably fine. This is the same move for a different authority.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol

from src.db.database import IDatabase
from src.domain.capture_job import CaptureRecord, CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.telemetry import capture_context

INGEST_SOURCE_FIRECRAWL = "firecrawl"


class ProvenanceRepository(Protocol):  # pragma: no cover - structural typing contract
    """Records which external source produced a capture, and under what job."""

    def record(
        self,
        *,
        capture_id: int,
        source: str,
        source_job_id: str | None,
        source_url: str,
    ) -> None: ...

    def find_capture(self, *, source: str, source_job_id: str, source_url: str) -> int | None: ...


@dataclass(frozen=True)
class IngestResult:
    """Outcome of ingesting one external document."""

    capture: CaptureRecord
    content_id: int | None = None
    duplicate: bool = False
    replayed: bool = False


def ingest_external_document(
    *,
    url: str,
    html: str,
    database: IDatabase,
    provenance: ProvenanceRepository,
    source: str = INGEST_SOURCE_FIRECRAWL,
    source_job_id: str | None = None,
    final_url: str | None = None,
    title: str = "",
    http_status: int | None = None,
) -> IngestResult:
    """Persist ``html`` as a durable, externally sourced capture of ``url``.

    Idempotent per ``(source, source_job_id, url)``: a webhook redelivery returns
    the capture the first delivery created rather than storing it twice. Firecrawl
    retries ``crawl.page`` on any non-2xx, so this is the ordinary path, not an
    edge case.

    Args:
        html: The rendered HTML. Requesting ``rawHtml`` from Firecrawl is what
            makes HXL extractors work on the result; markdown alone would give
            text and search but no structured extraction.
        source_job_id: The upstream crawl/job id, retained for traceability and
            used as the idempotency key.
    """
    if source_job_id is not None:
        existing_id = provenance.find_capture(
            source=source, source_job_id=source_job_id, source_url=url
        )
        if existing_id is not None:
            existing = database.get_capture(existing_id)
            if existing is not None:
                return IngestResult(capture=existing, replayed=True)

    capture = database.create_capture(url)
    with capture_context(capture.id):
        # The provenance row precedes the content commit so that a crash between
        # them leaves a capture marked external rather than one silently
        # indistinguishable from a policy-validated capture. Over-marking is safe;
        # under-marking would break the guarantee this module exists to keep.
        provenance.record(
            capture_id=capture.id,
            source=source,
            source_job_id=source_job_id,
            source_url=url,
        )
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        observation = CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=url,
            final_url=final_url or url,
            title=title,
            content=html,
            content_sha256=hashlib.sha256(html.encode("utf-8")).hexdigest(),
            http_status=http_status,
            engine=source,
        )
        stored = database.complete_capture(capture.id, observation)

    if stored is None:
        # Same content already stored under a different capture: the content table
        # is keyed by (url, md5), so this is a re-ingest of an unchanged page.
        failed = database.transition_capture(
            capture.id,
            CaptureState.FAILED,
            outcome=CaptureOutcome.CAPTURED,
            final_url=observation.final_url,
            title=observation.title,
            content_sha256=observation.content_sha256,
            http_status=observation.http_status,
            error_code="duplicate_content",
            message="Content already exists.",
        )
        return IngestResult(capture=failed, duplicate=True)

    persisted = database.get_capture(capture.id)
    assert persisted is not None  # complete_capture just persisted it
    return IngestResult(capture=persisted, content_id=stored.content_id)
