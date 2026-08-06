"""Domain service: decide which extractors run for a capture URL."""

from __future__ import annotations

from ..scoping import ScopedSelector
from .model import ExtractorDefinition


class ExtractorMatcher:
    """Policy (decision dec-1): ALL enabled matching extractors run, in given order.

    Thin alias over the shared ScopedSelector so extractors resolve exactly
    like every other URL/domain-scoped configuration.
    """

    _selector: ScopedSelector[ExtractorDefinition] = ScopedSelector()

    def select(
        self, url: str, definitions: list[ExtractorDefinition]
    ) -> list[ExtractorDefinition]:
        """Return every enabled definition whose scope matches the URL."""
        return self._selector.select(url, definitions)
