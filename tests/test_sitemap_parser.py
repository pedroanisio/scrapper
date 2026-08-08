"""Unit tests for the pure, network-free sitemap XML parser."""

from __future__ import annotations

import pytest

from src.domain.sitemap import SitemapDocumentKind
from src.services.sitemap_parser import InvalidSitemap, parse_sitemap

NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def test_parse_sitemap_index_returns_child_document_locations() -> None:
    parsed = parse_sitemap(
        f"""
        <sitemapindex xmlns="{NS}">
          <sitemap><loc> https://example.com/news.xml </loc></sitemap>
          <sitemap><loc>https://example.com/pages.xml.gz</loc></sitemap>
        </sitemapindex>
        """.encode(),
        max_entries=10,
    )

    assert parsed.kind is SitemapDocumentKind.SITEMAP_INDEX
    assert parsed.locations == (
        "https://example.com/news.xml",
        "https://example.com/pages.xml.gz",
    )
    assert parsed.total_locations == 2
    assert parsed.truncated is False


def test_parse_urlset_returns_page_locations() -> None:
    parsed = parse_sitemap(
        f"""
        <urlset xmlns="{NS}">
          <url><loc>https://example.com/a</loc><lastmod>2026-08-01</lastmod></url>
          <url><loc>https://example.com/b</loc></url>
        </urlset>
        """.encode(),
        max_entries=10,
    )

    assert parsed.kind is SitemapDocumentKind.URL_SET
    assert parsed.locations == ("https://example.com/a", "https://example.com/b")


def test_parse_sitemap_accepts_legacy_documents_without_a_namespace() -> None:
    parsed = parse_sitemap(
        b"<urlset><url><loc>https://example.com/a</loc></url></urlset>",
        max_entries=10,
    )

    assert parsed.kind is SitemapDocumentKind.URL_SET


def test_parse_sitemap_rejects_unknown_root_or_namespace() -> None:
    with pytest.raises(InvalidSitemap, match="root"):
        parse_sitemap(b"<rss><channel /></rss>", max_entries=10)
    with pytest.raises(InvalidSitemap, match="namespace"):
        parse_sitemap(
            b'<urlset xmlns="https://example.com/not-sitemaps"><url /></urlset>',
            max_entries=10,
        )


def test_parse_sitemap_rejects_doctype_and_malformed_xml() -> None:
    with pytest.raises(InvalidSitemap, match="DOCTYPE"):
        parse_sitemap(
            b'<!DOCTYPE urlset [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b"<urlset><url><loc>&xxe;</loc></url></urlset>",
            max_entries=10,
        )
    with pytest.raises(InvalidSitemap, match="XML"):
        parse_sitemap(b"<urlset>", max_entries=10)


def test_parse_sitemap_applies_entry_budget_without_hiding_total() -> None:
    parsed = parse_sitemap(
        b"<urlset>"
        b"<url><loc>https://example.com/a</loc></url>"
        b"<url><loc>https://example.com/b</loc></url>"
        b"<url><loc>https://example.com/c</loc></url>"
        b"</urlset>",
        max_entries=2,
    )

    assert parsed.locations == ("https://example.com/a", "https://example.com/b")
    assert parsed.total_locations == 3
    assert parsed.truncated is True


def test_parse_sitemap_rejects_invalid_entry_budget() -> None:
    with pytest.raises(ValueError, match="max_entries"):
        parse_sitemap(b"<urlset />", max_entries=0)
