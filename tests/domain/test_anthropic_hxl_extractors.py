"""Contract tests for the portable Anthropic HXL extractor bundle."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.api.extractor_schemas import ExtractorBundle
from src.domain.extraction.hxl import compile_rule, extract
from src.domain.scoping import ScopeKind, UrlScope

ROOT = Path(__file__).parents[2]
EXTRACTOR_DIR = ROOT / "extractors" / "anthropic"
BUNDLE_PATH = EXTRACTOR_DIR / "bundle.json"

EXPECTED_FILES = {
    "anthropic.dated-blog": "dated-blog.hxl",
    "anthropic.documentation": "documentation.hxl",
    "anthropic.editorial-detail": "editorial-detail.hxl",
    "anthropic.help-article": "help-article.hxl",
    "anthropic.host-root": "host-root.hxl",
    "anthropic.landing-index": "landing-index.hxl",
    "anthropic.legal-archive": "legal-archive.hxl",
    "anthropic.pdf-shell": "pdf-document.hxl",
}

ROUTING_CASES = [
    ("https://www.anthropic.com/news/claude-opus-5", "anthropic.editorial-detail"),
    ("http://anthropic.com/research/measuring-model-persuasiveness", "anthropic.editorial-detail"),
    ("https://www.anthropic.com/legal", "anthropic.landing-index"),
    ("https://anthropic.com/engineering?ref=nav", "anthropic.landing-index"),
    (
        "https://assets.anthropic.com/m/12f214ef/original/system-card.pdf",
        "anthropic.pdf-shell",
    ),
    ("https://www-cdn.anthropic.com/files/a/report.pdf?download=1", "anthropic.pdf-shell"),
    (
        "https://docs.anthropic.com/en/api/claude-on-amazon-bedrock",
        "anthropic.documentation",
    ),
    (
        "https://support.anthropic.com/en/articles/10949351-getting-started",
        "anthropic.help-article",
    ),
    (
        "https://privacy.anthropic.com/en/articles/12345678-data-retention",
        "anthropic.help-article",
    ),
    ("https://support.anthropic.com/", "anthropic.host-root"),
    (
        "https://www.anthropic.com/legal/archive/11fe4f75-2d4d-4a31-8621-126a6743f33a",
        "anthropic.legal-archive",
    ),
    (
        "https://alignment.anthropic.com/2025/automated-auditing/",
        "anthropic.dated-blog",
    ),
]

SAMPLES: dict[str, tuple[str, dict[str, Any]]] = {
    "anthropic.editorial-detail": (
        """
        <html><head>
          <link rel="canonical" href="https://www.anthropic.com/news/a-story">
          <meta name="description" content="A concise standfirst.">
          <meta property="og:image" content="https://cdn.example/hero.jpg">
        </head><body><main><article>
          <div class="PostDetail-module__subjects">Research</div>
          <h1>A research story</h1><div class="published-date">May 14, 2026</div>
          <div class="Body-module__body">
            <h2>Finding</h2><p>First result.</p><p>Second result.</p>
          </div>
        </article></main></body></html>
        """,
        {
            "title": "A research story",
            "section": "Research",
            "published": "May 14, 2026",
            "body": "First result.\n\nSecond result.",
        },
    ),
    "anthropic.landing-index": (
        """
        <html><head><link rel="canonical" href="https://www.anthropic.com/news"></head>
        <body><main><h1>Newsroom</h1><p>Latest company news.</p><section>
          <a href="/news/a-story"><h2>A story</h2><p>Its summary.</p><time>May 14, 2026</time></a>
        </section></main></body></html>
        """,
        {
            "title": "Newsroom",
            "links": [
                {
                    "title": "A story Its summary. May 14, 2026",
                    "url": "https://www.anthropic.com/news/a-story",
                    "date": "May 14, 2026",
                }
            ],
        },
    ),
    "anthropic.pdf-shell": (
        """
        <html><head><link rel="stylesheet" href="chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/pdf_embedder.css"></head><body></body></html>
        """,
        {"capture_kind": "pdf_embedder", "content": None},
    ),
    "anthropic.documentation": (
        """
        <html><head>
          <link rel="canonical" href="https://platform.claude.com/docs/en/api/example">
          <meta name="description" content="Build with Claude.">
        </head><body><main><article id="content-container">
          <h1>Use the API</h1><h2>Install</h2><p>Install the SDK.</p><p>Send a request.</p>
        </article></main></body></html>
        """,
        {"title": "Use the API", "body": "Install the SDK.\n\nSend a request."},
    ),
    "anthropic.help-article": (
        """
        <html><head><link rel="canonical" href="https://support.claude.com/en/articles/42-help"></head>
        <body><main><header><h1>Using the analysis tool</h1><time>Updated yesterday</time></header>
          <article class="DocsArticleBody_body"><h2>Start</h2><p>Open a chat.</p></article>
        </main></body></html>
        """,
        {
            "title": "Using the analysis tool",
            "updated": "Updated yesterday",
            "body": "Open a chat.",
        },
    ),
    "anthropic.host-root": (
        """
        <html><head><link rel="canonical" href="https://support.claude.com/en"></head>
        <body><main><h1>Advice and answers</h1><section>
          <a href="/en/collections/1"><h2>Claude</h2><p>Learn about Claude.</p></a>
        </section></main></body></html>
        """,
        {
            "title": "Advice and answers",
            "collections": [
                {
                    "title": "Claude Learn about Claude.",
                    "url": "https://support.claude.com/en/collections/1",
                    "summary": "Learn about Claude.",
                }
            ],
        },
    ),
    "anthropic.legal-archive": (
        """
        <html><head>
          <link rel="canonical" href="https://www.anthropic.com/legal/archive/11fe4f75-2d4d-4a31-8621-126a6743f33a">
          <meta name="description" content="Archived policy.">
        </head><body><main><article class="LegalPageDetail__legal-page">
          <h1>Acceptable Use Policy</h1><span class="effective-date">Effective July 8, 2023</span>
          <div class="LegalPageDetail__archive">This is an archived version.</div>
          <div class="Body-module__body"><h2>Rules</h2><p>Use services safely.</p></div>
        </article></main></body></html>
        """,
        {
            "title": "Acceptable Use Policy",
            "effective": "Effective July 8, 2023",
            "archive_status": "This is an archived version.",
            "body": "Use services safely.",
        },
    ),
    "anthropic.dated-blog": (
        """
        <html><body>
          <d-front-matter><script type="text/json">
            {"authors":["Alignment Science"]}
          </script></d-front-matter>
          <d-title class="real-title"><h1>Automated auditing</h1></d-title>
          <d-byline><span class="authors">Alignment Science</span></d-byline>
          <d-article>
            <h2>Method</h2><p>We tested automated audits.</p><p>They found issues.</p>
          </d-article>
        </body></html>
        """,
        {
            "title": "Automated auditing",
            "authors": "Alignment Science",
            "body": "We tested automated audits.\n\nThey found issues.",
        },
    ),
}


def load_bundle() -> ExtractorBundle:
    return ExtractorBundle.model_validate(json.loads(BUNDLE_PATH.read_text(encoding="utf-8")))


def test_bundle_is_importable_and_hxl_files_are_its_source_of_truth() -> None:
    bundle = load_bundle()

    assert bundle.format == "scrapper.extractors/v1"
    assert {entry.name for entry in bundle.extractors} == set(EXPECTED_FILES)
    for entry in bundle.extractors:
        source = (EXTRACTOR_DIR / EXPECTED_FILES[entry.name]).read_text(encoding="utf-8")
        assert entry.scope_kind == "pattern"
        assert entry.rule_source == source
        assert compile_rule(source).name == entry.name


@pytest.mark.parametrize(("url", "expected_name"), ROUTING_CASES)
def test_each_supported_url_matches_exactly_one_extractor(url: str, expected_name: str) -> None:
    bundle = load_bundle()

    matches = [
        entry.name
        for entry in bundle.extractors
        if UrlScope(ScopeKind(entry.scope_kind), entry.scope_value).matches(url)
    ]

    assert matches == [expected_name]


def test_unmodelled_subdomain_route_is_not_claimed() -> None:
    bundle = load_bundle()
    url = "https://trust.anthropic.com/subprocessors"

    assert not any(
        UrlScope(ScopeKind(entry.scope_kind), entry.scope_value).matches(url)
        for entry in bundle.extractors
    )


@pytest.mark.parametrize(("name", "sample"), SAMPLES.items())
def test_each_hxl_rule_extracts_its_representative_content(
    name: str, sample: tuple[str, dict[str, Any]]
) -> None:
    html, expected = sample
    entry = next(entry for entry in load_bundle().extractors if entry.name == name)

    record, diagnostics = extract(entry.rule_source, html)

    assert diagnostics.errors == []
    assert record is not None
    for field, value in expected.items():
        assert record[field] == value


@pytest.mark.parametrize("name", ["anthropic.documentation", "anthropic.help-article"])
def test_error_pages_are_rejected(name: str) -> None:
    entry = next(entry for entry in load_bundle().extractors if entry.name == name)
    html = "<html><body><main><h1>Page Not Found</h1><p>Try another page.</p></main></body></html>"

    record, diagnostics = extract(entry.rule_source, html)

    assert record is None
    assert diagnostics.dropped == 1
