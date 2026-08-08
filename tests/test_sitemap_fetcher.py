"""Unit tests for the bounded, SSRF-guarded sitemap fetch boundary."""

from __future__ import annotations

import gzip
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from src.services.sitemap_fetcher import (
    SitemapFetcher,
    SitemapFetchError,
    SitemapRedirectHandler,
    SitemapTooLarge,
)


class FakePolicy:
    def __init__(self) -> None:
        self.validated: list[str] = []

    def validate(self, url: str) -> object:
        self.validated.append(url)
        return ("203.0.113.10",)


class FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
        self.body = body
        self.status = status
        self.headers = headers or {}
        self.read_sizes: list[int] = []

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return self.body if size < 0 else self.body[:size]


class FakeOpener:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[tuple[Request, float]] = []

    def open(self, request: Request, *, timeout: float) -> FakeResponse:
        self.requests.append((request, timeout))
        return self.response


def test_fetch_validates_destination_and_bounds_the_read() -> None:
    policy = FakePolicy()
    response = FakeResponse(b"<urlset />")
    opener = FakeOpener(response)
    fetcher = SitemapFetcher(
        network_policy=policy,
        timeout=3.5,
        max_bytes=1024,
        opener=opener,
    )

    assert fetcher.fetch("https://example.com/sitemap.xml") == b"<urlset />"
    assert policy.validated == ["https://example.com/sitemap.xml"]
    assert response.read_sizes == [1025]
    request, timeout = opener.requests[0]
    assert request.get_header("User-agent") == "scrapper-sitemap"
    assert timeout == 3.5


def test_fetch_rejects_oversized_wire_response() -> None:
    fetcher = SitemapFetcher(
        network_policy=FakePolicy(),
        timeout=1,
        max_bytes=8,
        opener=FakeOpener(FakeResponse(b"123456789")),
    )

    with pytest.raises(SitemapTooLarge, match="8 bytes"):
        fetcher.fetch("https://example.com/sitemap.xml")


def test_fetch_rejects_non_success_response() -> None:
    fetcher = SitemapFetcher(
        network_policy=FakePolicy(),
        timeout=1,
        max_bytes=100,
        opener=FakeOpener(FakeResponse(b"missing", status=404)),
    )

    with pytest.raises(SitemapFetchError, match="HTTP 404"):
        fetcher.fetch("https://example.com/sitemap.xml")


def test_fetch_decompresses_gzip_with_the_same_output_cap() -> None:
    xml = b"<urlset>" + (b" " * 200) + b"</urlset>"
    compressed = gzip.compress(xml)
    ok = SitemapFetcher(
        network_policy=FakePolicy(),
        timeout=1,
        max_bytes=300,
        opener=FakeOpener(FakeResponse(compressed, headers={"Content-Encoding": "gzip"})),
    )
    assert ok.fetch("https://example.com/sitemap.xml") == xml

    too_small = SitemapFetcher(
        network_policy=FakePolicy(),
        timeout=1,
        max_bytes=100,
        opener=FakeOpener(FakeResponse(compressed, headers={"Content-Encoding": "gzip"})),
    )
    with pytest.raises(SitemapTooLarge, match="decompressed"):
        too_small.fetch("https://example.com/sitemap.xml")


def test_fetch_recognizes_gzip_by_magic_bytes_for_dot_gz_documents() -> None:
    xml = b"<sitemapindex />"
    fetcher = SitemapFetcher(
        network_policy=FakePolicy(),
        timeout=1,
        max_bytes=100,
        opener=FakeOpener(FakeResponse(gzip.compress(xml))),
    )

    assert fetcher.fetch("https://example.com/sitemap.xml.gz") == xml


def test_redirect_handler_revalidates_every_redirect_target() -> None:
    policy = FakePolicy()
    handler = SitemapRedirectHandler(policy)
    request = Request("https://example.com/sitemap.xml")

    redirected = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://cdn.example.com/sitemap.xml",
    )

    assert redirected is not None
    assert policy.validated == ["https://cdn.example.com/sitemap.xml"]


def test_fetch_wraps_transport_errors_without_leaking_response_details() -> None:
    class BrokenOpener:
        def open(self, _request: Request, *, timeout: float) -> Any:
            raise OSError(f"socket failed after {timeout}")

    fetcher = SitemapFetcher(
        network_policy=FakePolicy(), timeout=2, max_bytes=100, opener=BrokenOpener()
    )
    with pytest.raises(SitemapFetchError, match="fetch failed"):
        fetcher.fetch("https://example.com/sitemap.xml")


@pytest.mark.parametrize(
    ("timeout", "max_bytes", "message"),
    [(0, 100, "timeout"), (1, 0, "max_bytes")],
)
def test_fetcher_rejects_non_positive_limits(timeout: float, max_bytes: int, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SitemapFetcher(
            network_policy=FakePolicy(),
            timeout=timeout,
            max_bytes=max_bytes,
            opener=FakeOpener(FakeResponse(b"")),
        )


def test_fetcher_builds_default_redirect_validating_opener() -> None:
    fetcher = SitemapFetcher(network_policy=FakePolicy(), timeout=1, max_bytes=100)

    assert fetcher is not None


def test_fetch_translates_urllib_http_error() -> None:
    class HttpErrorOpener:
        def open(self, request: Request, *, timeout: float) -> Any:
            raise HTTPError(request.full_url, 503, "Unavailable", {}, None)

    fetcher = SitemapFetcher(
        network_policy=FakePolicy(), timeout=1, max_bytes=100, opener=HttpErrorOpener()
    )

    with pytest.raises(SitemapFetchError, match="HTTP 503"):
        fetcher.fetch("https://example.com/sitemap.xml")


def test_fetch_rejects_invalid_gzip_body() -> None:
    fetcher = SitemapFetcher(
        network_policy=FakePolicy(),
        timeout=1,
        max_bytes=100,
        opener=FakeOpener(FakeResponse(b"not-gzip", headers={"Content-Encoding": "gzip"})),
    )

    with pytest.raises(SitemapFetchError, match="gzip body is invalid"):
        fetcher.fetch("https://example.com/sitemap.xml")
