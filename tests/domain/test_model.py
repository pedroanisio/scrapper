"""Extraction domain model: value-object invariants and aggregate behavior."""

import pytest

from src.domain.extraction.model import (
    ExtractorDefinition,
    HxlRule,
    InvalidHxlRule,
    InvalidUrlScope,
    ScopeKind,
    UrlScope,
)

VALID_RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
OTHER_RULE = 'extract "other" { field body = $("p") | text }'


class TestUrlScopeInvariants:
    def test_blank_value_rejected(self) -> None:
        with pytest.raises(InvalidUrlScope):
            UrlScope(ScopeKind.DOMAIN, "  ")

    def test_exact_requires_url_with_hostname(self) -> None:
        with pytest.raises(InvalidUrlScope):
            UrlScope(ScopeKind.EXACT, "not-a-url")

    def test_domain_rejects_scheme_or_path(self) -> None:
        with pytest.raises(InvalidUrlScope):
            UrlScope(ScopeKind.DOMAIN, "https://example.com")
        with pytest.raises(InvalidUrlScope):
            UrlScope(ScopeKind.DOMAIN, "example.com/path")

    def test_domain_normalized_to_lowercase(self) -> None:
        assert UrlScope(ScopeKind.DOMAIN, "Example.COM").value == "example.com"

    def test_pattern_must_be_valid_regex(self) -> None:
        with pytest.raises(InvalidUrlScope, match="invalid regex"):
            UrlScope(ScopeKind.PATTERN, "[")


class TestUrlScopeMatching:
    def test_exact_matches_string_equality_only(self) -> None:
        scope = UrlScope(ScopeKind.EXACT, "https://example.com/a")
        assert scope.matches("https://example.com/a")
        assert not scope.matches("https://example.com/a?x=1")

    def test_domain_matches_host_and_subdomains(self) -> None:
        scope = UrlScope(ScopeKind.DOMAIN, "estadao.com.br")
        assert scope.matches("https://estadao.com.br/politica/x")
        assert scope.matches("https://www.estadao.com.br/")
        assert not scope.matches("https://evilestadao.com.br/")
        assert not scope.matches("https://estadao.com.br.evil.io/")

    def test_domain_matching_is_case_insensitive(self) -> None:
        assert UrlScope(ScopeKind.DOMAIN, "example.com").matches("https://EXAMPLE.com/x")

    def test_domain_does_not_match_unparseable_url(self) -> None:
        assert not UrlScope(ScopeKind.DOMAIN, "example.com").matches("::not a url::")

    def test_pattern_matches_by_regex_search(self) -> None:
        scope = UrlScope(ScopeKind.PATTERN, r"/articles/\d+")
        assert scope.matches("https://example.com/articles/42")
        assert not scope.matches("https://example.com/articles/none")


class TestHxlRule:
    def test_valid_rule_compiles_and_exposes_name(self) -> None:
        rule = HxlRule(VALID_RULE)
        assert rule.program.name == "article"

    def test_invalid_rule_is_unrepresentable(self) -> None:
        with pytest.raises(InvalidHxlRule, match="line 1"):
            HxlRule('extract "x" { field a = @self | frobnicate }')

    def test_syntax_error_is_unrepresentable(self) -> None:
        with pytest.raises(InvalidHxlRule):
            HxlRule("not hxl at all")

    def test_content_hash_is_stable_and_discriminating(self) -> None:
        assert HxlRule(VALID_RULE).content_hash == HxlRule(VALID_RULE).content_hash
        assert HxlRule(VALID_RULE).content_hash != HxlRule(OTHER_RULE).content_hash


class TestExtractorDefinition:
    def make(self, **overrides: object) -> ExtractorDefinition:
        kwargs: dict[str, object] = {
            "name": "estadao-article",
            "scope": UrlScope(ScopeKind.DOMAIN, "estadao.com.br"),
            "rule": HxlRule(VALID_RULE),
        }
        kwargs.update(overrides)
        return ExtractorDefinition.create(**kwargs)  # type: ignore[arg-type]

    def test_create_sets_defaults(self) -> None:
        definition = self.make()
        assert definition.id is None
        assert definition.enabled
        assert definition.created_at == definition.updated_at

    def test_blank_name_rejected(self) -> None:
        with pytest.raises(ValueError, match="name"):
            self.make(name="   ")

    def test_name_is_trimmed(self) -> None:
        assert self.make(name="  spaced  ").name == "spaced"

    def test_update_replaces_parts_and_bumps_updated_at(self) -> None:
        definition = self.make()
        before = definition.updated_at
        definition.update(name="renamed", rule=HxlRule(OTHER_RULE))
        assert definition.name == "renamed"
        assert definition.rule.program.name == "other"
        assert definition.updated_at >= before
        assert definition.created_at < definition.updated_at

    def test_enable_disable(self) -> None:
        definition = self.make()
        definition.disable()
        assert not definition.enabled
        definition.enable()
        assert definition.enabled

    def test_matches_delegates_to_scope(self) -> None:
        definition = self.make()
        assert definition.matches("https://www.estadao.com.br/politica/x")
        assert not definition.matches("https://example.com/")

    def test_execute_returns_outcome_with_provenance(self) -> None:
        definition = self.make()
        outcome = definition.execute("<html><h1>  A   Title </h1></html>")
        assert outcome.records == {"title": "A Title"}
        assert outcome.rule_hash == definition.rule.content_hash
        assert outcome.errors == []

    def test_execute_records_required_misses(self) -> None:
        outcome = self.make().execute("<html><p>no heading</p></html>")
        assert outcome.records == {"title": None}
        assert any("required value missing" in e for e in outcome.errors)

    def test_execute_reports_dropped_documents(self) -> None:
        rule = HxlRule(
            'extract "x" { field t = $("h1") | text keep t matches "^Never" }'
        )
        outcome = self.make(rule=rule).execute("<html><h1>Title</h1></html>")
        assert outcome.records is None
        assert outcome.dropped == 1
