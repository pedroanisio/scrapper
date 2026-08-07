"""HXL front-end: lexer, parser, and static checker."""

from pathlib import Path

import pytest

from src.domain.extraction.hxl import (
    Block,
    Field,
    HxlError,
    Keep,
    Parser,
    Program,
    check,
    compile_rule,
    lex,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "hxl"

MINIMAL = 'extract "min" { field a = $("h1") | text }'


def parse(src: str) -> Program:
    return Parser(lex(src)).parse()


class TestLexer:
    def test_token_kinds_and_values(self) -> None:
        toks = lex('extract "x" { field a = $("h1") | attr("href") }')
        kinds = [t.kind for t in toks]
        assert kinds == [
            "IDENT",
            "STRING",
            "LBRACE",
            "IDENT",
            "IDENT",
            "EQ",
            "SEL",
            "STRING",
            "RPAREN",
            "PIPE",
            "IDENT",
            "LPAREN",
            "STRING",
            "RPAREN",
            "RBRACE",
            "EOF",
        ]
        assert toks[1].value == "x"

    def test_whitespace_and_comments_skipped(self) -> None:
        toks = lex("# a comment\nextract # trailing\n")
        assert [t.kind for t in toks] == ["IDENT", "EOF"]

    def test_string_escapes_decoded(self) -> None:
        toks = lex('"a\\"b" "line\\nbreak"')
        assert toks[0].value == 'a"b'
        assert toks[1].value == "line\nbreak"

    def test_non_ascii_string_literal_survives_lexing(self) -> None:
        """Accented literals must round-trip; they are the common case here.

        Regression: the lexer decoded literals with ``.encode().decode(
        "unicode_escape")``. unicode_escape treats its input as latin-1, so
        every non-ASCII literal was mojibake'd -- "Conteúdo" became
        "ConteÃºdo" and could never match the page text. Found while writing
        a Veja extractor that needed to strip a "Conteúdo para assinantes"
        paywall badge; this repository scrapes Portuguese-language news, so
        accented literals are the norm rather than an edge case.
        """
        toks = lex('"Conteúdo para assinantes"')
        assert toks[0].value == "Conteúdo para assinantes"

    @pytest.mark.parametrize(
        "literal",
        [
            "acento é",
            "ção",
            "Saúde",
            "EDIÇÃO DO MÊS",
            "não-ASCII: ü ñ ø",
            "emoji 👍",
            "日本語",
        ],
    )
    def test_non_ascii_literals_round_trip(self, literal: str) -> None:
        assert lex(f'"{literal}"')[0].value == literal

    def test_escapes_still_decode_alongside_non_ascii(self) -> None:
        # The fix must not regress escape handling: both must work in one literal.
        assert lex('"é\\nñ\\tü\\\\z"')[0].value == "é\nñ\tü\\z"

    def test_non_ascii_literal_matches_page_text_end_to_end(self) -> None:
        """The bug's real-world shape: a replace() that silently never fired."""
        from src.domain.extraction.hxl import extract

        html = "<html><body><h2>BRASIL<span>Conteúdo para assinantes</span></h2></body></html>"
        rule = (
            'extract "t" { field v = $("h2") | text | collapse '
            '| replace("Conteúdo para assinantes", "") | collapse }'
        )
        data, _ = extract(rule, html)
        assert data is not None
        assert data["v"] == "BRASIL"

    def test_line_numbers_advance(self) -> None:
        toks = lex("extract\n\nfield")
        assert toks[0].line == 1
        assert toks[1].line == 3

    def test_unexpected_character_raises_with_line(self) -> None:
        with pytest.raises(HxlError, match="line 2: unexpected character '~'"):
            lex("extract\n~")

    def test_self_and_axis_tokens(self) -> None:
        toks = lex("@self ^parent")
        assert [(t.kind, t.value) for t in toks[:2]] == [("SELF", "@self"), ("AXIS", "^parent")]


class TestParser:
    def test_minimal_program(self) -> None:
        prog = parse(MINIMAL)
        assert prog.name == "min"
        assert prog.base == ""
        field = prog.body[0]
        assert isinstance(field, Field)
        assert field.pipe.source == ("sel", "h1")
        assert [op.name for op in field.pipe.ops] == ["text"]

    def test_base_declaration(self) -> None:
        prog = parse('extract "x" { base "https://e.com/" field a = @self | text }')
        assert prog.base == "https://e.com/"

    def test_block_with_nested_body_and_keeps(self) -> None:
        prog = parse(
            'extract "x" { block b = $("li") { field n = @self | text '
            'keep n exists keep n matches "^A" } }'
        )
        block = prog.body[0]
        assert isinstance(block, Block)
        keeps = [n for n in block.body if isinstance(n, Keep)]
        assert [(k.kind, k.arg) for k in keeps] == [("exists", None), ("matches", "^A")]

    def test_axis_source_and_select_sugar(self) -> None:
        prog = parse('extract "x" { field a = ^parent | $("p") | text }')
        field = prog.body[0]
        assert isinstance(field, Field)
        assert field.pipe.source == ("axis", "parent")
        assert [op.name for op in field.pipe.ops] == ["select", "text"]

    def test_multi_arg_operator(self) -> None:
        prog = parse('extract "x" { field a = @self | replace("a", "b") }')
        field = prog.body[0]
        assert isinstance(field, Field)
        assert field.pipe.ops[0].args == ["a", "b"]

    def test_program_must_start_with_extract(self) -> None:
        with pytest.raises(HxlError, match="must start with 'extract'"):
            parse('nope "x" { }')

    def test_expected_token_error(self) -> None:
        with pytest.raises(HxlError, match="expected STRING"):
            parse("extract { }")

    def test_unknown_declaration(self) -> None:
        with pytest.raises(HxlError, match="unknown declaration 'banana'"):
            parse('extract "x" { banana }')

    def test_unknown_keep_predicate(self) -> None:
        with pytest.raises(HxlError, match="unknown predicate 'sometimes'"):
            parse('extract "x" { field a = @self | text keep a sometimes }')

    def test_pipeline_requires_source(self) -> None:
        with pytest.raises(HxlError, match="expected a source"):
            parse('extract "x" { field a = text }')

    def test_trailing_tokens_rejected(self) -> None:
        with pytest.raises(HxlError, match="expected EOF"):
            parse('extract "x" { } extra')


class TestStaticCheck:
    def check_errors(self, body: str) -> list[str]:
        return check(parse(f'extract "x" {{ {body} }}'))

    def test_valid_program_has_no_errors(self) -> None:
        assert self.check_errors('field a = $("h1") | text | required') == []

    def test_unknown_operator(self) -> None:
        errs = self.check_errors("field a = @self | frobnicate")
        assert any("unknown operator 'frobnicate'" in e for e in errs)

    def test_wrong_arity(self) -> None:
        errs = self.check_errors('field a = @self | attr("x", "y")')
        assert any("attr takes 1 arg(s), got 2" in e for e in errs)

    def test_duplicate_names(self) -> None:
        errs = self.check_errors("field a = @self | text field a = @self | text")
        assert any("duplicate name 'x.a'" in e for e in errs)

    def test_keep_targets_undeclared_name(self) -> None:
        errs = self.check_errors('block b = $("li") { keep ghost exists }')
        assert any("keep targets undeclared 'ghost'" in e for e in errs)

    def test_keep_bad_regex(self) -> None:
        errs = self.check_errors('field a = @self | text keep a matches "["')
        assert any("bad regex" in e for e in errs)

    def test_required_and_optional_conflict(self) -> None:
        errs = self.check_errors("field a = @self | text | required | optional")
        assert any("both required and optional" in e for e in errs)


class TestCompileRule:
    def test_compile_returns_program(self) -> None:
        assert compile_rule(MINIMAL).name == "min"

    def test_compile_raises_on_static_errors(self) -> None:
        with pytest.raises(HxlError, match="static check failed"):
            compile_rule('extract "x" { field a = @self | frobnicate }')

    @pytest.mark.parametrize("fixture", ["estadao-article.hxl", "estadao.hxl"])
    def test_real_rules_compile(self, fixture: str) -> None:
        prog = compile_rule((FIXTURES / fixture).read_text(encoding="utf-8"))
        assert prog.base == "https://www.estadao.com.br/"
