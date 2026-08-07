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


class TestCanonicalizeQuery:
    def test_strips_utm_parameters(self) -> None:
        url = "https://example.com/p?utm_source=news&utm_medium=email&utm_campaign=fall"
        assert normalize_url(url) == "https://example.com/p"

    def test_strips_any_utm_prefixed_key(self) -> None:
        assert normalize_url("https://example.com/p?utm_anything=x") == "https://example.com/p"

    def test_strips_known_click_ids(self) -> None:
        for key in ("gclid", "fbclid", "msclkid", "mc_cid", "igshid", "yclid"):
            assert normalize_url(f"https://example.com/p?{key}=abc123") == "https://example.com/p"

    def test_tracking_param_match_is_case_insensitive(self) -> None:
        assert (
            normalize_url("https://example.com/p?UTM_Source=x&FBCLID=y") == "https://example.com/p"
        )

    def test_keeps_meaningful_params(self) -> None:
        assert normalize_url("https://example.com/p?id=5") == "https://example.com/p?id=5"

    def test_drops_only_tracking_and_keeps_the_rest(self) -> None:
        url = "https://example.com/p?id=5&utm_source=news&page=2"
        assert normalize_url(url) == "https://example.com/p?id=5&page=2"

    def test_sorts_remaining_query_keys(self) -> None:
        # Order-independent so ?b=2&a=1 and ?a=1&b=2 dedupe to one key.
        assert normalize_url("https://example.com/p?b=2&a=1") == "https://example.com/p?a=1&b=2"
        assert normalize_url("https://example.com/p?a=1&b=2") == "https://example.com/p?a=1&b=2"

    def test_empty_query_after_stripping_drops_the_question_mark(self) -> None:
        assert normalize_url("https://example.com/p?utm_source=x") == "https://example.com/p"

    def test_preserves_repeated_meaningful_keys(self) -> None:
        assert normalize_url("https://example.com/p?t=b&t=a") == "https://example.com/p?t=a&t=b"

    def test_blank_valued_meaningful_param_is_kept(self) -> None:
        assert normalize_url("https://example.com/p?flag=") == "https://example.com/p?flag="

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

    def test_tracking_param_variants_of_one_page_dedupe_to_one(self) -> None:
        # The book's UTM example: two links to the same page must not become two
        # frontier entries (Getting Structured Data from the Internet, ord 336).
        html = '<a href="/p?utm_source=newsletter">a</a><a href="/p?utm_source=google">b</a>'
        assert discover_links(html, "https://example.com/") == ["https://example.com/p"]
