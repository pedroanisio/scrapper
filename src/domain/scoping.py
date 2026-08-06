"""Shared kernel: URL/domain/pattern scoping for per-site configuration.

UrlScope and ScopedSelector are the foundation for attaching ANY custom
configuration to an exact URL, a domain (subdomains included), or a URL
regex. HXL extractors are the first consumer; future scoped configuration
types (capture settings, network policies, rate limits) reuse the same
value object and resolution policy instead of reinventing matching.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit


class InvalidUrlScope(ValueError):
    """The scope value does not satisfy its kind's invariants."""


class ScopeKind(StrEnum):
    """How a scope value is interpreted when matching URLs."""

    EXACT = "exact"
    DOMAIN = "domain"
    PATTERN = "pattern"


_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


@dataclass(frozen=True)
class UrlScope:
    """Where a configuration applies: an exact URL, a domain, or a regex."""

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
        """Decide whether a URL falls inside this scope."""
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


class Scoped(Protocol):
    """Anything that carries a UrlScope and can be switched off."""

    scope: UrlScope
    enabled: bool


class ScopedSelector[T: Scoped]:
    """Resolution policy: ALL enabled items whose scope matches, in given order."""

    def select(self, url: str, items: list[T]) -> list[T]:
        """Return every enabled item whose scope matches the URL."""
        return [item for item in items if item.enabled and item.scope.matches(url)]
