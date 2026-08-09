"""Convert stored HTML into markdown that keeps the document's structure.

``extract_text`` flattens a page to newline-joined strings. That is enough to
substring-search but not to retrieve: a heading, a list item and a table cell
arrive indistinguishable, so a chunker cannot tell where one section ends and
the next begins, and chunks straddle unrelated topics.

Markdown is the smallest representation that keeps the boundaries a chunker
needs — heading depth, list membership, code spans — while staying plain text
that an embedding model reads well.

The converter is deliberately hand-written over BeautifulSoup rather than
pulled from a library. It has to be deterministic (the same HTML must always
produce the same markdown, or every re-extraction churns the corpus), typed
under strict mypy, and total: captured HTML is hostile, and a converter that
raises on a truncated page fails the capture that stored it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from bs4 import BeautifulSoup, NavigableString, Tag

#: Dropped wholesale: these never carry document prose, and their contents
#: would otherwise leak in as text.
_NON_CONTENT_TAGS = frozenset(
    {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "form", "button"}
)

#: Page furniture, dropped only when a main region exists to fall back on.
#: A page that is *only* navigation still yields its navigation rather than
#: nothing, because an empty extraction loses the capture entirely.
_CHROME_TAGS = frozenset({"nav", "header", "footer", "aside"})

#: Preferred document roots, most specific first.
_MAIN_SELECTORS = ("main", "article", '[role="main"]', "#content", "#main")

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

#: Characters that would otherwise be read back as markdown syntax. Only the
#: line-leading forms matter, so escaping is applied per line rather than to
#: every occurrence — escaping a mid-sentence asterisk hurts readability for
#: no gain.
_LEADING_SYNTAX = re.compile(r"^(\s*)([*+->#]|\d+\.)(\s)")

_BLANK_RUN = re.compile(r"\n{3,}")
_TRAILING_SPACE = re.compile(r"[ \t]+$", re.MULTILINE)


def _collapse(text: str) -> str:
    """Normalize inline whitespace without touching newlines a caller added."""
    return " ".join(text.split())


def _escape(text: str) -> str:
    """Escape only the constructs that would change the markdown's meaning."""
    return _LEADING_SYNTAX.sub(r"\1\\\2\3", text)


def _language_of(node: Tag) -> str:
    """Read a highlight class such as ``language-python`` off a code block."""
    for element in (node, *node.find_all("code", limit=1)):
        classes = element.get("class") or []
        for value in classes if isinstance(classes, list) else [classes]:
            name = str(value)
            for prefix in ("language-", "lang-", "highlight-"):
                if name.startswith(prefix) and len(name) > len(prefix):
                    return name[len(prefix) :]
    return ""


