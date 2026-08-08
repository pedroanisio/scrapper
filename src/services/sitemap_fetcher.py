"""SSRF-guarded, byte-bounded HTTP fetch boundary for sitemap XML."""

from __future__ import annotations

import gzip
from collections.abc import Mapping
from io import BytesIO
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener


class NetworkPolicy(Protocol):  # pragma: no cover - structural contract
    """The public-network validation seam required by sitemap fetching."""

    def validate(self, url: str) -> object: ...


class Response(Protocol):  # pragma: no cover - structural contract
    status: int
    headers: Mapping[str, str]

    def read(self, size: int = -1) -> bytes: ...
    def __enter__(self) -> Response: ...
    def __exit__(self, *args: object) -> object: ...


class Opener(Protocol):  # pragma: no cover - structural contract
    def open(self, request: Request, *, timeout: float) -> Response: ...


class SitemapFetchError(RuntimeError):
    """A sitemap could not be retrieved as a successful bounded response."""


class SitemapTooLarge(SitemapFetchError):
    """A wire or decompressed sitemap body exceeded its byte budget."""


class SitemapRedirectHandler(HTTPRedirectHandler):
    """Re-run the network policy before urllib follows each redirect."""

    def __init__(self, network_policy: NetworkPolicy) -> None:
        super().__init__()
        self._network_policy = network_policy

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        self._network_policy.validate(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_opener(network_policy: NetworkPolicy) -> OpenerDirector:
    return build_opener(SitemapRedirectHandler(network_policy))


class SitemapFetcher:
    """Fetch one sitemap with explicit network, time, and body boundaries."""

    def __init__(
        self,
        *,
        network_policy: NetworkPolicy,
        timeout: float,
        max_bytes: int,
        opener: Opener | None = None,
        user_agent: str = "scrapper-sitemap",
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        self._network_policy = network_policy
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._opener = opener or _default_opener(network_policy)
        self._user_agent = user_agent

    def fetch(self, url: str) -> bytes:
        """Return raw XML bytes, transparently expanding bounded gzip bodies."""
        self._network_policy.validate(url)
        request = Request(url, headers={"User-Agent": self._user_agent})
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise SitemapFetchError(f"Sitemap returned HTTP {status}.")
                body = response.read(self._max_bytes + 1)
                if len(body) > self._max_bytes:
                    raise SitemapTooLarge(f"Sitemap response exceeds {self._max_bytes} bytes.")
                encoding = response.headers.get("Content-Encoding", "").lower()
        except SitemapFetchError:
            raise
        except HTTPError as exc:
            raise SitemapFetchError(f"Sitemap returned HTTP {exc.code}.") from exc
        except Exception as exc:
            raise SitemapFetchError("Sitemap fetch failed.") from exc

        if encoding == "gzip" or url.lower().endswith(".gz") or body.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=BytesIO(body)) as compressed:
                    expanded = compressed.read(self._max_bytes + 1)
            except (OSError, EOFError) as exc:
                raise SitemapFetchError("Sitemap gzip body is invalid.") from exc
            if len(expanded) > self._max_bytes:
                raise SitemapTooLarge(f"Sitemap decompressed body exceeds {self._max_bytes} bytes.")
            return expanded
        return body
