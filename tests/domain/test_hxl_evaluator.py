"""HXL evaluator: operator semantics, blocks, keep-guards, diagnostics."""

from typing import Any

import pytest
from bs4 import BeautifulSoup

from src.domain.extraction.hxl import (
    OP_ARITY,
    Evaluator,
    HxlError,
    compile_rule,
    extract,
    report,
)

HTML = """
<html><body>
  <h1>  Main   Title </h1>
  <div id="meta" data-url="/relative/path" data-num="Price: 1,234!">x</div>
  <ul id="items">
    <li class="item"><span class="name"> Alpha </span><a href="/a">A</a></li>
    <li class="item"><span class="name">Beta</span></li>
    <li class="item ad"><span class="name">   </span></li>
  </ul>
  <div class="wrap"><p class="inner">deep</p></div>
  <b class="dup">x</b><b class="dup">x</b>
</body></html>
"""


def run(body: str, html: str = HTML, base: str = "") -> tuple[dict[str, Any] | None, Any]:
    base_decl = f'base "{base}"' if base else ""
    return extract(f'extract "t" {{ {base_decl} {body} }}', html)


def value(body: str, **kwargs: str) -> Any:
    data, _ = run(body, **kwargs)
    assert data is not None
    return next(iter(data.values()))


class TestScalarOps:
    def test_text_and_collapse(self) -> None:
        assert value('field v = $("h1") | text | collapse') == "Main Title"

    def test_trim_preserves_inner_whitespace(self) -> None:
        assert value('field v = $("h1") | text | trim') == "Main   Title"

    def test_html_returns_inner_markup(self) -> None:
        assert '<p class="inner">deep</p>' in value('field v = $("div.wrap") | html')

    def test_attr(self) -> None:
        assert value('field v = $("#meta") | attr("data-url")') == "/relative/path"

    def test_attr_missing_yields_none(self) -> None:
        assert value('field v = $("#meta") | attr("nope")') is None

    def test_absolute_joins_against_base(self) -> None:
        got = value(
            'field v = $("#meta") | attr("data-url") | absolute',
            base="https://example.com/section/",
        )
        assert got == "https://example.com/relative/path"

    def test_lower_and_upper(self) -> None:
        assert value('field v = $("h1") | text | collapse | lower') == "main title"
        assert value('field v = $("h1") | text | collapse | upper') == "MAIN TITLE"

    def test_replace(self) -> None:
        assert value('field v = $("h1") | text | collapse | replace("Main", "Any")') == "Any Title"

    def test_match_with_group(self) -> None:
        got = value('field v = $("#meta") | attr("data-num") | match("Price: ([\\\\d,]+)")')
        assert got == "1,234"

    def test_match_without_group(self) -> None:
        assert value('field v = $("#meta") | attr("data-num") | match("\\\\d+")') == "1"

    def test_match_miss_yields_none(self) -> None:
        assert value('field v = $("h1") | text | match("\\\\d{9}")') is None

    def test_default_rescues_empty_selection(self) -> None:
        assert value('field v = $("#nope") | text | default("fallback")') == "fallback"

    def test_default_rescues_empty_selection_in_many_mode(self) -> None:
        assert value('field v = $("#nope") | text | all | default("d")') == ["d"]

    def test_default_rescues_none_from_attr(self) -> None:
        # `default` is a fallback for "value absent", and a missing attribute is
        # absent in exactly the sense an empty selection is. Rescuing only the
        # latter made `default` unusable after any op that can return None.
        assert value('field v = $("#meta") | attr("nope") | default("d")') == "d"

    def test_default_rescues_none_from_match_miss(self) -> None:
        # The motivating case: classifying a node by a class substring.
        assert value('field v = $("h1") | text | match("\\\\d{9}") | default("no")') == "no"

    def test_default_rescues_none_from_failed_int(self) -> None:
        assert value('field v = $("h1") | text | int | default("0")') == "0"

    def test_default_still_passes_a_real_value_through(self) -> None:
        # Rescuing None must not shadow a genuine extraction.
        assert value('field v = $("h1") | text | collapse | default("d")') == "Main Title"

    def test_default_rescues_none_in_many_mode(self) -> None:
        assert value('field v = $("#meta") | attr("nope") | all | default("d")') == ["d"]

    def test_split_produces_list_value(self) -> None:
        assert value('field v = $("h1") | text | collapse | split(" ")') == ["Main", "Title"]

    def test_int_strips_non_digits(self) -> None:
        assert value('field v = $("#meta") | attr("data-num") | int') == 1234

    def test_int_without_digits_yields_none(self) -> None:
        assert value('field v = $("h1") | text | int') is None


