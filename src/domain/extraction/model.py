"""Extractor domain model: value objects and the ExtractorDefinition aggregate.

Invariants live in constructors: an ExtractorDefinition whose rule does not
compile or whose scope is malformed cannot exist.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from functools import cached_property
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .hxl import Evaluator, HxlError, Program, compile_rule


class DomainError(Exception):
    """Base class for extraction-domain rule violations."""


class InvalidUrlScope(DomainError):
    """The scope value does not satisfy its kind's invariants."""


class InvalidHxlRule(DomainError):
    """The HXL source does not compile; carries line-level detail."""


class DuplicateExtractorName(DomainError):
    """Another extractor already uses this name."""


class ScopeKind(StrEnum):
    """How a scope value is interpreted when matching capture URLs."""

    EXACT = "exact"
    DOMAIN = "domain"
    PATTERN = "pattern"


_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


@dataclass(frozen=True)
class UrlScope:
    """Where an extractor applies: an exact URL, a domain (with subdomains), or a regex."""

    kind: ScopeKind
    value: str

    def __post_init__(self) -> None:
        value = self.value.strip()
        if not value:
            raise InvalidUrlScope("scope value must not be blank")
        if self.kind is ScopeKind.EXACT:
            if not urlsplit(value).hostname:
                raise InvalidUrlScope(f"exact scope must be a URL with a hostname: {value!r}")
        elif self.kind is ScopeKind.DOMAIN:
            value = value.lower()
            if not _DOMAIN_RE.match(value):
                raise InvalidUrlScope(f"domain scope must be a bare hostname: {value!r}")
        else:
            try:
                re.compile(value)
            except re.error as exc:
                raise InvalidUrlScope(f"invalid regex for pattern scope: {exc}") from exc
        object.__setattr__(self, "value", value)

    def matches(self, url: str) -> bool:
        """Decide whether a capture URL falls inside this scope."""
        if self.kind is ScopeKind.EXACT:
            return url == self.value
        if self.kind is ScopeKind.DOMAIN:
            try:
                hostname = urlsplit(url).hostname
            except ValueError:
                return False
            if not hostname:
                return False
            hostname = hostname.lower()
            return hostname == self.value or hostname.endswith("." + self.value)
        return re.search(self.value, url) is not None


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
        )