class _Renderer:
    """Walk a parsed document once, emitting markdown blocks.

    Written as an explicit stack-free recursive walk over children: the tree is
    already bounded by the parser, and the inline/block split is what keeps the
    output stable rather than any traversal cleverness.
    """

    def inline(self, node: Tag | NavigableString) -> str:
        """Render a node as inline markdown, without block separators."""
        if isinstance(node, NavigableString):
            return _collapse(str(node))
        if node.name in _NON_CONTENT_TAGS:
            return ""
        if node.name == "br":
            return "\n"
        if node.name == "code" and node.find_parent("pre") is None:
            return f"`{_collapse(node.get_text())}`"
        if node.name == "img":
            source = str(node.get("src") or "")
            alt = _collapse(str(node.get("alt") or ""))
            return f"![{alt}]({source})" if source else alt
        inner = self.inline_children(node)
        if not inner.strip():
            return inner
        if node.name in {"em", "i"}:
            return f"*{inner}*"
        if node.name in {"strong", "b"}:
            return f"**{inner}**"
        if node.name == "a":
            href = str(node.get("href") or "").strip()
            return f"[{inner}]({href})" if href else inner
        return inner

    def inline_children(self, node: Tag) -> str:
        """Join a node's children as inline markdown, spacing words correctly."""
        parts: list[str] = []
        for child in node.children:
            if isinstance(child, NavigableString):
                text = str(child)
                rendered = _collapse(text)
                if not rendered:
                    # A whitespace-only node still separates two words.
                    if text.strip() != text and parts and not parts[-1].endswith((" ", "\n")):
                        parts.append(" ")
                    continue
                if text[:1].isspace() and parts and not parts[-1].endswith((" ", "\n")):
                    parts.append(" ")
                parts.append(rendered)
                if text[-1:].isspace():
                    parts.append(" ")
                continue
            if isinstance(child, Tag):
                parts.append(self.inline(child))
        return "".join(parts).strip()

    def list_block(self, node: Tag, depth: int) -> str:
        """Render a list, indenting nested levels under their parent item."""
        ordered = node.name == "ol"
        pad = "  " * depth
        lines: list[str] = []
        for index, item in enumerate(
            child for child in node.children if isinstance(child, Tag) and child.name == "li"
        ):
            marker = f"{index + 1}." if ordered else "-"
            nested = [
                child
                for child in item.children
                if isinstance(child, Tag) and child.name in {"ul", "ol"}
            ]
            for sublist in nested:
                sublist.extract()
            text = self.inline_children(item)
            lines.append(f"{pad}{marker} {text}".rstrip())
            for sublist in nested:
                lines.append(self.list_block(sublist, depth + 1))
        return "\n".join(line for line in lines if line)

    def table_block(self, node: Tag) -> str:
        """Render a table as a GitHub-flavoured pipe table."""
        rows: list[list[str]] = []
        for row in node.find_all("tr"):
            cells = [
                self.inline_children(cell).replace("|", "\\|")
                for cell in row.find_all(["th", "td"])
            ]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        padded = [row + [""] * (width - len(row)) for row in rows]
        header, *body = padded
        lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(["---"] * width) + " |",
        ]
        lines.extend("| " + " | ".join(row) + " |" for row in body)
        return "\n".join(lines)

    def blocks(self, node: Tag, depth: int = 0) -> Iterator[str]:
        """Yield each block-level markdown fragment under ``node``."""
        for child in node.children:
            if isinstance(child, NavigableString):
                text = _escape(_collapse(str(child)))
                if text:
                    yield text
                continue
            if not isinstance(child, Tag) or child.name in _NON_CONTENT_TAGS:
                continue
            name = child.name
            if name in _HEADINGS:
                text = self.inline_children(child)
                if text:
                    yield f"{'#' * _HEADINGS[name]} {text}"
            elif name == "pre":
                body = child.get_text()
                # Code is the one place whitespace is load-bearing, so it is
                # taken verbatim rather than collapsed.
                yield f"```{_language_of(child)}\n{body.strip('\n')}\n```"
            elif name in {"ul", "ol"}:
                rendered = self.list_block(child, 0)
                if rendered:
                    yield rendered
            elif name == "table":
                rendered = self.table_block(child)
                if rendered:
                    yield rendered
            elif name == "blockquote":
                # Joined with a blank line, like any other block sequence: two
                # quoted paragraphs separated by a bare newline would merge back
                # into one when the markdown is re-read.
                inner = "\n\n".join(self.blocks(child, depth + 1))
                if inner.strip():
                    yield "\n".join(f"> {line}" if line else ">" for line in inner.splitlines())
            elif name == "hr":
                yield "---"
            elif name in {"p", "figcaption", "dt", "dd"}:
                text = _escape(self.inline_children(child))
                if text:
                    yield text
            else:
                # A structural wrapper (div, section, td outside a table…):
                # descend rather than emit, so nesting adds no blank blocks.
                nested_blocks = list(self.blocks(child, depth + 1))
                if nested_blocks:
                    yield "\n\n".join(nested_blocks)
                else:
                    text = _escape(self.inline_children(child))
                    if text:
                        yield text


def _document_root(soup: BeautifulSoup) -> Tag:
    """Pick the region carrying the document, preferring an explicit main.

    Falls back to the body, then to the whole tree: many captured pages are
    plain documents with no ``<main>``, and returning nothing for those would
    silently lose the capture.
    """
    for selector in _MAIN_SELECTORS:
        found = soup.select_one(selector)
        if found is not None and found.get_text(strip=True):
            return found
    body = soup.body
    return body if body is not None else soup  # type: ignore[return-value]


def html_to_markdown(html: str) -> str:
    """Render stored HTML as structured markdown.

    Total by design: malformed, truncated or empty input yields the best
    available text rather than raising, because this runs inside the extraction
    worker and a conversion error must never fail a capture that already stored
    its page.
    """
    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for element in soup(list(_NON_CONTENT_TAGS)):
        element.decompose()
    root = _document_root(soup)
    # Chrome is only worth dropping when something else remains; a page that is
    # nothing but navigation still has to yield its navigation.
    chrome = [tag for tag in root.find_all(list(_CHROME_TAGS)) if isinstance(tag, Tag)]
    if chrome:
        remaining = root.get_text(strip=True)
        dropped = "".join(tag.get_text(strip=True) for tag in chrome)
        if remaining != dropped:
            for tag in chrome:
                tag.decompose()
    rendered = "\n\n".join(block for block in _Renderer().blocks(root) if block.strip())
    rendered = _TRAILING_SPACE.sub("", rendered)
    return _BLANK_RUN.sub("\n\n", rendered).strip()
