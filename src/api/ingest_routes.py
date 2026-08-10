"""REST surface for ingesting externally rendered documents.

Currently one producer: Firecrawl webhooks. The handler authenticates the
delivery, rejects anything it cannot store faithfully, and hands each page to the
ingest use case, which commits it through the same HTML-plus-outbox boundary a
native capture uses. Extraction and HXL extractors then run off-request in the
existing workers, so this endpoint never blocks on either.

Authentication is a shared secret rather than the operator session: the caller is
a service, not a person. An unset secret disables the endpoint outright, so a
deployment that never ingests exposes no unauthenticated write path.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool

from src.api.ingest_schemas import (
    FirecrawlWebhookRequest,
    IngestAcceptedResponse,
    IngestedCaptureResponse,
)
from src.api.routes import DatabaseDependency, ScrapeError, validate_public_url
from src.application.ingest_use_cases import INGEST_SOURCE_FIRECRAWL, ingest_external_document
from src.db.ingest_repositories import (
    IngestProvenanceRepository,
    build_ingest_repository,
    ensure_ingest_schema,
)
from src.services.telemetry import capture_context

logger = logging.getLogger(__name__)

router = APIRouter()

# Only the per-page event carries a document. The lifecycle events are
# acknowledged so Firecrawl stops retrying them, but store nothing.
_PAGE_EVENTS = frozenset({"crawl.page", "batch_scrape.page"})


def get_ingest_repository(database: DatabaseDependency) -> IngestProvenanceRepository:
    """Build the provenance repository on the request-scoped connection.

    Schema creation is lazy, as with crawls and collections: a deployment gains
    the table by using the endpoint, with no separate migration step to forget.
    """
    ensure_ingest_schema(database)
    return build_ingest_repository(database)


IngestRepositoryDependency = Annotated[IngestProvenanceRepository, Depends(get_ingest_repository)]


def _verify_signature(body: bytes, header: str | None) -> None:
    """Authenticate a webhook delivery, or raise the matching HTTP error.

    Firecrawl signs the exact request body as ``sha256=<hex>``. Comparison is
    constant-time, and the raw body must be used rather than a re-serialized
    model, since any reordering or whitespace change would invalidate a valid
    signature.
    """
    from src.config import settings

    secret = settings.firecrawl_ingest_secret.get_secret_value()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Firecrawl ingestion is not enabled on this deployment.",
        )
    if not header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Firecrawl-Signature.",
        )
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    provided = header[len("sha256=") :] if header.startswith("sha256=") else header
    if not hmac.compare_digest(expected, provided):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Signature does not match the request body.",
        )


@router.post(
    "/ingest/firecrawl",
    response_model=IngestAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["ingest"],
)
async def ingest_firecrawl_webhook(
    request: Request,
    database: DatabaseDependency,
    provenance: IngestRepositoryDependency,
    x_firecrawl_signature: Annotated[str | None, Header()] = None,
) -> IngestAcceptedResponse:
    """Accept a Firecrawl webhook and durably store each page it carries.

    Pages arrive as ``crawl.page`` events and are stored as externally sourced
    captures — never as policy-validated ones. A delivery is idempotent per
    ``(job id, URL)``, because Firecrawl retries on any non-2xx response.

    A page without HTML is skipped rather than stored: the crawl must request
    ``rawHtml`` for extractors to have anything to read. A page whose URL is not
    publicly routable is skipped too, since accepting one would let a webhook
    write internal-network content into the corpus.
    """
    from src.config import settings

    body = await request.body()
    if len(body) > settings.firecrawl_ingest_max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook body exceeds the configured limit.",
        )
    _verify_signature(body, x_firecrawl_signature)

    payload = FirecrawlWebhookRequest.model_validate_json(body)
    if payload.type not in _PAGE_EVENTS:
        return IngestAcceptedResponse(event=payload.type, source_job_id=payload.id)

    accepted: list[IngestedCaptureResponse] = []
    skipped = 0
    for document in payload.data:
        url = document.source_url()
        html = document.document_html()
        if not url or not html:
            skipped += 1
            logger.warning(
                "Skipping Firecrawl page from job %s: %s",
                payload.id,
                "no source URL" if not url else "no HTML (request rawHtml)",
            )
            continue
        try:
            validate_public_url(url)
        except ScrapeError as exc:
            skipped += 1
            logger.warning("Refusing non-public Firecrawl URL %s: %s", url, exc)
            continue

        result = await run_in_threadpool(
            ingest_external_document,
            url=url,
            html=html,
            database=database,
            provenance=provenance,
            source=INGEST_SOURCE_FIRECRAWL,
            source_job_id=payload.id,
            title=document.title(),
            http_status=document.status_code(),
        )
        disposition = (
            "replayed" if result.replayed else "duplicate" if result.duplicate else "ingested"
        )
        with capture_context(result.capture.id):
            logger.info("Firecrawl page %s stored as capture %s", url, result.capture.id)
        accepted.append(
            IngestedCaptureResponse(
                url=result.capture.requested_url,
                capture_id=result.capture.id,
                state=result.capture.state.value,
                disposition=disposition,
            )
        )

    return IngestAcceptedResponse(
        event=payload.type,
        source_job_id=payload.id,
        accepted=accepted,
        skipped=skipped,
    )
