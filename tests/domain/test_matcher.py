"""ExtractorMatcher: which extractors run for a given URL."""

from src.domain.extraction.matcher import ExtractorMatcher
from src.domain.extraction.model import ExtractorDefinition, HxlRule, ScopeKind, UrlScope

RULE = HxlRule('extract "r" { field t = $("h1") | text }')


def definition(
    name: str, kind: ScopeKind, value: str, *, enabled: bool = True
) -> ExtractorDefinition:
    d = ExtractorDefinition.create(name=name, scope=UrlScope(kind, value), rule=RULE)
    if not enabled:
        d.disable()
    return d


class TestExtractorMatcher:
    matcher = ExtractorMatcher()

    def test_returns_all_matching_enabled_definitions(self) -> None:
        exact = definition("exact", ScopeKind.EXACT, "https://estadao.com.br/politica/x")
        domain = definition("domain", ScopeKind.DOMAIN, "estadao.com.br")
        pattern = definition("pattern", ScopeKind.PATTERN, r"/politica/")
        other = definition("other", ScopeKind.DOMAIN, "example.com")
        got = self.matcher.select(
            "https://estadao.com.br/politica/x", [exact, domain, pattern, other]
        )
        assert [d.name for d in got] == ["exact", "domain", "pattern"]

    def test_disabled_definitions_never_match(self) -> None:
        disabled = definition("off", ScopeKind.DOMAIN, "example.com", enabled=False)
        assert self.matcher.select("https://example.com/", [disabled]) == []

    def test_no_match_returns_empty(self) -> None:
        domain = definition("domain", ScopeKind.DOMAIN, "example.com")
        assert self.matcher.select("https://elsewhere.org/", [domain]) == []
