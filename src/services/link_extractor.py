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

from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

__all__ = ["discover_links", "normalize_url"]

_DEFAULT_PORTS = {"http": "80", "https": "443"}

# Query parameters that identify a marketing campaign or ad click rather than
# the document itself. Two links to one page that differ only in these are the
# same page, so keeping them would let the frontier admit — and re-capture —
# the same page many times. Any ``utm_*`` key is dropped by prefix; the rest
# are matched exactly (all compared case-insensitively).
_TRACKING_PARAMS = frozenset(
    {
        "gclid",
        "gclsrc",
        "dclid",
        "fbclid",
        "msclkid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "mkt_tok",
        "_hsenc",
        "_hsmi",
        "vero_id",
        "oly_anon_id",
        "oly_enc_id",
        "wickedid",
        "hsctatracking",
    }
)


def _is_tracking(key: str) -> bool:
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_PARAMS


def _canonical_query(query: str) -> str:
    """Drop tracking parameters and sort the rest into a canonical order.

    Sorting makes ``?b=2&a=1`` and ``?a=1&b=2`` — the same request — normalize
    to one key so the frontier does not treat them as two pages. Blank values
    and repeated keys are preserved; only tracking parameters are removed.
    """
    pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if not _is_tracking(k)]
    if not pairs:
        return ""
    return urlencode(sorted(pairs))


def normalize_url(url: str) -> str | None:
    """Canonicalize an absolute URL, or return ``None`` if it is not HTTP(S).

    Lower-cases the scheme and host; drops the default port and any fragment;
    removes tracking parameters (``utm_*``, ``gclid``, ``fbclid``, …) and sorts
    the remaining query into a canonical order. Path case and trailing slashes
    are preserved deliberately: many sites serve distinct documents at ``/A``
    and ``/a`` or at ``/x`` and ``/x/``, so collapsing those would silently
    merge different pages.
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
    return urlunsplit((scheme, netloc, parts.path, _canonical_query(parts.query), ""))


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
