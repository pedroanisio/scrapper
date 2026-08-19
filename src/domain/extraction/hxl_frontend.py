"""HXL lexer, abstract syntax tree, parser, and static checker."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

# --------------------------------------------------------------------------
# 1. LEXER
# --------------------------------------------------------------------------

TOKEN_SPEC = [
    ("WS", r"[ \t\r\n]+"),
    ("COMMENT", r"#[^\n]*"),
    ("STRING", r'"(?:[^"\\]|\\.)*"'),
    ("SEL", r"\$\("),
    ("SELF", r"@self"),
    ("AXIS", r"\^[a-z]+"),
    # NUMBER precedes IDENT: both are matched by one alternation pass, and an
    # identifier can never start with a digit, so ordering costs nothing here.
    ("NUMBER", r"\d+"),
    ("IDENT", r"[A-Za-z_][A-Za-z0-9_]*"),
    ("PIPE", r"\|"),
    ("EQ", r"="),
    ("LBRACE", r"\{"),
    ("RBRACE", r"\}"),
    ("LPAREN", r"\("),
    ("RPAREN", r"\)"),
    ("COMMA", r","),
]
MASTER = re.compile("|".join(f"(?P<{n}>{p})" for n, p in TOKEN_SPEC))


@dataclass
class Token:
    kind: str
    value: str
    line: int


class HxlError(Exception):
    pass


def lex(src: str) -> list[Token]:
    toks: list[Token] = []
    pos, line = 0, 1
    while pos < len(src):
        m = MASTER.match(src, pos)
        if not m:
            raise HxlError(f"line {line}: unexpected character {src[pos]!r}")
        kind, text = m.lastgroup, m.group()
        assert kind is not None  # every TOKEN_SPEC alternative is named
        if kind == "STRING":
            # Decode backslash escapes (\n, \t, \", \\) without destroying
            # non-ASCII characters. unicode_escape interprets its input as
            # latin-1, so encoding to UTF-8 first would mojibake every accented
            # literal ("Conteúdo" -> "ConteÃºdo") and silently stop it matching
            # page text. Encoding to latin-1 instead keeps each code point in a
            # single byte, and backslashreplace escapes anything above U+00FF
            # (emoji, CJK) as \uXXXX -- which unicode_escape then restores.
            text = text[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape")
        if kind not in ("WS", "COMMENT"):
            toks.append(Token(kind, text, line))
        line += m.group().count("\n")
        pos = m.end()
    toks.append(Token("EOF", "", line))
    return toks


# --------------------------------------------------------------------------
# 2. AST + PARSER
# --------------------------------------------------------------------------


@dataclass
class Op:
    name: str
    args: list[str]
    line: int


@dataclass
class Pipeline:
    source: tuple[str, str]  # ("sel", css) | ("self", "") | ("axis", name)
    ops: list[Op]
    line: int


@dataclass
class Field:
    name: str
    pipe: Pipeline


@dataclass
class Block:
    name: str
    pipe: Pipeline  # anchor query: one record per matched node
    body: list[Decl]


@dataclass
class Keep:
    target: str
    kind: str  # "exists" | "matches"
    arg: str | None
    line: int


@dataclass
class Expect:
    """A cardinality assertion on a block's yielded record count.

    Guards against the costliest HXL failure mode: a selector that matches the
    wrong NUMBER of nodes still produces structurally valid output, so nothing
    signals that the rule has drifted from the page. `min` catches a selector
    that silently stopped matching; `max` catches one that over-matches (e.g.
    a positional pseudo-class that resolves per-parent rather than globally).

    Distinct from `Keep`: a violation is a defect in the rule's fit to the
    page, not in an individual record, so it never drops data.
    """

    target: str
    minimum: int | None
    maximum: int | None
    line: int


Decl = Field | Block | Keep | Expect


@dataclass
class Program:
    name: str
    base: str
    body: list[Decl]


class Parser:
    def __init__(self, toks: list[Token]):
        self.t, self.i = toks, 0

    def peek(self) -> Token:
        return self.t[self.i]

    def next(self) -> Token:
        tok = self.t[self.i]
        self.i += 1
        return tok

    def expect(self, kind: str) -> Token:
        tok = self.next()
        if tok.kind != kind:
            raise HxlError(f"line {tok.line}: expected {kind}, got {tok.kind} {tok.value!r}")
        return tok

    def parse(self) -> Program:
        kw = self.expect("IDENT")
        if kw.value != "extract":
            raise HxlError(f"line {kw.line}: program must start with 'extract'")
        name = self.expect("STRING").value
        self.expect("LBRACE")
        base: str = ""
        body: list[Decl] = []
        while self.peek().kind != "RBRACE":
            tok = self.peek()
            if tok.kind == "IDENT" and tok.value == "base":
                self.next()
                base = self.expect("STRING").value
            else:
                body.append(self.decl())
        self.expect("RBRACE")
        self.expect("EOF")
        return Program(name, base, body)

    def decl(self) -> Decl:
        kw = self.expect("IDENT")
        if kw.value == "field":
            name = self.expect("IDENT").value
            self.expect("EQ")
            return Field(name, self.pipeline())
        if kw.value == "block":
            name = self.expect("IDENT").value
            self.expect("EQ")
            pipe = self.pipeline()
            self.expect("LBRACE")
            body: list[Decl] = []
            while self.peek().kind != "RBRACE":
                body.append(self.decl())
            self.expect("RBRACE")
            return Block(name, pipe, body)
        if kw.value == "keep":
            target = self.expect("IDENT").value
            pred = self.expect("IDENT").value
            if pred == "exists":
                return Keep(target, "exists", None, kw.line)
            if pred == "matches":
                return Keep(target, "matches", self.expect("STRING").value, kw.line)
            raise HxlError(f"line {kw.line}: unknown predicate {pred!r}")
        if kw.value == "expect":
            return self.expect_decl(kw)
        raise HxlError(f"line {kw.line}: unknown declaration {kw.value!r}")

    def expect_decl(self, kw: Token) -> Expect:
        """Parse `expect <block> min N [max M]` (either bound may come first)."""
        target = self.expect("IDENT").value
        bounds: dict[str, int] = {}
        while self.peek().kind == "IDENT" and self.peek().value in ("min", "max"):
            which = self.next().value
            if which in bounds:
                raise HxlError(f"line {kw.line}: duplicate {which} bound")
            bounds[which] = self.bound(which, kw.line)
        if not bounds:
            raise HxlError(f"line {kw.line}: expect needs a min and/or max bound")
        return Expect(target, bounds.get("min"), bounds.get("max"), kw.line)

    def bound(self, which: str, line: int) -> int:
        """Read one bound; anything but a bare integer is a static error."""
        tok = self.next()
        if tok.kind != "NUMBER":
            raise HxlError(
                f"line {line}: expect bound must be an integer, got {tok.value!r} for {which}"
            )
        return int(tok.value)

    def pipeline(self) -> Pipeline:
        tok = self.next()
        if tok.kind == "SEL":
            src = ("sel", self.expect("STRING").value)
            self.expect("RPAREN")
        elif tok.kind == "SELF":
            src = ("self", "")
        elif tok.kind == "AXIS":
            src = ("axis", tok.value[1:])
        else:
            raise HxlError(f"line {tok.line}: expected a source, got {tok.value!r}")
        ops: list[Op] = []
        while self.peek().kind == "PIPE":
            self.next()
            if self.peek().kind == "SEL":  # $("css") is sugar for select("css")
                tok2 = self.next()
                ops.append(Op("select", [self.expect("STRING").value], tok2.line))
                self.expect("RPAREN")
                continue
            name_tok = self.expect("IDENT")
            args: list[str] = []
            if self.peek().kind == "LPAREN":
                self.next()
                while self.peek().kind != "RPAREN":
                    args.append(self.expect("STRING").value)
                    if self.peek().kind == "COMMA":
                        self.next()
                self.expect("RPAREN")
            ops.append(Op(name_tok.value, args, name_tok.line))
        return Pipeline(src, ops, tok.line)


# --------------------------------------------------------------------------
# 3. STATIC CHECK
# --------------------------------------------------------------------------

OP_ARITY = {
    "text": 0,
    "raw": 0,
    "html": 0,
    "attr": 1,
    "trim": 0,
    "collapse": 0,
    "absolute": 0,
    "lower": 0,
    "upper": 0,
    "replace": 2,
    "match": 1,
    "default": 1,
    "split": 1,
    "join": 1,
    "int": 0,
    "all": 0,
    "first": 0,
    "unique": 0,
    "required": 0,
    "optional": 0,
    "closest": 1,
    "parent": 0,
    "select": 1,
    "reject": 1,
    "has": 1,
    "nonempty": 0,
}


def _unknown_operator_error(name: str, line: int) -> str:
    """Report an unknown operator alongside the vocabulary that would have worked.

    Rejecting the token alone makes authoring an unbounded search: the author
    learns that ``strip`` is wrong but never that ``trim`` exists. The known
    set is derived from :data:`OP_ARITY` so it cannot drift from what the
    evaluator actually dispatches.
    """
    message = f"line {line}: unknown operator {name!r}"
    lowered = name.lower()
    # A camelCase borrowing from another API ("textContent") shares a prefix
    # with the operator meant but scores too low on edit distance to survive
    # difflib's cutoff, so try prefixes before falling back to similarity.
    prefixed = sorted(
        (candidate for candidate in OP_ARITY if lowered.startswith(candidate)),
        key=len,
        reverse=True,
    )
    close = prefixed[:1] or difflib.get_close_matches(lowered, OP_ARITY, n=1, cutoff=0.6)
    if close:
        message += f"; did you mean {close[0]!r}?"
    return f"{message}; known operators: {', '.join(sorted(OP_ARITY))}"


def check(prog: Program) -> list[str]:
    errs: list[str] = []
    seen: set[str] = set()
    blocks: set[str] = set()  # subset of `seen` that are Blocks, for `expect`

    def walk(body: list[Decl], path: str) -> None:
        for node in body:
            if isinstance(node, (Field, Block)):
                key = f"{path}.{node.name}"
                if key in seen:
                    errs.append(f"duplicate name {key!r}")
                seen.add(key)
            if isinstance(node, Field):
                check_pipe(node.pipe)
            elif isinstance(node, Block):
                blocks.add(f"{path}.{node.name}")
                check_pipe(node.pipe)
                walk(node.body, f"{path}.{node.name}")
            elif isinstance(node, Keep):
                if f"{path}.{node.target}" not in seen:
                    errs.append(f"line {node.line}: keep targets undeclared {node.target!r}")
                if node.kind == "matches":
                    assert node.arg is not None  # parser guarantees an argument for "matches"
                    try:
                        re.compile(node.arg)
                    except re.error as e:
                        errs.append(f"line {node.line}: bad regex: {e}")
            elif isinstance(node, Expect):
                key = f"{path}.{node.target}"
                if key not in seen:
                    errs.append(f"line {node.line}: expect targets undeclared {node.target!r}")
                elif key not in blocks:
                    # Cardinality is a property of a block's anchor set. A field
                    # yields one scalar, so a count assertion on it is meaningless.
                    errs.append(f"line {node.line}: expect targets a field {node.target!r}")
                if (
                    node.minimum is not None
                    and node.maximum is not None
                    and node.maximum < node.minimum
                ):
                    errs.append(f"line {node.line}: max {node.maximum} below min {node.minimum}")

    def check_pipe(p: Pipeline) -> None:
        for op in p.ops:
            if op.name not in OP_ARITY:
                errs.append(_unknown_operator_error(op.name, op.line))
            elif len(op.args) != OP_ARITY[op.name]:
                errs.append(
                    f"line {op.line}: {op.name} takes {OP_ARITY[op.name]} arg(s), "
                    f"got {len(op.args)}"
                )
        if any(o.name == "required" for o in p.ops) and any(o.name == "optional" for o in p.ops):
            errs.append(f"line {p.line}: field is both required and optional")

    walk(prog.body, prog.name)
    return errs