class TestMultiValuedAttributes:
    """BeautifulSoup returns a list for multi-valued attributes.

    `class`, `rel`, `headers`, and friends come back as an ``AttributeValueList``
    (a ``list`` subclass), not a ``str``. Every scalar operator must accept that
    without raising, so a rule written against `class` behaves like one written
    against `href`.
    """

    def test_attr_on_multi_valued_class_is_space_joined(self) -> None:
        assert value('field v = $("li.ad") | attr("class")') == "item ad"

    def test_match_against_a_class_list(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | match("(ad)")') == "ad"

    def test_trim(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | trim') == "item ad"

    def test_collapse(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | collapse') == "item ad"

    def test_lower_and_upper(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | upper') == "ITEM AD"
        assert value('field v = $("li.ad") | attr("class") | lower') == "item ad"

    def test_replace(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | replace("ad","x")') == "item x"

    def test_split_recovers_the_individual_tokens(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | split(" ")') == ["item", "ad"]

    def test_absolute_joins_the_normalized_string(self) -> None:
        # Previously returned the raw list, silently producing a non-URL value.
        got = value('field v = $("li.ad") | attr("class") | absolute', base="https://e.com/")
        assert got == "https://e.com/item ad"

    def test_int_on_a_numeric_multi_valued_attribute(self) -> None:
        html = '<html><body><td headers="7 9">x</td></body></html>'
        assert value('field v = $("td") | attr("headers") | int', html=html) == 79

    def test_default_passes_a_non_empty_list_through(self) -> None:
        assert value('field v = $("li.ad") | attr("class") | default("d")') == "item ad"

    def test_single_valued_attribute_is_unaffected(self) -> None:
        assert value('field v = $("#meta") | attr("data-url") | trim') == "/relative/path"

    def test_empty_attribute_list_normalizes_to_empty_string(self) -> None:
        html = '<html><body><a class="" href="/x">t</a></body></html>'
        assert value('field v = $("a") | attr("class") | default("none")', html=html) == "none"

    def test_scalar_op_accepts_a_raw_list_directly(self) -> None:
        ev = Evaluator(
            compile_rule('extract "t" { field a = @self | text }'),
            BeautifulSoup("<p>x</p>", "lxml"),
        )
        assert ev.scalar_op("trim", [], ["btn", "primary"]) == "btn primary"

    def test_join_does_not_leak_a_python_list_repr(self) -> None:
        """join is a list operator, so it never passes through scalar_op/_as_text.

        Before attr() normalized at the source, this silently produced the string
        "['item', 'ad']" -- a wrong value rather than an error, which is worse
        than the TypeError the scalar operators raised.
        """
        got = value('field v = $("li.ad") | attr("class") | join(",")')
        assert got == "item ad"
        assert "[" not in got and "'" not in got


class TestRawOperator:
    """`raw` is the verbatim counterpart to `text`.

    `text` calls ``get_text(" ", strip=True)``: it injects a separator between
    descendant nodes and strips leading whitespace. Both are correct for prose
    and destructive for source code, where a token boundary carries no space
    and leading whitespace is indentation. `raw` concatenates descendant text
    with no separator and no strip.
    """

    # Built by concatenation, not a triple-quoted block: `raw` is
    # whitespace-sensitive, so the markup inside <code> must contain no
    # newline or indentation that the fixture did not intend to assert.
    CODE = (
        "<html><body>"
        '<pre id="block"><code>'
        '<span class="line"><span>const</span><span> </span><span>x</span></span>'
        '<span class="line"><span>  </span><span>return</span><span> x</span></span>'
        "</code></pre>"
        '<p id="prose">  Main   Title </p>'
        "</body></html>"
    )

    def test_raw_does_not_inject_separator_between_tokens(self) -> None:
        # `text` glues descendants with a space: "const   x" — wrong for code.
        assert value('field v = $("#block span.line") | raw | first', html=self.CODE) == "const x"

    def test_raw_preserves_leading_indentation(self) -> None:
        got = value('field v = $("#block span.line") | raw | all', html=self.CODE)
        assert got == ["const x", "  return x"]

    def test_raw_reconstructs_code_lines_with_join(self) -> None:
        got = value(
            'field v = $("#block span.line") | raw | all | join("\\n")',
            html=self.CODE,
        )
        assert got == "const x\n  return x"

    def test_text_still_strips_and_separates(self) -> None:
        # Guard against `raw` changing `text` semantics: strip=True trims the
        # ends only; interior runs survive until `collapse`.
        assert value('field v = $("#prose") | text', html=self.CODE) == "Main   Title"

    def test_raw_preserves_prose_whitespace_verbatim(self) -> None:
        assert value('field v = $("#prose") | raw', html=self.CODE) == "  Main   Title "

    def test_raw_on_non_tag_stringifies(self) -> None:
        got = value('field v = $("#meta") | attr("data-url") | raw')
        assert got == "/relative/path"

    def test_raw_composes_with_collapse(self) -> None:
        assert value('field v = $("#prose") | raw | collapse', html=self.CODE) == "Main Title"


class TestUnimplementedOps:
    def test_unimplemented_scalar_op_raises(self) -> None:
        ev = Evaluator(
            compile_rule('extract "t" { field a = @self | text }'),
            BeautifulSoup("<p>x</p>", "lxml"),
        )
        with pytest.raises(HxlError, match="unimplemented operator"):
            ev.scalar_op("frobnicate", [], "x")


class TestSelectionOps:
    def test_all_nonempty_join(self) -> None:
        got = value('field v = $("span.name") | text | collapse | nonempty | all | join(", ")')
        assert got == "Alpha, Beta"

    def test_first(self) -> None:
        assert value('field v = $("li.item") | first | text | collapse') == "Alpha A"

    def test_unique(self) -> None:
        assert value('field v = $("b.dup") | text | all | unique') == ["x"]

    def test_select_sugar_scopes_into_context(self) -> None:
        assert value('field v = $("ul#items") | $("span.name") | first | text | trim') == "Alpha"

    def test_named_select(self) -> None:
        got = value('field v = $("ul#items") | select("span.name") | first | text | trim')
        assert got == "Alpha"

    def test_reject_excludes_structural_matches(self) -> None:
        got = value('field v = $("li.item") | reject("li.ad") | text | collapse | all | join("|")')
        assert got == "Alpha A|Beta"

    def test_has_keeps_only_matching_containers(self) -> None:
        assert value('field v = $("li.item") | has("a") | text | collapse') == "Alpha A"

    def test_nonempty_filters_blank_tags(self) -> None:
        got = value('field v = $("li.item") | nonempty | text | collapse | all')
        assert got == ["Alpha A", "Beta"]

    def test_closest_walks_ancestors(self) -> None:
        assert value('field v = $("p.inner") | closest("div.wrap") | text') == "deep"

    def test_closest_without_match_yields_none(self) -> None:
        assert value('field v = $("p.inner") | closest("nav") | text') is None

    def test_parent(self) -> None:
        assert value('field v = $("span.name") | first | parent | text | collapse') == "Alpha A"


class TestSourcesAndBlocks:
    def test_block_yields_record_per_anchor(self) -> None:
        data, _ = run(
            'block items = $("li.item") { field name = $("span.name") | text | collapse '
            "field own = @self | text | collapse }"
        )
        assert data is not None
        assert [r["name"] for r in data["items"]] == ["Alpha", "Beta", ""]
        assert data["items"][0]["own"] == "Alpha A"

    def test_parent_axis_source(self) -> None:
        data, _ = run('block b = $("span.name") { field cls = ^parent | attr("class") }')
        assert data is not None
        # attr() normalizes multi-valued attributes to a space-joined string, so
        # the ^parent axis yields "item" rather than the raw ["item"] token list.
        # See TestMultiValuedAttributes for the full contract.
        assert data["b"][0]["cls"] == "item"

    def test_unknown_axis_yields_nothing(self) -> None:
        assert value("field v = ^sibling | text") is None

    def test_select_on_non_tag_context_yields_nothing(self) -> None:
        data, _ = run('block b = $("h1") | text { field inner = $("span") | text }')
        assert data is not None
        assert data["b"] == [{"inner": None}]

    def test_keep_exists_drops_and_counts(self) -> None:
        data, diag = run(
            'block items = $("li.item") { field name = $("span.name") | text | collapse '
            "keep name exists }"
        )
        assert data is not None
        assert [r["name"] for r in data["items"]] == ["Alpha", "Beta"]
        assert diag.dropped == 1

    def test_keep_matches_filters_by_regex(self) -> None:
        data, _ = run(
            'block items = $("li.item") { field name = $("span.name") | text | collapse '
            'keep name matches "^A" }'
        )
        assert data is not None
        assert [r["name"] for r in data["items"]] == ["Alpha"]

    def test_top_level_keep_can_drop_whole_document(self) -> None:
        data, diag = run('field v = $("h1") | text keep v matches "^Nope"')
        assert data is None
        assert diag.dropped == 1


class TestDiagnostics:
    def test_required_missing_is_recorded(self) -> None:
        data, diag = run('field v = $("#nope") | text | required')
        assert data is not None and data["v"] is None
        assert any("required value missing" in e for e in diag.errors)

    def test_coverage_hits_and_report_flags(self) -> None:
        _, diag = run('field good = $("h1") | text field dead = $("#nope") | text | required')
        out = report(diag)
        assert "[  OK] t.good" in out
        assert "[DEAD] t.dead" in out
        assert "records dropped by keep-guards: 0" in out
        assert "required-field errors: 1" in out
        assert "! t.dead: required value missing" in out


class TestExpectCardinality:
    """`expect <block> min N [max M]` — cardinality assertions on block anchors.

    Motivation: a selector that silently matches the wrong number of nodes is
    the highest-cost HXL failure, because the output still looks structurally
    valid. A real case: `.wp-block-post-template:first-of-type .loop-card`
    matched 35 cards instead of the intended 28 (`:first-of-type` is scoped
    per-parent, so it matched BOTH list containers). Nothing flagged it; the
    extra 7 rows simply carried null metadata.

    Unlike `keep`, a violation never drops data — it records a diagnostic,
    because the defect is in the rule's fit to the page, not in a record.
    """

    def test_min_satisfied_records_no_error(self) -> None:
        _, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text } expect items min 3'
        )
        assert not [e for e in diag.errors if "expect" in e]

    def test_min_violation_is_reported(self) -> None:
        _, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text } expect items min 4'
        )
        assert any("expected at least 4" in e and "got 3" in e for e in diag.errors)

    def test_max_violation_catches_over_matching(self) -> None:
        """The :first-of-type class of bug: more nodes than the rule intends."""
        _, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text } expect items max 2'
        )
        assert any("expected at most 2" in e and "got 3" in e for e in diag.errors)

    def test_min_and_max_together_form_a_range(self) -> None:
        _, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text } '
            "expect items min 3 max 3"
        )
        assert not [e for e in diag.errors if "expect" in e]

    def test_expect_does_not_drop_records(self) -> None:
        data, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text } expect items min 99'
        )
        assert data is not None
        assert len(data["items"]) == 3  # data survives; only a diagnostic is raised
        assert diag.dropped == 0

    def test_counts_records_after_keep_guards(self) -> None:
        """`expect` sees what the block actually yielded, not the raw match count."""
        _, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text | collapse '
            "keep n exists } expect items min 3"
        )
        assert any("expected at least 3" in e and "got 2" in e for e in diag.errors)

    def test_expect_appears_in_report(self) -> None:
        _, diag = run(
            'block items = $("li.item") { field n = $("span.name") | text } expect items min 9'
        )
        assert "cardinality errors: 1" in report(diag)

    def test_unknown_target_is_a_static_error(self) -> None:
        with pytest.raises(HxlError, match="expect targets undeclared"):
            compile_rule('extract "t" { field a = $("h1") | text expect nope min 1 }')

    def test_expect_on_a_field_is_a_static_error(self) -> None:
        """Cardinality is a property of a block's anchor set, not of a scalar."""
        with pytest.raises(HxlError, match="expect targets a field"):
            compile_rule('extract "t" { field a = $("h1") | text expect a min 1 }')

    def test_non_numeric_bound_is_a_static_error(self) -> None:
        with pytest.raises(HxlError, match="expect bound must be an integer"):
            compile_rule(
                'extract "t" { block b = $("li") { field a = @self | text } expect b min "x" }'
            )

    def test_max_below_min_is_a_static_error(self) -> None:
        with pytest.raises(HxlError, match="max .* below min"):
            compile_rule(
                'extract "t" { block b = $("li") { field a = @self | text } expect b min 5 max 2 }'
            )


