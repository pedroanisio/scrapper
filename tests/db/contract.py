"""Adapter-agnostic contract tests for the extraction repository ports.

Every adapter binding (SQLite, Postgres, in-memory fakes) subclasses
ExtractorRepositoryContract and provides a `harness` fixture; the same
behavioral suite then runs against each implementation.
"""

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from src.domain.extraction.model import (
    DuplicateExtractorName,
    ExtractionResult,
    ExtractorDefinition,
    HxlRule,
    ScopeKind,
    UrlScope,
)
from src.domain.extraction.ports import ExtractionResultRepository, ExtractorRepository

RULE_A = 'extract "a" { field t = $("h1") | text }'
RULE_B = 'extract "b" { field p = $("p") | text | collapse }'


@dataclass
class RepoHarness:
    """Everything a contract run needs from an adapter binding."""

    extractors: ExtractorRepository
    results: ExtractionResultRepository
    make_scrap: Callable[[], int]
    delete_scrap: Callable[[int], None]


def make_definition(
    name: str = "estadao-article",
    *,
    kind: ScopeKind = ScopeKind.DOMAIN,
    value: str = "estadao.com.br",
    rule: str = RULE_A,
) -> ExtractorDefinition:
    return ExtractorDefinition.create(
        name=name, scope=UrlScope(kind, value), rule=HxlRule(rule)
    )


