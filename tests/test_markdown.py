"""HTML to markdown: structure that survives is structure a chunker can split on.

The extraction worker's ``extract_text`` flattens a document to newline-joined
strings, so a heading, a list item and a table cell all arrive as
indistinguishable lines. That is adequate for substring search and useless for
retrieval: a chunker given flat text cannot tell where a section starts, and
chunks that straddle unrelated sections retrieve badly.

These tests pin the structure markdown must preserve — headings, lists, links,
code, tables — and the boilerplate it must drop. They assert on the rendered
markdown rather than on an intermediate tree, so the converter can be rewritten
without rewriting them.
"""

import pytest

from src.services.markdown import html_to_markdown


class TestHeadings:
    """Headings are the split points a markdown-aware chunker relies on."""

    @pytest.mark.parametrize("level", [1, 2, 3, 4, 5, 6])
    def test_every_heading_level_keeps_its_depth(self, level: int) -> None:
        markdown = html_to_markdown(f"<h{level}>Title</h{level}>")

        assert markdown == f"{'#' * level} Title"

    def test_headings_separate_the_prose_that_follows_them(self) -> None:
        markdown = html_to_markdown("<h2>Section</h2><p>Body text.</p>")

        assert markdown == "## Section\n\nBody text."

    def test_inline_markup_inside_a_heading_is_flattened(self) -> None:
        markdown = html_to_markdown("<h1>A <em>real</em> title</h1>")

        assert markdown == "# A *real* title"


class TestInlineFormatting:
    def test_emphasis_and_strong_survive(self) -> None:
        markdown = html_to_markdown("<p>Plain <em>italic</em> and <strong>bold</strong>.</p>")

        assert markdown == "Plain *italic* and **bold**."

    def test_inline_code_is_fenced_with_backticks(self) -> None:
        markdown = html_to_markdown("<p>Call <code>capture_page()</code> first.</p>")

        assert markdown == "Call `capture_page()` first."

    def test_a_link_keeps_its_destination(self) -> None:
        markdown = html_to_markdown('<p>See <a href="https://example.com/doc">the doc</a>.</p>')

        assert markdown == "See [the doc](https://example.com/doc)."

    def test_a_link_without_an_href_degrades_to_its_text(self) -> None:
        markdown = html_to_markdown("<p>See <a>the doc</a>.</p>")

        assert markdown == "See the doc."

    def test_an_image_keeps_its_alt_text_and_source(self) -> None:
        markdown = html_to_markdown('<p><img src="/a.png" alt="A diagram"></p>')

        assert markdown == "![A diagram](/a.png)"


class TestLists:
    """A list flattened to lines loses the boundary between its items."""

    def test_an_unordered_list_marks_every_item(self) -> None:
        markdown = html_to_markdown("<ul><li>first</li><li>second</li></ul>")

        assert markdown == "- first\n- second"

    def test_an_ordered_list_numbers_sequentially(self) -> None:
        markdown = html_to_markdown("<ol><li>first</li><li>second</li><li>third</li></ol>")

        assert markdown == "1. first\n2. second\n3. third"

    def test_a_nested_list_is_indented_under_its_parent(self) -> None:
        markdown = html_to_markdown("<ul><li>outer<ul><li>inner</li></ul></li></ul>")

        assert markdown == "- outer\n  - inner"


class TestCode:
    def test_a_pre_block_becomes_a_fence(self) -> None:
        markdown = html_to_markdown("<pre><code>print(1)\nprint(2)</code></pre>")

        assert markdown == "```\nprint(1)\nprint(2)\n```"

    def test_a_language_class_lands_on_the_fence(self) -> None:
        markdown = html_to_markdown('<pre><code class="language-python">x = 1</code></pre>')

        assert markdown == "```python\nx = 1\n```"

    def test_code_content_is_never_escaped_or_collapsed(self) -> None:
        markdown = html_to_markdown("<pre><code>a = [1,  2]\n  indented</code></pre>")

        # Whitespace inside code is meaningful; the flat extractor destroys it.
        assert "a = [1,  2]\n  indented" in markdown


