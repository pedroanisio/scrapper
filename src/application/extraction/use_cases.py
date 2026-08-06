"""Application service for the extraction context.

Thin orchestration over the domain model and ports; no framework imports.
Use-case map: create/get/list/update/delete extractor, test_extractor
(dry run), run_extractors_for_capture, list_results_for_capture.
"""

from __future__ import annotations

import logging

from src.domain.extraction.matcher import ExtractorMatcher
from src.domain.extraction.model import (
    ExtractionOutcome,
    ExtractionResult,
    ExtractorDefinition,
    HxlRule,
    ScopeKind,
    UrlScope,
)
from src.domain.extraction.ports import ExtractionResultRepository, ExtractorRepository

from .capture_reader import CaptureReader

logger = logging.getLogger(__name__)


class ExtractionApplicationError(Exception):
    """Base class for application-level failures in the extraction context."""


class ExtractorNotFound(ExtractionApplicationError):
    """No extractor exists with the requested id."""


class CaptureNotFound(ExtractionApplicationError):
    """No stored capture exists with the requested content id."""


def _scope(kind: str, value: str) -> UrlScope:
    try:
        scope_kind = ScopeKind(kind)
    except ValueError as exc:
        valid = ", ".join(k.value for k in ScopeKind)
        raise ValueError(f"unknown scope kind {kind!r}; expected one of: {valid}") from exc
    return UrlScope(scope_kind, value)


class ExtractionService:
    """Use cases for managing extractors and running them against captures."""

    def __init__(
        self,
        *,
        extractors: ExtractorRepository,
        results: ExtractionResultRepository,
        captures: CaptureReader,
        matcher: ExtractorMatcher | None = None,
    ) -> None:
        self.extractors = extractors
        self.results = results
        self.captures = captures
        self.matcher = matcher or ExtractorMatcher()

    # -- CRUD -----------------------------------------------------------------

    def create_extractor(
        self, *, name: str, scope_kind: str, scope_value: str, rule_source: str
    ) -> ExtractorDefinition:
        """Validate and persist a new extractor; invalid rules/scopes never reach storage."""
        definition = ExtractorDefinition.create(
            name=name, scope=_scope(scope_kind, scope_value), rule=HxlRule(rule_source)
        )
        definition.id = self.extractors.add(definition)
        return definition

    def get_extractor(self, extractor_id: int) -> ExtractorDefinition:
        definition = self.extractors.get(extractor_id)
        if definition is None:
            raise ExtractorNotFound(str(extractor_id))
        return definition

    def list_extractors(self) -> list[ExtractorDefinition]:
        return self.extractors.list_all()

    def update_extractor(
        self,
        extractor_id: int,
        *,
        name: str | None = None,
        scope_kind: str | None = None,
        scope_value: str | None = None,
        rule_source: str | None = None,
        enabled: bool | None = None,
    ) -> ExtractorDefinition:
        """In-place update (decision dec-3); only supplied fields change."""
        definition = self.get_extractor(extractor_id)
        scope: UrlScope | None = None
        if scope_kind is not None or scope_value is not None:
            scope = _scope(
                scope_kind if scope_kind is not None else definition.scope.kind.value,
                scope_value if scope_value is not None else definition.scope.value,
            )
        definition.update(
            name=name,
            scope=scope,
            rule=HxlRule(rule_source) if rule_source is not None else None,
        )
        if enabled is True:
            definition.enable()
        elif enabled is False:
            definition.disable()
        if not self.extractors.update(definition):
            raise ExtractorNotFound(str(extractor_id))
        return definition

    def delete_extractor(self, extractor_id: int) -> None:
        if not self.extractors.delete(extractor_id):
            raise ExtractorNotFound(str(extractor_id))

    # -- Execution ------------------------------------------------------------

    def _capture(self, content_id: int) -> tuple[str, str]:
        url = self.captures.get_url(content_id)
        html = self.captures.get_html(content_id)
        if url is None or html is None:
            raise CaptureNotFound(str(content_id))
        return url, html

    def test_extractor(self, extractor_id: int, *, content_id: int) -> ExtractionOutcome:
        """Dry run: execute one extractor against a stored capture, persisting nothing."""
        definition = self.get_extractor(extractor_id)
        _, html = self._capture(content_id)
        return definition.execute(html)

    def run_extractors_for_capture(self, content_id: int) -> list[ExtractionResult]:
        """Run ALL enabled matching extractors (dec-1) and upsert one result per pair.

        A failing extractor is logged and skipped; it never blocks the others.
        """
        url, html = self._capture(content_id)
        stored: list[ExtractionResult] = []
        for definition in self.matcher.select(url, self.extractors.list_enabled()):
            assert definition.id is not None  # persisted definitions always carry ids
            try:
                outcome = definition.execute(html)
            except Exception:
                logger.exception(
                    "Extractor %s (%s) failed on capture %s",
                    definition.id,
                    definition.name,
                    content_id,
                )
                continue
            result = ExtractionResult(
                scrap_id=content_id,
                extractor_id=definition.id,
                rule_hash=outcome.rule_hash,
                records=outcome.records,
                errors=outcome.errors,
                dropped=outcome.dropped,
            )
            result.id = self.results.upsert(result)
            stored.append(result)
        return stored

    def list_results_for_capture(self, content_id: int) -> list[ExtractionResult]:
        return self.results.list_for_scrap(content_id)

    def list_matching_extractors(self, url: str) -> list[ExtractorDefinition]:
        """Return every enabled extractor whose scope matches the URL."""
        return self.matcher.select(url, self.extractors.list_enabled())