class ExtractorRepositoryContract:
    """Behavioral contract both adapters must satisfy identically."""

    # -- ExtractorRepository ------------------------------------------------

    def test_add_assigns_id_and_roundtrips(self, harness: RepoHarness) -> None:
        definition = make_definition()
        new_id = harness.extractors.add(definition)
        loaded = harness.extractors.get(new_id)
        assert loaded is not None
        assert loaded.id == new_id
        assert loaded.name == definition.name
        assert loaded.scope == definition.scope
        assert loaded.rule.source == RULE_A
        assert loaded.enabled
        assert loaded.created_at == definition.created_at
        assert loaded.updated_at == definition.updated_at

    def test_add_duplicate_name_raises(self, harness: RepoHarness) -> None:
        harness.extractors.add(make_definition("same"))
        with pytest.raises(DuplicateExtractorName):
            harness.extractors.add(make_definition("same"))

    def test_get_missing_returns_none(self, harness: RepoHarness) -> None:
        assert harness.extractors.get(999) is None

    def test_get_by_name(self, harness: RepoHarness) -> None:
        harness.extractors.add(make_definition("findme"))
        found = harness.extractors.get_by_name("findme")
        assert found is not None and found.name == "findme"
        assert harness.extractors.get_by_name("ghost") is None

    def test_list_all_ordered_by_id(self, harness: RepoHarness) -> None:
        harness.extractors.add(make_definition("one"))
        harness.extractors.add(make_definition("two"))
        assert [d.name for d in harness.extractors.list_all()] == ["one", "two"]

    def test_list_enabled_filters_disabled(self, harness: RepoHarness) -> None:
        harness.extractors.add(make_definition("on"))
        disabled = make_definition("off")
        disabled.disable()
        harness.extractors.add(disabled)
        assert [d.name for d in harness.extractors.list_enabled()] == ["on"]

    def test_update_persists_all_mutable_fields(self, harness: RepoHarness) -> None:
        definition = make_definition("before")
        definition.id = harness.extractors.add(definition)
        definition.update(
            name="after",
            scope=UrlScope(ScopeKind.PATTERN, r"/articles/\d+"),
            rule=HxlRule(RULE_B),
        )
        definition.disable()
        assert harness.extractors.update(definition)
        loaded = harness.extractors.get(definition.id)
        assert loaded is not None
        assert loaded.name == "after"
        assert loaded.scope.kind is ScopeKind.PATTERN
        assert loaded.rule.source == RULE_B
        assert not loaded.enabled
        assert loaded.updated_at == definition.updated_at

    def test_update_unknown_id_returns_false(self, harness: RepoHarness) -> None:
        definition = make_definition()
        definition.id = 12345
        assert not harness.extractors.update(definition)

    def test_update_to_duplicate_name_raises(self, harness: RepoHarness) -> None:
        harness.extractors.add(make_definition("taken"))
        definition = make_definition("mine")
        definition.id = harness.extractors.add(definition)
        definition.update(name="taken")
        with pytest.raises(DuplicateExtractorName):
            harness.extractors.update(definition)

    def test_delete(self, harness: RepoHarness) -> None:
        extractor_id = harness.extractors.add(make_definition())
        assert harness.extractors.delete(extractor_id)
        assert harness.extractors.get(extractor_id) is None
        assert not harness.extractors.delete(extractor_id)

    # -- ExtractionResultRepository ------------------------------------------

    def result(self, harness: RepoHarness) -> ExtractionResult:
        definition = make_definition()
        extractor_id = harness.extractors.add(definition)
        return ExtractionResult(
            scrap_id=harness.make_scrap(),
            extractor_id=extractor_id,
            rule_hash=definition.rule.content_hash,
            records={"title": "A", "tags": ["x", "y"], "n": 3},
            errors=[],
            dropped=0,
        )

    def test_upsert_inserts_and_roundtrips(self, harness: RepoHarness) -> None:
        result = self.result(harness)
        row_id = harness.results.upsert(result)
        loaded = harness.results.get(result.scrap_id, result.extractor_id)
        assert loaded is not None
        assert loaded.id == row_id
        assert loaded.records == {"title": "A", "tags": ["x", "y"], "n": 3}
        assert loaded.errors == []
        assert loaded.dropped == 0
        assert loaded.rule_hash == result.rule_hash
        assert loaded.created_at is not None

    def test_upsert_replaces_existing_pair(self, harness: RepoHarness) -> None:
        result = self.result(harness)
        harness.results.upsert(result)
        result.records = {"title": "B"}
        result.errors = ["t.x: required value missing"]
        result.rule_hash = "changed"
        harness.results.upsert(result)
        loaded = harness.results.get(result.scrap_id, result.extractor_id)
        assert loaded is not None
        assert loaded.records == {"title": "B"}
        assert loaded.errors == ["t.x: required value missing"]
        assert loaded.rule_hash == "changed"
        assert len(harness.results.list_for_scrap(result.scrap_id)) == 1

    def test_dropped_document_roundtrips_null_records(self, harness: RepoHarness) -> None:
        result = self.result(harness)
        result.records = None
        result.dropped = 1
        harness.results.upsert(result)
        loaded = harness.results.get(result.scrap_id, result.extractor_id)
        assert loaded is not None
        assert loaded.records is None
        assert loaded.dropped == 1

    def test_get_missing_result_returns_none(self, harness: RepoHarness) -> None:
        assert harness.results.get(999, 999) is None

    def test_list_for_scrap_returns_all_extractor_outputs(self, harness: RepoHarness) -> None:
        scrap_id = harness.make_scrap()
        first = harness.extractors.add(make_definition("first"))
        second = harness.extractors.add(make_definition("second"))
        for extractor_id in (first, second):
            harness.results.upsert(
                ExtractionResult(
                    scrap_id=scrap_id,
                    extractor_id=extractor_id,
                    rule_hash="h",
                    records={},
                    errors=[],
                    dropped=0,
                )
            )
        loaded = harness.results.list_for_scrap(scrap_id)
        assert sorted(r.extractor_id for r in loaded) == sorted([first, second])

    def test_deleting_extractor_cascades_its_results(self, harness: RepoHarness) -> None:
        result = self.result(harness)
        harness.results.upsert(result)
        harness.extractors.delete(result.extractor_id)
        assert harness.results.get(result.scrap_id, result.extractor_id) is None

    def test_deleting_scrap_cascades_its_results(self, harness: RepoHarness) -> None:
        result = self.result(harness)
        harness.results.upsert(result)
        harness.delete_scrap(result.scrap_id)
        assert harness.results.get(result.scrap_id, result.extractor_id) is None
