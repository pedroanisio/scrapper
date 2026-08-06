"""Domain service: decide which extractors run for a capture URL."""
from __future__ import annotations

from .model import ExtractorDefinition


class ExtractorMatcher:
    """Policy (decision dec-1): ALL enabled matching extractors run, in given order."""

    def select(
        self, url: str, definitions: list[ExtractorDefinition]
    ) -> list[ExtractorDefinition]:
        """Return every enabled definition whose scope matches the URL."""
        return [d for d in definitions if d.enabled and d.matches(url)]
