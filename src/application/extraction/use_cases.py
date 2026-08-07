"""Application service for the extraction context.

Thin orchestration over the domain model and ports; no framework imports.
Use-case map: create/get/list/update/delete extractor, test_extractor
(dry run), run_extractors_for_capture, list_results_for_capture.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime
from typing import Any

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
    """No extractor exists with the requested id.

    The message is self-describing ("extractor 7 not found") because boundaries
    differ in how much context they add: the HTTP and admin layers wrap it in
    their own prefix, while the MCP tool layer surfaces `str(exc)` verbatim. A
    bare id would read there as "Error executing tool dry_run_extractor: 1".
    """

    def __init__(self, extractor_id: int | str) -> None:
        super().__init__(f"extractor {extractor_id} not found")


class UnsupportedBundleFormat(ExtractionApplicationError):
    """The bundle's ``format`` is missing or not understood by this instance."""


class ImportConflictError(ExtractionApplicationError):
    """A name in the bundle already exists and on_conflict=fail was requested."""


class CaptureNotFound(ExtractionApplicationError):
    """No stored capture exists with the requested content id.

    Self-describing for the same reason as :class:`ExtractorNotFound`.
    """

    def __init__(self, content_id: int | str) -> None:
        super().__init__(f"capture {content_id} not found")


BUNDLE_FORMAT = "scrapper.extractors/v1"
"""Format identifier *and* version of the portable extractor bundle."""

CONFLICT_POLICIES = ("skip", "replace", "fail")