class TestBlockStructure:
    def test_a_blockquote_is_prefixed(self) -> None:
        markdown = html_to_markdown("<blockquote><p>Quoted claim.</p></blockquote>")

        assert markdown == "> Quoted claim."

    def test_a_horizontal_rule_is_kept_as_a_break(self) -> None:
        markdown = html_to_markdown("<p>Before</p><hr><p>After</p>")

        assert markdown == "Before\n\n---\n\nAfter"

    def test_a_line_break_stays_inside_its_paragraph(self) -> None:
        markdown = html_to_markdown("<p>first<br>second</p>")

        assert markdown == "first\nsecond"

    def test_a_table_keeps_its_rows_and_header(self) -> None:
        html = (
            "<table><thead><tr><th>Name</th><th>State</th></tr></thead>"
            "<tbody><tr><td>a</td><td>ready</td></tr></tbody></table>"
        )

        markdown = html_to_markdown(html)

        assert markdown == "| Name | State |\n| --- | --- |\n| a | ready |"


class TestBoilerplateRemoval:
    """A chunk of navigation is a chunk that retrieves noise."""

    @pytest.mark.parametrize("tag", ["script", "style", "noscript", "template", "svg"])
    def test_non_content_elements_are_dropped(self, tag: str) -> None:
        markdown = html_to_markdown(f"<p>Kept</p><{tag}>dropped</{tag}>")

        assert markdown == "Kept"

    @pytest.mark.parametrize("tag", ["nav", "header", "footer", "aside"])
    def test_chrome_is_dropped_when_a_main_region_exists(self, tag: str) -> None:
        html = f"<body><{tag}>chrome</{tag}><main><p>Article body.</p></main></body>"

        markdown = html_to_markdown(html)

        assert markdown == "Article body."

    def test_the_main_region_wins_over_surrounding_page_furniture(self) -> None:
        html = (
            "<body><div id='sidebar'><p>Related links</p></div>"
            "<article><h1>Real</h1><p>Content.</p></article></body>"
        )

        markdown = html_to_markdown(html)

        assert markdown == "# Real\n\nContent."

    def test_a_page_without_a_main_region_keeps_its_body(self) -> None:
        # Falling back to the whole body matters: many captured pages are plain
        # documents with no <main>, and dropping to empty would lose them.
        markdown = html_to_markdown("<body><p>Only content.</p></body>")

        assert markdown == "Only content."

    def test_chrome_is_kept_when_it_is_all_there_is(self) -> None:
        markdown = html_to_markdown("<body><nav><p>Only nav.</p></nav></body>")

        assert "Only nav." in markdown


class TestRobustness:
    """Captured HTML is hostile: truncated, malformed, or enormous."""

    def test_empty_input_yields_empty_output(self) -> None:
        assert html_to_markdown("") == ""

    def test_whitespace_only_input_yields_empty_output(self) -> None:
        assert html_to_markdown("   \n\t  ") == ""

    def test_unclosed_tags_do_not_raise(self) -> None:
        markdown = html_to_markdown("<div><p>Dangling")

        assert "Dangling" in markdown

    def test_text_outside_any_element_is_kept(self) -> None:
        assert "Bare text" in html_to_markdown("Bare text")

    def test_blank_lines_never_run_more_than_two_deep(self) -> None:
        markdown = html_to_markdown("<p>a</p><div></div><div></div><p>b</p>")

        assert "\n\n\n" not in markdown

    def test_deep_nesting_does_not_exhaust_the_stack(self) -> None:
        html = "<div>" * 400 + "<p>deep</p>" + "</div>" * 400

        assert "deep" in html_to_markdown(html)

    def test_markdown_characters_in_prose_are_escaped(self) -> None:
        # Unescaped, this would render as a list item on the way back out.
        markdown = html_to_markdown("<p>* not a list</p>")

        assert markdown != "* not a list"
        assert "not a list" in markdown


