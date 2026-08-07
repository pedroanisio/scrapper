"""REST surface for extractor management.

Thin adapter over ExtractionService: handlers translate application/domain
errors to HTTP statuses and hold no business logic themselves.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from src.api.extractor_schemas import (
    DryRunResponse,
    ExtractionResultListResponse,
    ExtractionResultResponse,
    ExtractorBundle,
    ExtractorCreateRequest,
    ExtractorImportRequest,
    ExtractorImportResponse,
    ExtractorListResponse,
    ExtractorResponse,
    ExtractorUpdateRequest,
)
from src.api.routes import DatabaseDependency
from src.application.extraction import (
    CaptureNotFound,
    DatabaseCaptureReader,
    ExtractionService,
    ExtractorNotFound,
)
from src.application.extraction.use_cases import (
    ImportConflictError,
    UnsupportedBundleFormat,
)
from src.db.factory import DatabaseFactory
from src.domain.extraction.model import (
    DuplicateExtractorName,
    InvalidHxlRule,
    InvalidUrlScope,
)

router = APIRouter()


def get_extraction_service(database: DatabaseDependency) -> ExtractionService:
    """Build the per-request service over repositories sharing the adapter connection."""
    extractors, results = DatabaseFactory.extractor_repositories(database)
    return ExtractionService(
        extractors=extractors, results=results, captures=DatabaseCaptureReader(database)
    )


ServiceDependency = Annotated[ExtractionService, Depends(get_extraction_service)]


async def run_translated[T](func: Callable[..., T], /, *args: object, **kwargs: object) -> T:
    """Run a sync use case in the threadpool, mapping typed errors to HTTP statuses."""
    try:
        return await run_in_threadpool(func, *args, **kwargs)
    except UnsupportedBundleFormat as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ImportConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (InvalidHxlRule, InvalidUrlScope) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DuplicateExtractorName as exc:
        raise HTTPException(
            status_code=409, detail=f"extractor name already in use: {exc}"
        ) from exc
    except ExtractorNotFound as exc:
        raise HTTPException(status_code=404, detail=f"extractor not found: {exc}") from exc
    except CaptureNotFound as exc:
        raise HTTPException(status_code=404, detail=f"capture not found: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/extractors",
    response_model=ExtractorResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["extractors"],
)
async def create_extractor(
    request: ExtractorCreateRequest, service: ServiceDependency
) -> ExtractorResponse:
    """Create an extractor; the HXL rule is compile-validated before anything persists."""
    definition = await run_translated(
        service.create_extractor,
        name=request.name,
        scope_kind=request.scope_kind,
        scope_value=request.scope_value,
        rule_source=request.rule_source,
    )
    return ExtractorResponse.from_definition(definition)


@router.get("/extractors", response_model=ExtractorListResponse, tags=["extractors"])
async def list_extractors(service: ServiceDependency) -> ExtractorListResponse:
    """List every stored extractor."""
    definitions = await run_translated(service.list_extractors)
    extractors = [ExtractorResponse.from_definition(d) for d in definitions]
    return ExtractorListResponse(extractors=extractors, total=len(extractors))


_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]")


def _attachment(bundle: dict[str, object], filename: str) -> JSONResponse:
    """Serve a bundle as a download.

    The filename is slugified so an extractor name cannot inject header
    content or a path separator into Content-Disposition.
    """
    safe = _UNSAFE_FILENAME.sub("-", filename)
    return JSONResponse(
        content=bundle, headers={"content-disposition": f'attachment; filename="{safe}"'}
    )


@router.get("/extractors/export", tags=["extractors"], response_model=ExtractorBundle)
async def export_all_extractors(service: ServiceDependency) -> JSONResponse:
    """Export every extractor, ordered by name so two exports diff cleanly.

    Declared before /extractors/{extractor_id} so the literal path wins.
    """
    bundle = await run_translated(service.export_all_extractors)
    stamp = str(bundle.get("exported_at", ""))[:10].replace("-", "")
    return _attachment(bundle, f"scrapper-extractors-{stamp}.json")


@router.get(
    "/extractors/{extractor_id}/export", tags=["extractors"], response_model=ExtractorBundle
)
async def export_extractor(extractor_id: int, service: ServiceDependency) -> JSONResponse:
    """Export one extractor as a bundle of length 1 — itself a valid import payload."""
    bundle = await run_translated(service.export_extractor, extractor_id)
    name = str(bundle["extractors"][0]["name"])
    return _attachment(bundle, f"scrapper-extractor-{name}.json")


@router.post("/extractors/import", response_model=ExtractorImportResponse, tags=["extractors"])
async def import_extractors(
    request: ExtractorImportRequest, service: ServiceDependency
) -> ExtractorImportResponse:
    """Import a bundle. Validation is all-or-nothing: one bad rule persists nothing."""
    report = await run_translated(
        service.import_extractors,
        {
            "format": request.format,
            "extractors": [entry.model_dump() for entry in request.extractors],
        },
        on_conflict=request.on_conflict,
        dry_run=request.dry_run,
    )
    return ExtractorImportResponse.model_validate(report)


@router.get("/extractors/{extractor_id}", response_model=ExtractorResponse, tags=["extractors"])
async def get_extractor(extractor_id: int, service: ServiceDependency) -> ExtractorResponse:
    """Fetch one extractor by id."""
    definition = await run_translated(service.get_extractor, extractor_id)
    return ExtractorResponse.from_definition(definition)


@router.put("/extractors/{extractor_id}", response_model=ExtractorResponse, tags=["extractors"])
async def update_extractor(
    extractor_id: int, request: ExtractorUpdateRequest, service: ServiceDependency
) -> ExtractorResponse:
    """Partially update an extractor in place; rule/scope changes re-validate."""
    definition = await run_translated(
        service.update_extractor,
        extractor_id,
        name=request.name,
        scope_kind=request.scope_kind,
        scope_value=request.scope_value,
        rule_source=request.rule_source,
        enabled=request.enabled,
    )
    return ExtractorResponse.from_definition(definition)


@router.delete(
    "/extractors/{extractor_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["extractors"],
)
async def delete_extractor(extractor_id: int, service: ServiceDependency) -> None:
    """Delete an extractor; its stored results cascade away with it."""
    await run_translated(service.delete_extractor, extractor_id)


@router.post("/extractors/{extractor_id}/test", response_model=DryRunResponse, tags=["extractors"])
async def test_extractor(
    extractor_id: int,
    service: ServiceDependency,
    content_id: Annotated[int, Query(gt=0)],
) -> DryRunResponse:
    """Dry run: execute the extractor against a stored capture without persisting."""
    outcome = await run_translated(service.test_extractor, extractor_id, content_id=content_id)
    return DryRunResponse(
        records=outcome.records,
        errors=outcome.errors,
        dropped=outcome.dropped,
        rule_hash=outcome.rule_hash,
        coverage_report=outcome.coverage_report,
    )


@router.get("/extractions", response_model=ExtractionResultListResponse, tags=["extractors"])
async def list_extraction_results(
    service: ServiceDependency,
    content_id: Annotated[int, Query(gt=0)],
) -> ExtractionResultListResponse:
    """List stored extraction results for a capture."""
    rows = await run_translated(service.list_results_for_capture, content_id)
    return ExtractionResultListResponse(
        results=[ExtractionResultResponse.from_result(r) for r in rows]
    )