_MAX_BUNDLE_ENTRIES = 500
"""Bound on one import; a trivial guard against memory exhaustion."""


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
            raise ExtractorNotFound(extractor_id)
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
            raise ExtractorNotFound(extractor_id)
        return definition

    def delete_extractor(self, extractor_id: int) -> None:
        if not self.extractors.delete(extractor_id):
            raise ExtractorNotFound(extractor_id)

    # -- Portability ----------------------------------------------------------

    @staticmethod
    def _bundle(definitions: list[ExtractorDefinition]) -> dict[str, Any]:
        """Wrap definitions in the versioned envelope.

        Only the four behaviour-defining fields are emitted. id/created_at/
        updated_at are instance-local, and `enabled` is deliberately excluded:
        an import is an explicit act of activation (see
        docs/extractor-portability.md §1).
        """
        return {
            "format": BUNDLE_FORMAT,
            "exported_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "extractors": [
                {
                    "name": definition.name,
                    "scope_kind": definition.scope.kind.value,
                    "scope_value": definition.scope.value,
                    "rule_source": definition.rule.source,
                }
                for definition in definitions
            ],
        }

    def export_extractor(self, extractor_id: int) -> dict[str, Any]:
        """One extractor as a bundle of length 1 — a valid import payload."""
        return self._bundle([self.get_extractor(extractor_id)])

    def export_all_extractors(self) -> dict[str, Any]:
        """Every extractor, enabled or not, ordered by name so exports diff cleanly."""
        return self._bundle(sorted(self.extractors.list_all(), key=lambda d: d.name))

    def import_extractors(
        self,
        bundle: dict[str, Any],
        *,
        on_conflict: str = "skip",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Import a bundle atomically with respect to validation.

        Phase 1 validates the envelope and compiles every rule/scope; phase 2
        persists only if phase 1 found nothing wrong, upholding the project's
        "invalid rules never reach storage" invariant across the whole bundle.

        Phase separation does not make persistence transactional: the adapters
        commit per call, so an infrastructure failure inside phase 2 can leave
        earlier entries written. See docs/extractor-portability.md §3.2.
        """
        if on_conflict not in CONFLICT_POLICIES:
            valid = ", ".join(CONFLICT_POLICIES)
            raise ValueError(f"unknown conflict policy {on_conflict!r}; expected one of: {valid}")

        entries = self._validated_entries(bundle)
        planned = self._plan(entries, on_conflict)

        if dry_run:
            return self._report(planned, dry_run=True)

        for item in planned:
            if item["action"] == "created":
                created = self.create_extractor(**item.pop("_payload"))
                item["id"] = created.id
            elif item["action"] == "replaced":
                payload = item.pop("_payload")
                self.update_extractor(
                    item["id"],
                    scope_kind=payload["scope_kind"],
                    scope_value=payload["scope_value"],
                    rule_source=payload["rule_source"],
                )
            else:
                item.pop("_payload", None)
        return self._report(planned, dry_run=False)

    def _validated_entries(self, bundle: dict[str, Any]) -> list[dict[str, str]]:
        """Phase 1: envelope, uniqueness, then compile every scope and rule."""
        found = bundle.get("format") if isinstance(bundle, dict) else None
        if found != BUNDLE_FORMAT:
            raise UnsupportedBundleFormat(
                f"unsupported format {found!r}; this instance accepts: {BUNDLE_FORMAT}"
            )
        raw = bundle.get("extractors")
        if not isinstance(raw, list):
            raise ValueError("bundle field 'extractors' must be a list")
        if len(raw) > _MAX_BUNDLE_ENTRIES:
            raise ValueError(
                f"bundle holds {len(raw)} extractors; the limit is {_MAX_BUNDLE_ENTRIES}"
            )

        entries: list[dict[str, str]] = []
        seen: set[str] = set()
        errors: list[str] = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                errors.append(f"index {index}: entry must be an object")
                continue
            missing = [
                key
                for key in ("name", "scope_kind", "scope_value", "rule_source")
                if not item.get(key)
            ]
            if missing:
                errors.append(f"index {index}: missing required field(s): {', '.join(missing)}")
                continue
            name = str(item["name"]).strip()
            if name in seen:
                errors.append(f"index {index}: duplicate name {name!r} within the bundle")
                continue
            seen.add(name)
            # Compile-validate before anything is written; these raise on bad input.
            try:
                _scope(str(item["scope_kind"]), str(item["scope_value"]))
                HxlRule(str(item["rule_source"]))
            except Exception as exc:  # noqa: BLE001 - re-raised below with position
                errors.append(f"index {index} ({name}): {exc}")
                continue
            entries.append(
                {
                    "name": name,
                    "scope_kind": str(item["scope_kind"]),
                    "scope_value": str(item["scope_value"]),
                    "rule_source": str(item["rule_source"]),
                }
            )
        if errors:
            raise ValueError("; ".join(errors))
        return entries

    def _plan(self, entries: list[dict[str, str]], on_conflict: str) -> list[dict[str, Any]]:
        """Decide create/replace/skip per entry before touching storage."""
        planned: list[dict[str, Any]] = []
        for index, payload in enumerate(entries):
            existing = self.extractors.get_by_name(payload["name"])
            if existing is None:
                planned.append(
                    {"index": index, "name": payload["name"], "action": "created", "id": None}
                    | {"_payload": payload}
                )
                continue
            if on_conflict == "fail":
                raise ImportConflictError(f"extractor name already in use: {payload['name']}")
            action = "replaced" if on_conflict == "replace" else "skipped"
            item: dict[str, Any] = {
                "index": index,
                "name": payload["name"],
                "action": action,
                "id": existing.id,
                "_payload": payload,
            }
            if action == "skipped":
                item["reason"] = "name already exists; on_conflict=skip"
            planned.append(item)
        return planned

    @staticmethod
    def _report(planned: list[dict[str, Any]], *, dry_run: bool) -> dict[str, Any]:
        items = [{k: v for k, v in item.items() if k != "_payload"} for item in planned]
        counts = Counter(item["action"] for item in items)
        return {
            "dry_run": dry_run,
            "created": counts["created"],
            "replaced": counts["replaced"],
            "skipped": counts["skipped"],
            "total": len(items),
            "items": items,
        }

    # -- Execution ------------------------------------------------------------

    def _capture(self, content_id: int) -> tuple[str, str]:
        url = self.captures.get_url(content_id)
        html = self.captures.get_html(content_id)
        if url is None or html is None:
            raise CaptureNotFound(content_id)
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
