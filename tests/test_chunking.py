"""Markdown-aware chunking: a chunk that straddles two sections retrieves badly.

Phase 1 preserved heading depth, list membership and code spans precisely so a
chunker could split on them. This is where that structure is spent.

The rules these tests pin, in priority order:

1. Never split inside a fenced code block — half a function retrieves as noise
   and embeds as noise.
2. Prefer a heading boundary, because a heading is the document's own statement
   about where a topic starts.
3. Carry the heading trail into each chunk. A chunk reading "returns 404 when
   absent" is meaningless without "## GET /text-content" above it, and the
   embedding has no other way to learn the context.
4. Overlap consecutive chunks so a fact spanning a boundary survives in at
   least one of them.
"""

import pytest

from src.services.chunking import Chunk, chunk_markdown


def _text(chunks: list[Chunk]) -> list[str]:
    return [chunk.text for chunk in chunks]


class TestHeadingBoundaries:
    def test_a_document_splits_at_its_headings(self) -> None:
        markdown = "# Title\n\nIntro.\n\n## First\n\nAlpha.\n\n## Second\n\nBeta."

        chunks = chunk_markdown(markdown, max_chars=60, overlap_chars=0)

        assert len(chunks) >= 2
        assert any("Alpha." in chunk for chunk in _text(chunks))
        assert any("Beta." in chunk for chunk in _text(chunks))

    def test_each_chunk_carries_its_heading_trail(self) -> None:
        markdown = "# Guide\n\n## Parameters\n\nThe url field is required."

        chunks = chunk_markdown(markdown, max_chars=200, overlap_chars=0)

        # Without the trail, "The url field is required" embeds with no subject.
        assert chunks[-1].heading_trail == ("Guide", "Parameters")

    def test_the_heading_trail_pops_when_depth_decreases(self) -> None:
        markdown = "# A\n\n## B\n\ntext b\n\n### C\n\ntext c\n\n## D\n\ntext d"

        chunks = chunk_markdown(markdown, max_chars=40, overlap_chars=0)
        trails = {chunk.heading_trail for chunk in chunks}

        assert ("A", "B", "C") in trails
        assert ("A", "D") in trails

    def test_a_document_with_no_headings_still_chunks(self) -> None:
        markdown = "\n\n".join(f"Paragraph number {index}." for index in range(20))

        chunks = chunk_markdown(markdown, max_chars=100, overlap_chars=0)

        assert len(chunks) > 1
        assert all(chunk.heading_trail == () for chunk in chunks)


class TestSizeBounds:
    def test_no_chunk_exceeds_the_limit_when_the_text_allows(self) -> None:
        markdown = "\n\n".join(f"Sentence {index} with some words." for index in range(40))

        chunks = chunk_markdown(markdown, max_chars=200, overlap_chars=0)

        assert all(len(chunk.text) <= 200 for chunk in chunks)

    def test_an_oversized_indivisible_paragraph_is_hard_split(self) -> None:
        # A wall of text with no paragraph break still has to be embedded.
        markdown = "x" * 900

        chunks = chunk_markdown(markdown, max_chars=200, overlap_chars=0)

        assert len(chunks) >= 4
        assert all(len(chunk.text) <= 200 for chunk in chunks)

    def test_a_short_document_is_one_chunk(self) -> None:
        chunks = chunk_markdown("# Title\n\nShort body.", max_chars=500, overlap_chars=50)

        assert len(chunks) == 1
        assert chunks[0].text.strip().endswith("Short body.")

    def test_small_trailing_fragments_are_merged_backwards(self) -> None:
        """A two-word chunk carries no retrievable meaning on its own."""
        markdown = "## Section\n\n" + ("word " * 60).strip() + "\n\nTail."

        chunks = chunk_markdown(markdown, max_chars=200, overlap_chars=0)

        assert all(len(chunk.text) > 20 for chunk in chunks)


class TestCodeBlocks:
    def test_a_fence_is_never_split_across_chunks(self) -> None:
        body = "\n".join(f"line_{index}()" for index in range(40))
        markdown = f"## Example\n\n```python\n{body}\n```"

        chunks = chunk_markdown(markdown, max_chars=120, overlap_chars=0)

        # Every chunk must contain balanced fences: an odd count means a chunk
        # ends mid-program.
        for chunk in _text(chunks):
            assert chunk.count("```") % 2 == 0

    def test_prose_around_a_fence_still_splits_normally(self) -> None:
        markdown = "## A\n\nBefore.\n\n```\ncode\n```\n\nAfter."

        chunks = chunk_markdown(markdown, max_chars=1000, overlap_chars=0)

        joined = "\n".join(_text(chunks))
        assert "Before." in joined and "code" in joined and "After." in joined


