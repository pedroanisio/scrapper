"""
HXL — HTML eXtraction Language.
A declarative, Turing-incomplete DSL: HTML + rule -> typed JSON record tree.

Architecture (5 stages, each independently testable):
    source -> [1 lex] -> tokens -> [2 parse] -> AST -> [3 check] -> plan
           -> [4 eval against DOM] -> records -> [5 diagnose] -> report
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from bs4.element import Tag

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


# --------------------------------------------------------------------------
# 4. EVALUATOR
# --------------------------------------------------------------------------


@dataclass
class Diag:
    errors: list[str] = dc_field(default_factory=list)
    coverage: dict[str, list[int]] = dc_field(default_factory=dict)  # path -> [hits, total]
    dropped: int = 0
    cardinality: list[str] = dc_field(default_factory=list)
    """`expect` violations. Tracked apart from `errors` so a rule that no longer
    fits the page is distinguishable from a merely incomplete record."""

    def hit(self, path: str, ok: bool) -> None:
        c = self.coverage.setdefault(path, [0, 0])
        c[0] += int(ok)
        c[1] += 1


def _as_text(v: Any) -> Any:
    """Coerce one pipeline value into the string the scalar operators expect.

    BeautifulSoup returns a list (``AttributeValueList``) for multi-valued HTML
    attributes — ``class``, ``rel``, ``headers``, ``accept-charset`` and the
    rest of the HTML5 space-separated set — so ``attr("class")`` yields a list
    while ``attr("href")`` yields a ``str``. Every string operator downstream
    (``trim``, ``match``, ``lower``, ``replace``, ``int``, …) would otherwise
    raise ``TypeError``/``AttributeError`` on the list form.

    Tokens are re-joined with a single space, which is exactly the separator
    the source markup used, so ``class="item ad"`` round-trips to ``"item ad"``.
    Non-string, non-list values pass through untouched for the operators that
    accept them.
    """
    if isinstance(v, str):
        return v
    if isinstance(v, Tag):
        return v.get_text(" ", strip=True)
    if isinstance(v, list):
        return " ".join(_as_text(item) for item in v)
    return v


class Evaluator:
    def __init__(self, prog: Program, soup: BeautifulSoup):
        self.prog, self.soup, self.diag = prog, soup, Diag()

    def run(self) -> dict[str, Any] | None:
        return self.block(self.prog.body, self.soup, self.prog.name)

    # -- record construction -------------------------------------------------
    def block(self, body: list[Decl], ctx: Any, path: str) -> dict[str, Any] | None:
        rec: dict[str, Any] = {}
        guards: list[Keep] = []
        expects: list[Expect] = []
        for node in body:
            if isinstance(node, Field):
                rec[node.name] = self.pipe(node.pipe, ctx, f"{path}.{node.name}")
            elif isinstance(node, Block):
                sub = f"{path}.{node.name}"
                anchors = self.resolve(node.pipe.source, ctx)
                anchors = self.apply_ops(anchors, node.pipe.ops, sub, many=True)
                out = []
                for a in anchors:
                    child = self.block(node.body, a, sub)
                    if child is not None:
                        out.append(child)
                rec[node.name] = out
            elif isinstance(node, Keep):
                guards.append(node)
            elif isinstance(node, Expect):
                expects.append(node)
        # Checked against the SURVIVING record count, after keep-guards ran, so
        # `expect` describes the rule's actual yield rather than its raw matches.
        for e in expects:
            self.check_cardinality(e, rec.get(e.target), path)
        for g in guards:
            v = rec.get(g.target)
            if g.kind == "exists":
                ok = bool(v)
            else:
                assert g.arg is not None  # parser guarantees an argument for "matches"
                ok = bool(v and re.search(g.arg, str(v)))
            if not ok:
                self.diag.dropped += 1
                return None
        return rec

    def check_cardinality(self, e: Expect, value: Any, path: str) -> None:
        """Record an `expect` violation without altering the extracted data."""
        count = len(value) if isinstance(value, list) else 0
        target = f"{path}.{e.target}"
        if e.minimum is not None and count < e.minimum:
            self.report_cardinality(f"{target}: expected at least {e.minimum}, got {count}")
        if e.maximum is not None and count > e.maximum:
            self.report_cardinality(f"{target}: expected at most {e.maximum}, got {count}")

    def report_cardinality(self, message: str) -> None:
        """Publish to both channels: `errors` for visibility, `cardinality` to count."""
        self.diag.cardinality.append(message)
        self.diag.errors.append(message)

    # -- selection -----------------------------------------------------------
    def resolve(self, source: tuple[str, str], ctx: Any) -> list[Any]:
        kind, arg = source
        if kind == "self":
            return [ctx]
        if kind == "axis":
            return [ctx.parent] if arg == "parent" and ctx.parent else []
        if not isinstance(ctx, (Tag, BeautifulSoup)):
            return []
        return list(ctx.select(arg))

    # -- pipeline ------------------------------------------------------------
    def pipe(self, p: Pipeline, ctx: Any, path: str) -> Any:
        vals = self.resolve(p.source, ctx)
        required = any(o.name == "required" for o in p.ops)
        out = self.apply_ops(vals, p.ops, path, many=False)
        self.diag.hit(path, out not in (None, "", []))
        if required and out in (None, "", []):
            self.diag.errors.append(f"{path}: required value missing")
        return out

    def apply_ops(self, vals: list[Any], ops: list[Op], path: str, many: bool) -> Any:
        many = many or any(o.name == "all" for o in ops)
        default_op = next((o for o in ops if o.name == "default"), None)
        for op in ops:
            n, a = op.name, op.args
            if n in ("all", "required", "optional"):
                continue
            if n == "first":
                vals, many = vals[:1], False
                continue
            if n == "closest":
                closest = [self._closest(v, a[0]) for v in vals]
                vals = [v for v in closest if v is not None]
                continue
            if n == "select":
                out: list[Any] = []
                for v in vals:
                    if isinstance(v, (Tag, BeautifulSoup)):
                        out.extend(v.select(a[0]))
                vals = out
                continue
            if n == "reject":  # structural exclusion
                vals = [
                    v
                    for v in vals
                    if not (
                        isinstance(v, Tag) and v.parent is not None and v in v.parent.select(a[0])
                    )
                ]
                continue
            if n == "has":
                vals = [v for v in vals if isinstance(v, Tag) and v.select_one(a[0])]
                continue
            if n == "nonempty":
                vals = [
                    v
                    for v in vals
                    if str(v.get_text(" ", strip=True) if isinstance(v, Tag) else v).strip()
                ]
                continue
            if n == "parent":
                vals = [v.parent for v in vals if getattr(v, "parent", None)]
                continue
            if n == "unique":
                seen: set[str] = set()
                uniq: list[Any] = []
                for v in vals:
                    k = str(v)
                    if k not in seen:
                        seen.add(k)
                        uniq.append(v)
                vals = uniq
                continue
            if n == "join":
                vals = [a[0].join(str(v) for v in vals)]
                many = False
                continue
            mapped = [self.scalar_op(n, a, v) for v in vals]
            vals = [v for v in mapped if v is not None]
        # `default` is a fallback for "value absent", not merely "selection
        # empty": attr()/match()/int() misses yield None and are filtered above,
        # so a pipeline can arrive here empty even though its selection matched.
        # Rescuing only the empty-selection case made `default` unusable after
        # any of those operators.
        if not vals and default_op is not None:
            return [default_op.args[0]] if many else default_op.args[0]
        if many:
            return vals
        return vals[0] if vals else None

    def scalar_op(self, name: str, args: list[str], v: Any) -> Any:
        if name == "text":
            return v.get_text(" ", strip=True) if isinstance(v, Tag) else str(v)
        if name == "raw":
            # Verbatim counterpart to `text`. `text`'s separator and strip are
            # right for prose and destructive for source code: syntax
            # highlighters emit one element per token, so a separator invents
            # spaces inside identifiers and strip erases indentation. `raw`
            # concatenates descendant text exactly as authored.
            return v.get_text() if isinstance(v, Tag) else str(v)
        if name == "html":
            return v.decode_contents() if isinstance(v, Tag) else str(v)
        if name == "attr":
            if not isinstance(v, Tag):
                return None
            raw = v.get(args[0])
            # Normalize here as well as below: a bare `attr("class")` with no
            # operator chained after it must still yield a string, not a list.
            return None if raw is None else _as_text(raw)
        s = _as_text(v)
        if name == "trim":
            return s.strip()
        if name == "collapse":
            return re.sub(r"\s+", " ", s).strip()
        if name == "absolute":
            return urljoin(self.prog.base, s)
        if name == "lower":
            return s.lower()
        if name == "upper":
            return s.upper()
        if name == "replace":
            return s.replace(args[0], args[1])
        if name == "match":
            m = re.search(args[0], s)
            return (m.group(1) if m.groups() else m.group(0)) if m else None
        if name == "default":
            return s if s not in (None, "") else args[0]
        if name == "split":
            return s.split(args[0])
        if name == "int":
            d = re.sub(r"[^\d-]", "", s)
            return int(d) if d else None
        raise HxlError(f"unimplemented operator {name!r}")

    @staticmethod
    def _closest(node: Any, sel: str) -> Tag | None:
        cur = node
        while cur is not None:
            if isinstance(cur, Tag) and cur.parent is not None and cur in cur.parent.select(sel):
                return cur
            cur = cur.parent
        return None


# --------------------------------------------------------------------------
# 5. DRIVER
# --------------------------------------------------------------------------


def compile_rule(src: str) -> Program:
    prog = Parser(lex(src)).parse()
    errs = check(prog)
    if errs:
        raise HxlError("static check failed:\n  " + "\n  ".join(errs))
    return prog


def extract(rule_src: str, html: str) -> tuple[dict[str, Any] | None, Diag]:
    prog = compile_rule(rule_src)
    ev = Evaluator(prog, BeautifulSoup(html, "lxml"))
    return ev.run(), ev.diag


def report(diag: Diag) -> str:
    lines = ["field coverage (hits/total):"]
    for path, (hits, total) in sorted(diag.coverage.items()):
        pct = 100 * hits / total if total else 0
        flag = "  OK" if pct >= 90 else ("WARN" if pct > 0 else "DEAD")
        lines.append(f"  [{flag}] {path:<44} {hits:>4}/{total:<4} {pct:5.1f}%")
    lines.append(f"records dropped by keep-guards: {diag.dropped}")
    # `cardinality` entries are also in `errors`; subtract them so each class of
    # problem is counted once and the two totals stay independently meaningful.
    cardinality = set(diag.cardinality)
    required = [e for e in diag.errors if e not in cardinality]
    lines.append(f"required-field errors: {len(required)}")
    for e in required[:10]:
        lines.append(f"  ! {e}")
    lines.append(f"cardinality errors: {len(diag.cardinality)}")
    for e in diag.cardinality[:10]:
        lines.append(f"  ! {e}")
    return "\n".join(lines)
