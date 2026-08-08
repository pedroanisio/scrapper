"""Pure, bounded-entry parser for sitemap XML documents."""

from __future__ import annotations

from lxml import etree  # type: ignore[import-untyped]

from src.domain.sitemap import ParsedSitemap, SitemapDocumentKind

SITEMAP_NAMESPACE = "http://www.sitemaps.org/schemas/sitemap/0.9"


class InvalidSitemap(ValueError):
    """The XML is unsafe, malformed, or not a sitemap document."""


def _root_identity(root: etree._Element) -> tuple[str | None, str]:
    try:
        name = etree.QName(root)
    except ValueError as exc:  # pragma: no cover - lxml already rejects malformed tags
        raise InvalidSitemap("Sitemap root is malformed.") from exc
    return name.namespace, name.localname


def parse_sitemap(content: bytes, *, max_entries: int) -> ParsedSitemap:
    """Classify XML and return at most ``max_entries`` direct ``loc`` values.

    Entity resolution, DTD loading, network access, recovery, and lxml's huge
    tree mode are all disabled. The caller separately bounds response bytes;
    this function owns the independent per-document entry budget.
    """
    if max_entries < 1:
        raise ValueError("max_entries must be >= 1")

    parser = etree.XMLParser(
        resolve_entities=False,
        load_dtd=False,
        no_network=True,
        recover=False,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(content, parser=parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise InvalidSitemap("Sitemap XML is malformed.") from exc
    if root.getroottree().docinfo.doctype:
        raise InvalidSitemap("Sitemap XML must not contain a DOCTYPE declaration.")

    namespace, local_name = _root_identity(root)
    if namespace not in {None, SITEMAP_NAMESPACE}:
        raise InvalidSitemap(f"Unsupported sitemap namespace: {namespace}")
    try:
        kind = SitemapDocumentKind(local_name)
    except ValueError as exc:
        raise InvalidSitemap(f"Unsupported sitemap root: {local_name}") from exc

    entry_name = "sitemap" if kind is SitemapDocumentKind.SITEMAP_INDEX else "url"
    qualified_entry = f"{{{namespace}}}{entry_name}" if namespace else entry_name
    qualified_loc = f"{{{namespace}}}loc" if namespace else "loc"
    locations: list[str] = []
    for entry in root.findall(qualified_entry):
        loc = entry.find(qualified_loc)
        value = "" if loc is None or loc.text is None else loc.text.strip()
        if value:
            locations.append(value)

    total = len(locations)
    return ParsedSitemap(
        kind=kind,
        locations=tuple(locations[:max_entries]),
        total_locations=total,
        truncated=total > max_entries,
    )
