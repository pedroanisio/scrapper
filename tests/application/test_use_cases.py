"""ExtractionService use cases over in-memory fakes of the ports."""

import pytest

from src.application.extraction.use_cases import (
    CaptureNotFound,
    ExtractionService,
    ExtractorNotFound,
)
from src.domain.extraction.model import (
    DuplicateExtractorName,
    ExtractionResult,
    ExtractorDefinition,
    InvalidHxlRule,
    InvalidUrlScope,
)

RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
OTHER_RULE = 'extract "other" { field body = $("p") | text | collapse }'
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"


class FakeExtractorRepository:
    def __init__(self) -> None:
        self.rows: dict[int, ExtractorDefinition] = {}
        self.next_id = 1

    def add(self, definition: ExtractorDefinition) -> int:
        if any(d.name == definition.name for d in self.rows.values()):
            raise DuplicateExtractorName(definition.name)
        definition_id = self.next_id
        self.next_id += 1
        definition.id = definition_id
        self.rows[definition_id] = definition
        return definition_id

    def get(self, extractor_id: int) -> ExtractorDefinition | None:
        return self.rows.get(extractor_id)

    def get_by_name(self, name: str) -> ExtractorDefinition | None:
        return next((d for d in self.rows.values() if d.name == name), None)

    def list_all(self) -> list[ExtractorDefinition]:
        return [self.rows[k] for k in sorted(self.rows)]

    def list_enabled(self) -> list[ExtractorDefinition]:
        return [d for d in self.list_all() if d.enabled]

    def update(self, definition: ExtractorDefinition) -> bool:
        assert definition.id is not None
        if definition.id not in self.rows:
            return False
        clash = self.get_by_name(definition.name)
        if clash is not None and clash.id != definition.id:
            raise DuplicateExtractorName(definition.name)
        self.rows[definition.id] = definition
        return True

    def delete(self, extractor_id: int) -> bool:
        return self.rows.pop(extractor_id, None) is not None


class FakeResultRepository:
    def __init__(self) -> None:
        self.rows: dict[tuple[int, int], ExtractionResult] = {}

    def upsert(self, result: ExtractionResult) -> int:
        result.id = len(self.rows) + 1
        self.rows[(result.scrap_id, result.extractor_id)] = result
        return result.id

    def get(self, scrap_id: int, extractor_id: int) -> ExtractionResult | None:
        return self.rows.get((scrap_id, extractor_id))

    def list_for_scrap(self, scrap_id: int) -> list[ExtractionResult]:
        return [r for (sid, _), r in sorted(self.rows.items()) if sid == scrap_id]


class FakeCaptureReader:
    def __init__(self) -> None:
        self.pages: dict[int, tuple[str, str]] = {1: ("https://estadao.com.br/x", HTML)}

    def get_url(self, content_id: int) -> str | None:
        row = self.pages.get(content_id)
        return row[0] if row else None

    def get_html(self, content_id: int) -> str | None:
        row = self.pages.get(content_id)
        return row[1] if row else None


@pytest.fixture
def service() -> ExtractionService:
    return ExtractionService(
        extractors=FakeExtractorRepository(),
        results=FakeResultRepository(),
        captures=FakeCaptureReader(),
    )


