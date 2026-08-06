"""Persistence ports for the extraction context.

Adapters live in src/db; the domain owns only these Protocols
(decision dec-6: the legacy IDatabase is deliberately not widened).
"""

from __future__ import annotations

from typing import Protocol

from .model import ExtractionResult, ExtractorDefinition


class ExtractorRepository(Protocol):  # pragma: no cover - structural typing contract
    """Store and retrieve ExtractorDefinition aggregates."""

    def add(self, definition: ExtractorDefinition) -> int:
        """Persist a new definition and return its id; raise DuplicateExtractorName."""
        ...

    def get(self, extractor_id: int) -> ExtractorDefinition | None: ...

    def get_by_name(self, name: str) -> ExtractorDefinition | None: ...

    def list_all(self) -> list[ExtractorDefinition]: ...

    def list_enabled(self) -> list[ExtractorDefinition]: ...

    def update(self, definition: ExtractorDefinition) -> bool:
        """Persist changed fields of an existing definition; False when id is unknown."""
        ...

    def delete(self, extractor_id: int) -> bool: ...


class ExtractionResultRepository(Protocol):  # pragma: no cover - structural typing contract
    """Store extraction outcomes keyed by (scrap_id, extractor_id)."""

    def upsert(self, result: ExtractionResult) -> int:
        """Insert or replace the result for the pair; return the row id."""
        ...

    def get(self, scrap_id: int, extractor_id: int) -> ExtractionResult | None: ...

    def list_for_scrap(self, scrap_id: int) -> list[ExtractionResult]: ...
