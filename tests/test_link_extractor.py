"""Unit tests for deterministic hyperlink discovery and URL normalization."""

from __future__ import annotations

import pytest

from src.services.link_extractor import discover_links, normalize_url


class TestNormalizeUrl:
    def test_lowercases_scheme_and_host(self) -> None:
        assert normalize_url("HTTP://Example.COM/Path") == "http://example.com/Path"

    def test_drops_default_ports(self) -> None:
        assert normalize_url("http://example.com:80/a") == "http://example.com/a"
        assert normalize_url("https://example.com:443/a") == "https://example.com/a"

    def test_keeps_non_default_port(self) -> None:
        assert normalize_url("https://example.com:8443/a") == "https://example.com:8443/a"

    def test_strips_fragment_but_keeps_query(self) -> None:
        assert normalize_url("https://example.com/a?b=1#frag") == "https://example.com/a?b=1"

    def test_preserves_path_case_and_trailing_slash(self) -> None:
        assert normalize_url("https://example.com/A/") == "https://example.com/A/"
        assert normalize_url("https://example.com/A") == "https://example.com/A"

    @pytest.mark.parametrize(
        "url",
        ["mailto:a@b.com", "javascript:void(0)", "tel:+15551234", "ftp://example.com/x", ""],
    )
    def test_rejects_non_http(self, url: str) -> None:
        assert normalize_url(url) is None

    def test_rejects_missing_host(self) -> None:
        assert normalize_url("http:///nohost") is None


class TestDiscoverLinks:
    def test_resolves_relative_against_base(self) -> None:
        html = '<a href="/about">a</a><a href="team">b</a>'
        links = discover_links(html, "https://example.com/company/")
        assert links == [
            "https://example.com/about",
            "https://example.com/company/team",
        ]

    def test_absolute_links_are_kept(self) -> None:
        html = '<a href="https://other.com/x">x</a>'
        assert discover_links(html, "https://example.com/") == ["https://other.com/x"]

    def test_deduplicates_preserving_first_order(self) -> None:
        html = (
            '<a href="/b">b</a>'
            '<a href="/a">a</a>'
            '<a href="/b#frag">b again</a>'  # same after normalization
            '<a href="/a">a again</a>'
        )
        assert discover_links(html, "https://example.com/") == [
            "https://example.com/b",
            "https://example.com/a",
        ]

    @pytest.mark.parametrize(
        "href",
        ["mailto:a@b.com", "javascript:void(0)", "tel:+1555", "#top", "   ", ""],
    )
    def test_drops_non_navigable_hrefs(self, href: str) -> None:
        html = f'<a href="{href}">x</a><a href="/real">real</a>'
        assert discover_links(html, "https://example.com/") == ["https://example.com/real"]

    def test_anchors_without_href_are_ignored(self) -> None:
        html = "<a>no href</a><a href='/x'>x</a>"
        assert discover_links(html, "https://example.com/") == ["https://example.com/x"]

    def test_empty_document_yields_no_links(self) -> None:
        assert discover_links("<html><body>hi</body></html>", "https://example.com/") == []