class TestCrudUseCases:
    def test_create_returns_persisted_definition(self, service: ExtractionService) -> None:
        definition = service.create_extractor(
            name="estadao", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        assert definition.id == 1
        assert service.get_extractor(1).name == "estadao"

    def test_create_propagates_domain_validation(self, service: ExtractionService) -> None:
        with pytest.raises(InvalidHxlRule):
            service.create_extractor(
                name="bad", scope_kind="domain", scope_value="e.com", rule_source="nope"
            )
        with pytest.raises(InvalidUrlScope):
            service.create_extractor(
                name="bad", scope_kind="pattern", scope_value="[", rule_source=RULE
            )
        with pytest.raises(ValueError, match="scope kind"):
            service.create_extractor(
                name="bad", scope_kind="galaxy", scope_value="e.com", rule_source=RULE
            )

    def test_create_duplicate_name_propagates(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="same", scope_kind="domain", scope_value="e.com", rule_source=RULE
        )
        with pytest.raises(DuplicateExtractorName):
            service.create_extractor(
                name="same", scope_kind="domain", scope_value="e.com", rule_source=RULE
            )

    def test_get_missing_raises(self, service: ExtractionService) -> None:
        with pytest.raises(ExtractorNotFound):
            service.get_extractor(404)

    def test_list(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="one", scope_kind="domain", scope_value="e.com", rule_source=RULE
        )
        assert [d.name for d in service.list_extractors()] == ["one"]

    def test_update_fields_selectively(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="before", scope_kind="domain", scope_value="e.com", rule_source=RULE
        )
        updated = service.update_extractor(1, name="after", rule_source=OTHER_RULE, enabled=False)
        assert updated.name == "after"
        assert updated.rule.program.name == "other"
        assert not updated.enabled
        assert updated.scope.value == "e.com"

    def test_update_missing_raises(self, service: ExtractionService) -> None:
        with pytest.raises(ExtractorNotFound):
            service.update_extractor(404, name="x")

    def test_delete(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="gone", scope_kind="domain", scope_value="e.com", rule_source=RULE
        )
        service.delete_extractor(1)
        with pytest.raises(ExtractorNotFound):
            service.delete_extractor(1)


class TestDryRun:
    def test_dry_run_returns_outcome_without_persisting(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="e", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        outcome = service.test_extractor(1, content_id=1)
        assert outcome.records == {"title": "A Title"}
        assert "field coverage" in outcome.coverage_report
        assert service.results.list_for_scrap(1) == []  # type: ignore[attr-defined]

    def test_dry_run_missing_capture_raises(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="e", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        with pytest.raises(CaptureNotFound):
            service.test_extractor(1, content_id=999)

    def test_dry_run_missing_extractor_raises(self, service: ExtractionService) -> None:
        with pytest.raises(ExtractorNotFound):
            service.test_extractor(404, content_id=1)


class TestListMatchingExtractors:
    def test_returns_enabled_extractors_whose_scope_matches_url(
        self, service: ExtractionService
    ) -> None:
        service.create_extractor(
            name="live-match", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        service.create_extractor(
            name="other-site", scope_kind="domain", scope_value="else.org", rule_source=OTHER_RULE
        )

        matching = service.list_matching_extractors("https://estadao.com.br/x")

        assert [d.name for d in matching] == ["live-match"]

    def test_disabled_extractors_never_match(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="off", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        service.update_extractor(1, enabled=False)

        assert service.list_matching_extractors("https://estadao.com.br/x") == []


class TestRunForCapture:
    def test_runs_all_matching_and_persists_results(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="match-domain",
            scope_kind="domain",
            scope_value="estadao.com.br",
            rule_source=RULE,
        )
        service.create_extractor(
            name="match-pattern", scope_kind="pattern", scope_value="/x$", rule_source=OTHER_RULE
        )
        service.create_extractor(
            name="no-match", scope_kind="domain", scope_value="else.org", rule_source=RULE
        )
        stored = service.run_extractors_for_capture(1)
        assert [r.extractor_id for r in stored] == [1, 2]
        assert stored[0].records == {"title": "A Title"}
        assert stored[1].records == {"body": "Body"}
        assert stored[0].rule_hash
        assert service.list_results_for_capture(1)[0].records == {"title": "A Title"}

    def test_disabled_extractors_do_not_run(self, service: ExtractionService) -> None:
        service.create_extractor(
            name="off", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        service.update_extractor(1, enabled=False)
        assert service.run_extractors_for_capture(1) == []

    def test_missing_capture_raises(self, service: ExtractionService) -> None:
        with pytest.raises(CaptureNotFound):
            service.run_extractors_for_capture(999)

    def test_one_broken_extractor_does_not_block_others(
        self, service: ExtractionService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service.create_extractor(
            name="boom", scope_kind="domain", scope_value="estadao.com.br", rule_source=RULE
        )
        service.create_extractor(
            name="fine", scope_kind="domain", scope_value="estadao.com.br", rule_source=OTHER_RULE
        )

        original = ExtractorDefinition.execute

        def explode(self: ExtractorDefinition, html: str) -> object:
            if self.name == "boom":
                raise RuntimeError("evaluator blew up")
            return original(self, html)

        monkeypatch.setattr(ExtractorDefinition, "execute", explode)
        stored = service.run_extractors_for_capture(1)
        assert [r.extractor_id for r in stored] == [2]


class TestNotFoundDiagnostics:
    """A missing id must say WHAT was missing, not just echo the number.

    Regression guard: these exceptions previously carried `str(id)` as their
    entire message, so the MCP boundary — which has no context prefix of its
    own — surfaced `Error executing tool dry_run_extractor: 1`, which names
    neither the entity nor the operation. Asserting the type alone (as the
    CRUD tests above do) cannot catch that, so the message is pinned here.
    """

    def test_missing_extractor_message_names_entity_and_id(
        self, service: ExtractionService
    ) -> None:
        with pytest.raises(ExtractorNotFound) as caught:
            service.get_extractor(7)
        assert str(caught.value) == "extractor 7 not found"

    def test_missing_capture_message_names_entity_and_id(self, service: ExtractionService) -> None:
        with pytest.raises(CaptureNotFound) as caught:
            service.test_extractor(
                service.create_extractor(
                    name="e", scope_kind="domain", scope_value="e.com", rule_source=RULE
                ).id
                or 0,
                content_id=99,
            )
        assert str(caught.value) == "capture 99 not found"

    def test_update_missing_extractor_message(self, service: ExtractionService) -> None:
        with pytest.raises(ExtractorNotFound) as caught:
            service.update_extractor(404, name="x")
        assert str(caught.value) == "extractor 404 not found"

    def test_message_is_not_a_bare_number(self, service: ExtractionService) -> None:
        """The exact failure mode observed at the MCP boundary."""
        with pytest.raises(ExtractorNotFound) as caught:
            service.get_extractor(1)
        assert str(caught.value).strip() != "1"
