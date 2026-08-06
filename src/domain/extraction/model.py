"""Extractor domain model: value objects and the ExtractorDefinition aggregate.

Invariants live in constructors: an ExtractorDefinition whose rule does not
compile or whose scope is malformed cannot exist.

UrlScope/ScopeKind live in the shared src.domain.scoping kernel (any
per-URL/domain configuration reuses them) and are re-exported here.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from typing import Any

from bs4 import BeautifulSoup

from ..scoping import InvalidUrlScope, ScopeKind, UrlScope
from .hxl import Evaluator, HxlError, Program, compile_rule
from .hxl import report as coverage_report_for

__all__ = [
    "DomainError",
    "DuplicateExtractorName",
    "ExtractionOutcome",
    "ExtractionResult",
    "ExtractorDefinition",
    "HxlRule",
    "InvalidHxlRule",
    "InvalidUrlScope",
    "ScopeKind",
    "UrlScope",
]


class DomainError(Exception):
    """Base class for extraction-domain rule violations."""


class InvalidHxlRule(DomainError):
    """The HXL source does not compile; carries line-level detail."""


class DuplicateExtractorName(DomainError):
    """Another extractor already uses this name."""


@dataclass(frozen=True)
class HxlRule:
    """HXL source text that is guaranteed to compile."""

    source: str

    def __post_init__(self) -> None:
        try:
            compile_rule(self.source)
        except HxlError as exc:
            raise InvalidHxlRule(str(exc)) from exc

    @cached_property
    def program(self) -> Program:
        """The compiled program (compilation cannot fail past construction)."""
        return compile_rule(self.source)

    @property
    def content_hash(self) -> str:
        """Stable fingerprint of the source, stored with every result for provenance."""
        return hashlib.sha256(self.source.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ExtractionOutcome:
    """What one extractor produced from one capture's HTML."""

    records: dict[str, Any] | None
    errors: list[str]
    dropped: int
    rule_hash: str
    coverage_report: str


@dataclass
class ExtractionResult:
    """A persisted ExtractionOutcome tied to a (scrap, extractor) pair."""

    scrap_id: int
    extractor_id: int
    rule_hash: str
    records: dict[str, Any] | None
    errors: list[str]
    dropped: int
    id: int | None = None
    created_at: datetime | None = None


@dataclass
class ExtractorDefinition:
    """Aggregate root: a named, scoped, compile-validated HXL extractor."""

    name: str
    scope: UrlScope
    rule: HxlRule
    enabled: bool = True
    id: int | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("extractor name must not be blank")

    @classmethod
    def create(cls, *, name: str, scope: UrlScope, rule: HxlRule) -> ExtractorDefinition:
        """Build a new, enabled definition with identical created/updated timestamps."""
        now = datetime.now(UTC)
        return cls(name=name, scope=scope, rule=rule, created_at=now, updated_at=now)

    def update(
        self,
        *,
        name: str | None = None,
        scope: UrlScope | None = None,
        rule: HxlRule | None = None,
    ) -> None:
        """Replace parts of the definition in place (decision dec-3) and bump updated_at."""
        if name is not None:
            name = name.strip()
            if not name:
                raise ValueError("extractor name must not be blank")
            self.name = name
        if scope is not None:
            self.scope = scope
        if rule is not None:
            self.rule = rule
        self.updated_at = datetime.now(UTC)

    def enable(self) -> None:
        self.enabled = True
        self.updated_at = datetime.now(UTC)

    def disable(self) -> None:
        self.enabled = False
        self.updated_at = datetime.now(UTC)

    def matches(self, url: str) -> bool:
        """Whether this extractor applies to a capture URL."""
        return self.scope.matches(url)

    def execute(self, html: str) -> ExtractionOutcome:
        """Run the rule against capture HTML; pure computation, nothing persisted."""
        evaluator = Evaluator(self.rule.program, BeautifulSoup(html, "lxml"))
        records = evaluator.run()
        return ExtractionOutcome(
            records=records,
            errors=list(evaluator.diag.errors),
            dropped=evaluator.diag.dropped,
            rule_hash=self.rule.content_hash,
            coverage_report=coverage_report_for(evaluator.diag),
        )