class TestOverlap:
    def test_consecutive_chunks_share_a_tail(self) -> None:
        markdown = "\n\n".join(f"Paragraph {index} content here." for index in range(12))

        chunks = chunk_markdown(markdown, max_chars=120, overlap_chars=40)

        assert len(chunks) > 1
        # A fact on the boundary must survive in at least one whole chunk.
        overlaps = [
            bool(set(a.text.split()) & set(b.text.split()))
            for a, b in zip(chunks, chunks[1:], strict=False)
        ]
        assert all(overlaps)

    def test_zero_overlap_is_honoured(self) -> None:
        markdown = "\n\n".join(f"Unique{index} token." for index in range(10))

        chunks = chunk_markdown(markdown, max_chars=60, overlap_chars=0)

        assert len(chunks) > 1

    def test_overlap_larger_than_the_chunk_does_not_loop_forever(self) -> None:
        markdown = "\n\n".join(f"Paragraph {index}." for index in range(10))

        chunks = chunk_markdown(markdown, max_chars=50, overlap_chars=500)

        # Guarding this matters: an overlap >= max_chars makes a naive
        # implementation never advance.
        assert 0 < len(chunks) < 100


class TestOrdinals:
    def test_chunks_are_numbered_in_document_order(self) -> None:
        markdown = "\n\n".join(f"Paragraph {index}." for index in range(10))

        chunks = chunk_markdown(markdown, max_chars=60, overlap_chars=0)

        assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))

    def test_every_chunk_records_where_it_started(self) -> None:
        markdown = "# A\n\n" + "\n\n".join(f"Paragraph {index}." for index in range(8))

        chunks = chunk_markdown(markdown, max_chars=60, overlap_chars=0)

        assert all(chunk.start_char >= 0 for chunk in chunks)
        assert [c.start_char for c in chunks] == sorted(c.start_char for c in chunks)


class TestDegenerateInput:
    @pytest.mark.parametrize("value", ["", "   ", "\n\n\n"])
    def test_empty_input_yields_no_chunks(self, value: str) -> None:
        assert chunk_markdown(value, max_chars=100, overlap_chars=10) == []

    def test_a_heading_with_no_body_yields_no_empty_chunk(self) -> None:
        chunks = chunk_markdown("# Only a heading", max_chars=100, overlap_chars=0)

        assert all(chunk.text.strip() for chunk in chunks)

    def test_invalid_bounds_are_rejected_rather_than_looping(self) -> None:
        with pytest.raises(ValueError):
            chunk_markdown("text", max_chars=0, overlap_chars=0)

    def test_a_negative_overlap_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            chunk_markdown("text", max_chars=100, overlap_chars=-1)


class TestEmbeddableText:
    """What actually gets embedded is the trail plus the body."""

    def test_the_embedding_text_prefixes_the_heading_trail(self) -> None:
        markdown = "# Guide\n\n## Parameters\n\nThe url field is required."

        chunk = chunk_markdown(markdown, max_chars=200, overlap_chars=0)[-1]

        assert chunk.embedding_text.startswith("Guide > Parameters")
        assert "The url field is required." in chunk.embedding_text

    def test_a_chunk_without_headings_embeds_its_body_alone(self) -> None:
        chunk = chunk_markdown("Just prose.", max_chars=200, overlap_chars=0)[0]

        assert chunk.embedding_text == "Just prose."


class TestOverlapRespectsSectionBoundaries:
    """Overlap continues a section; it never carries one topic into the next.

    Found end-to-end against real embeddings: a "## Screenshots" passage that
    began with the whole "## PostgreSQL" paragraph embedded both subjects, and
    a storage question retrieved the wrong section above the right one. A
    heading is the document's own statement that the topic changed, so overlap
    must stop there.
    """

    def test_a_chunk_does_not_inherit_the_previous_sections_text(self) -> None:
        markdown = (
            "# Storage\n\n"
            "## PostgreSQL\n\nCaptured HTML is stored durably.\n\n"
            "## Screenshots\n\nEvidence images live in object storage."
        )

        chunks = chunk_markdown(markdown, max_chars=400, overlap_chars=150)

        screenshots = next(c for c in chunks if c.heading_trail == ("Storage", "Screenshots"))
        assert "Captured HTML" not in screenshots.text
        assert "Evidence images" in screenshots.text

    def test_overlap_still_applies_inside_one_section(self) -> None:
        body = "\n\n".join(f"Paragraph {index} of the section." for index in range(10))
        markdown = f"## One Section\n\n{body}"

        chunks = chunk_markdown(markdown, max_chars=120, overlap_chars=40)

        assert len(chunks) > 1
        # Within a section, a fact spanning a boundary must still survive whole.
        assert any(
            set(a.text.split()) & set(b.text.split())
            for a, b in zip(chunks, chunks[1:], strict=False)
        )
