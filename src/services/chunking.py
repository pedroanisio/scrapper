"""Split markdown into passages sized for embedding and retrieval.

This is where the structure Phase 1 preserved is spent. Chunk quality is the
dominant lever on retrieval quality — larger than the choice of vector store —
and the failure modes are specific:

* A chunk that straddles two topics embeds to the average of both and matches
  neither well.
* A chunk cut through a code fence embeds half a program, which is noise.
* A chunk reading "returns 404 when absent" is unretrievable without the
  heading above it; the embedding has no other way to learn its subject.

So the splitter prefers heading boundaries, never breaks a fence, carries the
heading trail into every chunk, and overlaps consecutive chunks so a fact
spanning a boundary survives whole in at least one of them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Chunk size in characters rather than tokens. Tokenizing would tie this module
#: to one model's vocabulary, and the bound only has to keep a passage inside
#: the embedding model's window with room to spare — roughly four characters per
#: token puts 1,200 characters near 300 tokens.
DEFAULT_MAX_CHARS = 1_200

#: Overlap large enough to carry a sentence across a boundary.
DEFAULT_OVERLAP_CHARS = 150

#: Below this a passage carries no retrievable meaning on its own, so it is
#: merged backwards into its predecessor rather than stored as a chunk.
_MIN_CHUNK_CHARS = 20

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE = re.compile(r"^\s*```")


@dataclass(frozen=True)
class Chunk:
    """One embeddable passage and the context needed to interpret it."""

    text: str
    ordinal: int
    start_char: int
    heading_trail: tuple[str, ...] = field(default=())

    @property
    def embedding_text(self) -> str:
        """The string actually embedded: heading trail, then body.

        The trail is prepended rather than stored separately because an
        embedding model has no other channel for it — a passage retrieved on
        "authentication" must carry the section that says so.
        """
        if not self.heading_trail:
            return self.text
        return f"{' > '.join(self.heading_trail)}\n\n{self.text}"


@dataclass
class _Block:
    """One atomic unit of markdown: a paragraph, a list, or a whole fence."""

    text: str
    start: int
    trail: tuple[str, ...]
    splittable: bool = True


def _blocks(markdown: str) -> list[_Block]:
    """Break the document into atomic blocks, tracking the heading trail.

    A fenced code block is emitted as a single indivisible unit no matter its
    length: splitting one is worse than exceeding the size bound.
    """
    blocks: list[_Block] = []
    trail: list[str] = []
    lines = markdown.splitlines(keepends=True)
    offset = 0
    buffer: list[str] = []
    buffer_start = 0
    in_fence = False

    def flush() -> None:
        nonlocal buffer, buffer_start
        body = "".join(buffer).strip()
        if body:
            blocks.append(_Block(text=body, start=buffer_start, trail=tuple(trail)))
        buffer = []

    for line in lines:
        line_start = offset
        offset += len(line)
        if _FENCE.match(line):
            if in_fence:
                buffer.append(line)
                body = "".join(buffer).strip()
                if body:
                    blocks.append(
                        _Block(text=body, start=buffer_start, trail=tuple(trail), splittable=False)
                    )
                buffer = []
                in_fence = False
            else:
                flush()
                buffer = [line]
                buffer_start = line_start
                in_fence = True
            continue
        if in_fence:
            buffer.append(line)
            continue

        heading = _HEADING.match(line)
        if heading is not None:
            flush()
            depth = len(heading.group(1))
            title = heading.group(2).strip()
            del trail[depth - 1 :]
            trail.append(title)
            continue

        if not line.strip():
            flush()
            continue
        if not buffer:
            buffer_start = line_start
        buffer.append(line)

    flush()
    return blocks


def _hard_split(text: str, start: int, trail: tuple[str, ...], limit: int) -> list[_Block]:
    """Cut an oversized block on whitespace, or mid-word as a last resort."""
    pieces: list[_Block] = []
    cursor = 0
    while cursor < len(text):
        window = text[cursor : cursor + limit]
        if cursor + limit < len(text):
            pivot = window.rfind(" ")
            if pivot > limit // 2:
                window = window[:pivot]
        body = window.strip()
        if body:
            pieces.append(_Block(text=body, start=start + cursor, trail=trail))
        cursor += max(len(window), 1)
    return pieces


def chunk_markdown(
    markdown: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_chars: int = DEFAULT_OVERLAP_CHARS,
) -> list[Chunk]:
    """Split ``markdown`` into overlapping, heading-aware chunks.

    Chunks are emitted in document order. A change of heading trail always
    closes the current chunk, because the document itself declared a topic
    boundary there.
    """
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if overlap_chars < 0:
        raise ValueError("overlap_chars must not be negative")
    # An overlap at or above the chunk size would never let the cursor advance.
    overlap = min(overlap_chars, max(max_chars - 1, 0))
    if not markdown.strip():
        return []

    units: list[_Block] = []
    for block in _blocks(markdown):
        if block.splittable and len(block.text) > max_chars:
            units.extend(_hard_split(block.text, block.start, block.trail, max_chars))
        else:
            units.append(block)

    chunks: list[Chunk] = []
    current: list[_Block] = []

    def emit() -> None:
        if not current:
            return
        body = "\n\n".join(unit.text for unit in current).strip()
        if not body:
            current.clear()
            return
        # Overlap only continues a section; it never crosses a heading. A
        # boundary is the document's own statement that the topic changed, and
        # carrying the previous section's tail across it embeds two subjects
        # into one vector, which then matches neither well. Observed: a
        # "## Screenshots" passage prefixed with the whole "## PostgreSQL"
        # paragraph outranked the real answer for a storage question.
        previous = chunks[-1] if chunks else None
        same_section = previous is not None and previous.heading_trail == current[0].trail
        tail = previous.text[-overlap:] if previous is not None and overlap and same_section else ""
        text = f"{tail}\n\n{body}".strip() if tail else body
        chunks.append(
            Chunk(
                text=text,
                ordinal=len(chunks),
                start_char=current[0].start,
                heading_trail=current[0].trail,
            )
        )
        current.clear()

    for unit in units:
        if current and unit.trail != current[0].trail:
            emit()
        projected = sum(len(item.text) + 2 for item in current) + len(unit.text)
        if current and projected > max_chars:
            emit()
        current.append(unit)
    emit()

    # A trailing fragment too small to retrieve on its own is folded backwards —
    # but only into a chunk from the same section. Merging across a heading
    # boundary would file the fragment under a heading it does not belong to,
    # which is the exact mislabelling the heading trail exists to prevent.
    if (
        len(chunks) > 1
        and len(chunks[-1].text) < _MIN_CHUNK_CHARS
        and chunks[-1].heading_trail == chunks[-2].heading_trail
    ):
        last = chunks.pop()
        previous = chunks[-1]
        chunks[-1] = Chunk(
            text=f"{previous.text}\n\n{last.text}".strip(),
            ordinal=previous.ordinal,
            start_char=previous.start_char,
            heading_trail=previous.heading_trail,
        )
    return chunks
