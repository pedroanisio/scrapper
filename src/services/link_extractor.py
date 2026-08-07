"""Deterministic hyperlink discovery for crawl expansion.

A single pure function turns rendered HTML plus the page's own URL into the
ordered, de-duplicated set of absolute HTTP(S) links it points at. It performs
no network I/O and makes no policy decision: scope filtering, depth accounting,
and the per-domain politeness gate all live downstream. Keeping discovery pure
makes the crawl frontier fully reproducible from stored HTML.

Normalization is shared with the crawl frontier's uniqueness key via
:func:`normalize_url`, so a URL that discovery emits and a URL that the frontier
de-duplicates on are byte-identical. Without a single normalizer the two would
drift and the same page could be enqueued twice.
"""

from __future__ import annotations

from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

__all__ = ["discover_links", "normalize_url"]

_DEFAULT_PORTS = {"http": "80", "https": "443"}


def normalize_url(url: str) -> str | None:
    """Canonicalize an absolute URL, or return ``None`` if it is not HTTP(S).

    Lower-cases the scheme and host, drops the default port and any fragment,
    and leaves the path and query untouched. Path case and trailing slashes are
    preserved deliberately: many sites serve distinct documents at ``/A`` and
    ``/a`` or at ``/x`` and ``/x/``, so collapsing them would silently merge
    different pages.
    """
    defragged, _ = urldefrag(url.strip())
    parts = urlsplit(defragged)
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    netloc = host
    if parts.port is not None and str(parts.port) != _DEFAULT_PORTS[scheme]:
        netloc = f"{host}:{parts.port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def discover_links(html: str, base_url: str) -> list[str]:
    """Return the ordered, de-duplicated absolute HTTP(S) links in ``html``.

    Relative hrefs are resolved against ``base_url`` (the page's final URL).
    Non-HTTP(S) targets (``mailto:``, ``javascript:``, ``tel:``…) and empty or
    fragment-only hrefs are dropped. Order follows first appearance in the
    document so a breadth-first frontier is deterministic.
    """
    soup = BeautifulSoup(html, "html.parser")
    seen: set[str] = set()
    links: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if not isinstance(href, str):
            continue
        candidate = href.strip()
        if not candidate or candidate.startswith("#"):
            continue
        normalized = normalize_url(urljoin(base_url, candidate))
        if normalized is None or normalized in seen:
            continue
        seen.add(normalized)
        links.append(normalized)
    return links
