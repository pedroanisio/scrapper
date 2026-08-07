"""Pydantic schemas for the extractor management API.

Kept separate from src/api/schemas.py deliberately: that module is a shared
surface with the capture endpoints and is under concurrent change.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.domain.extraction.model import ExtractionResult, ExtractorDefinition

ScopeKindName = Literal["exact", "domain", "pattern"]


class ExtractorCreateRequest(BaseModel):
    """Define a new HXL extractor bound to a URL scope."""

    name: str = Field(min_length=1, max_length=200)
    scope_kind: ScopeKindName
    scope_value: str = Field(min_length=1)
    rule_source: str = Field(min_length=1, description="HXL rule; must compile")


class ExtractorUpdateRequest(BaseModel):
    """In-place partial update; only supplied fields change."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    scope_kind: ScopeKindName | None = None
    scope_value: str | None = Field(default=None, min_length=1)
    rule_source: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None


class ExtractorResponse(BaseModel):
    """A stored extractor definition."""

    id: int
    name: str
    scope_kind: ScopeKindName
    scope_value: str
    rule_source: str
    enabled: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_definition(cls, definition: ExtractorDefinition) -> ExtractorResponse:
        assert definition.id is not None  # persisted definitions always carry ids
        return cls(
            id=definition.id,
            name=definition.name,
            scope_kind=definition.scope.kind.value,
            scope_value=definition.scope.value,
            rule_source=definition.rule.source,
            enabled=definition.enabled,
            created_at=definition.created_at,
            updated_at=definition.updated_at,
        )


class ExtractorListResponse(BaseModel):
    """All stored extractors."""

    extractors: list[ExtractorResponse]
    total: int = Field(ge=0)


class BundleEntry(BaseModel):
    """One portable extractor: exactly the fields that define its behaviour."""

    name: str = Field(min_length=1, max_length=200)
    scope_kind: ScopeKindName
    scope_value: str = Field(min_length=1)
    rule_source: str = Field(min_length=1, description="HXL rule; must compile")


class ExtractorBundle(BaseModel):
    """Versioned export envelope; also accepted verbatim by import."""

    format: str = Field(description="Format identifier and version")
    exported_at: str | None = None
    extractors: list[BundleEntry]


class ExtractorImportRequest(BaseModel):
    """An export bundle plus the import-time controls.

    The controls carry defaults so an unmodified export file is a valid body.
    """

    format: str
    exported_at: str | None = None
    extractors: list[BundleEntry]
    on_conflict: Literal["skip", "replace", "fail"] = "skip"
    dry_run: bool = False


class ImportItemReport(BaseModel):
    """What happened to one entry."""

    index: int
    name: str
    action: Literal["created", "replaced", "skipped"]
    id: int | None = None
    reason: str | None = None


class ExtractorImportResponse(BaseModel):
    """Per-item outcome plus aggregate counts.

    Per-item detail is required: with on_conflict=skip the counts alone cannot
    tell an operator which rules failed to land.
    """

    dry_run: bool
    created: int = Field(ge=0)
    replaced: int = Field(ge=0)
    skipped: int = Field(ge=0)
    total: int = Field(ge=0)
    items: list[ImportItemReport]


class DryRunResponse(BaseModel):
    """Outcome of executing an extractor against a stored capture (nothing persisted)."""

    records: dict[str, Any] | None
    errors: list[str]
    dropped: int = Field(ge=0)
    rule_hash: str
    coverage_report: str


class ExtractionResultResponse(BaseModel):
    """A persisted extraction result for a (capture, extractor) pair."""

    id: int | None
    scrap_id: int
    extractor_id: int
    rule_hash: str
    records: dict[str, Any] | None
    errors: list[str]
    dropped: int
    created_at: datetime | None

    @classmethod
    def from_result(cls, result: ExtractionResult) -> ExtractionResultResponse:
        return cls(
            id=result.id,
            scrap_id=result.scrap_id,
            extractor_id=result.extractor_id,
            rule_hash=result.rule_hash,
            records=result.records,
            errors=result.errors,
            dropped=result.dropped,
            created_at=result.created_at,
        )


class ExtractionResultListResponse(BaseModel):
    """All extraction results stored for one capture."""

    results: list[ExtractionResultResponse]
