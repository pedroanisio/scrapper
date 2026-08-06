"""Shared scoping foundation: any URL/domain-scoped configuration resolves the same way."""

from dataclasses import dataclass

from src.domain.scoping import ScopedSelector, ScopeKind, UrlScope


@dataclass
class ScopedThing:
    """Any configuration object carrying a scope participates in resolution."""

    name: str
    scope: UrlScope
    enabled: bool = True


class TestScopedSelector:
    selector: ScopedSelector[ScopedThing] = ScopedSelector()

    def test_selects_every_enabled_matching_item(self) -> None:
        items = [
            ScopedThing("exact", UrlScope(ScopeKind.EXACT, "https://e.com/a")),
            ScopedThing("domain", UrlScope(ScopeKind.DOMAIN, "e.com")),
            ScopedThing("pattern", UrlScope(ScopeKind.PATTERN, r"/a$")),
            ScopedThing("other", UrlScope(ScopeKind.DOMAIN, "else.org")),
            ScopedThing("off", UrlScope(ScopeKind.DOMAIN, "e.com"), enabled=False),
        ]
        got = self.selector.select("https://e.com/a", items)
        assert [t.name for t in got] == ["exact", "domain", "pattern"]

    def test_generic_over_any_scoped_type(self) -> None:
        @dataclass
        class DomainSettings:
            scope: UrlScope
            enabled: bool
            timeout: int

        settings = DomainSettings(UrlScope(ScopeKind.DOMAIN, "slow.site"), True, 90)
        selector: ScopedSelector[DomainSettings] = ScopedSelector()
        assert selector.select("https://www.slow.site/x", [settings]) == [settings]
        assert selector.select("https://fast.site/", [settings]) == []


def test_urlscope_importable_from_scoping_and_extraction() -> None:
    # The extraction context re-exports the shared value objects for compatibility.
    from src.domain.extraction.model import ScopeKind as ExtractionScopeKind
    from src.domain.extraction.model import UrlScope as ExtractionUrlScope

    assert ExtractionUrlScope is UrlScope
    assert ExtractionScopeKind is ScopeKind