class TestRealisticDocument:
    """The shape that actually matters: a documentation page."""

    def test_a_documentation_page_keeps_its_full_structure(self) -> None:
        html = """
        <html><body>
          <nav><a href="/">Home</a></nav>
          <main>
            <h1>Capture API</h1>
            <p>Submit a URL to capture it.</p>
            <h2>Parameters</h2>
            <ul><li><code>url</code> - the page to capture</li>
            <li><code>wait</code> - seconds</li></ul>
            <h2>Example</h2>
            <pre><code class="language-bash">curl -X POST /scrape</code></pre>
          </main>
          <footer>Copyright</footer>
        </body></html>
        """

        markdown = html_to_markdown(html)

        assert markdown == (
            "# Capture API\n\n"
            "Submit a URL to capture it.\n\n"
            "## Parameters\n\n"
            "- `url` - the page to capture\n"
            "- `wait` - seconds\n\n"
            "## Example\n\n"
            "```bash\ncurl -X POST /scrape\n```"
        )
        assert "Home" not in markdown
        assert "Copyright" not in markdown


class TestEdgeCasesFoundByCoverage:
    """Branches a realistic page reaches but the happy path does not."""

    def test_a_non_content_tag_nested_inline_contributes_nothing(self) -> None:
        markdown = html_to_markdown("<p>Before<script>evil()</script>After</p>")

        assert "evil" not in markdown
        assert "Before" in markdown and "After" in markdown

    def test_an_empty_emphasis_does_not_emit_stray_markers(self) -> None:
        markdown = html_to_markdown("<p>text <em></em> more</p>")

        assert "**" not in markdown
        assert markdown.count("*") == 0

    def test_an_image_without_a_source_degrades_to_its_alt_text(self) -> None:
        assert html_to_markdown('<p><img alt="Only alt"></p>') == "Only alt"

    def test_a_definition_list_keeps_its_terms(self) -> None:
        markdown = html_to_markdown("<dl><dt>Term</dt><dd>Meaning</dd></dl>")

        assert "Term" in markdown and "Meaning" in markdown

    def test_a_table_with_ragged_rows_is_padded_not_dropped(self) -> None:
        html = "<table><tr><th>a</th><th>b</th></tr><tr><td>only</td></tr></table>"

        markdown = html_to_markdown(html)

        assert "| a | b |" in markdown
        assert "| only |  |" in markdown

    def test_a_pipe_inside_a_cell_is_escaped(self) -> None:
        markdown = html_to_markdown("<table><tr><td>a|b</td></tr></table>")

        assert r"a\|b" in markdown

    def test_an_empty_table_yields_nothing(self) -> None:
        assert html_to_markdown("<table></table>") == ""

    def test_an_empty_list_yields_nothing(self) -> None:
        assert html_to_markdown("<ul></ul>") == ""

    def test_a_multi_paragraph_blockquote_prefixes_every_line(self) -> None:
        markdown = html_to_markdown("<blockquote><p>one</p><p>two</p></blockquote>")

        assert markdown == "> one\n>\n> two"

    def test_a_language_class_on_the_pre_element_is_honoured(self) -> None:
        markdown = html_to_markdown('<pre class="lang-rust"><code>fn main() {}</code></pre>')

        assert markdown.startswith("```rust")

    def test_a_bare_highlight_class_without_a_language_is_ignored(self) -> None:
        markdown = html_to_markdown('<pre><code class="language-">x</code></pre>')

        assert markdown == "```\nx\n```"

    def test_a_main_region_that_is_empty_falls_through_to_the_body(self) -> None:
        # An empty <main> is common on client-rendered pages; preferring it
        # blindly would discard the content that actually rendered.
        markdown = html_to_markdown("<body><main></main><p>Real content.</p></body>")

        assert markdown == "Real content."

    def test_a_document_with_no_body_still_converts(self) -> None:
        assert "Fragment" in html_to_markdown("<p>Fragment</p>")