class TestUnknownOperatorIsSelfTeaching:
    """An agent's only feedback channel is the error, so it must carry the vocabulary.

    Rejecting a token without naming the alternatives makes authoring an
    unbounded search: an agent that guesses ``strip`` learns only that
    ``strip`` is wrong, never that ``trim`` exists. These tests pin the
    error as the teaching surface.
    """

    def errors_for(self, op: str) -> str:
        with pytest.raises(HxlError) as excinfo:
            compile_rule(f'extract "t" {{ field a = @self | {op} }}')
        return str(excinfo.value)

    def test_names_the_offending_operator(self) -> None:
        assert "unknown operator 'frobnicate'" in self.errors_for("frobnicate")

    def test_enumerates_every_valid_operator(self) -> None:
        """The full vocabulary, derived from OP_ARITY rather than transcribed."""
        message = self.errors_for("frobnicate")

        assert "known operators:" in message
        for operator in OP_ARITY:
            assert operator in message, f"{operator!r} missing from the error vocabulary"

    def test_lists_operators_in_a_stable_sorted_order(self) -> None:
        listed = self.errors_for("frobnicate").split("known operators:")[1]
        names = [name.strip() for name in listed.strip().rstrip(".").split(",")]

        assert names == sorted(OP_ARITY)

    @pytest.mark.parametrize(
        ("typo", "intended"),
        [("strip", "trim"), ("textContent", "text"), ("require", "required")],
    )
    def test_a_near_miss_suggests_the_operator_that_was_meant(
        self, typo: str, intended: str
    ) -> None:
        """The three guesses a model actually makes must each point somewhere."""
        message = self.errors_for(typo)

        assert f"did you mean {intended!r}?" in message

    def test_an_unrecognisable_name_suggests_nothing(self) -> None:
        """A suggestion is only useful when it is plausible; silence beats noise."""
        assert "did you mean" not in self.errors_for("zzzzzzzz")
