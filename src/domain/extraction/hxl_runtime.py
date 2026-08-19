"""HXL evaluator, diagnostics, and compilation driver."""

from __future__ import annotations

import re
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from bs4.element import Tag

from .hxl_frontend import (
    Block,
    Decl,
    Expect,
    Field,
    HxlError,
    Keep,
    Op,
    Parser,
    Pipeline,
    Program,
    check,
    lex,
)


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
