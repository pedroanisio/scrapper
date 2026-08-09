"""HXL authoring resources for the MCP surface.

``create_extractor`` takes ``rule_source`` as an unconstrained string in a
language that shares no syntax with CSS, JSON, jq or XPath, and
``list_extractors`` withholds ``rule_source``. An agent holding only the tool
surface therefore has no path to a rule that compiles: every plausible guess
fails in the lexer, and ``unknown operator`` rejects a token without naming the
alternatives. Tools are the write surface; these resources are the read
surface that makes the write surface usable.

Per the MCP model, resources are the context an agent pulls *before* choosing a
tool call, which is exactly the "learn the grammar, then write the rule" shape
this DSL needs.

Everything here is derived from the compiler's own tables — :data:`OP_ARITY`
above all — so the documentation cannot drift from what the evaluator
dispatches. A hand-transcribed operator list is how a grammar starts lying.
"""

from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import FastMCP

from src.domain.extraction.hxl import OP_ARITY, compile_rule

HXL_GRAMMAR_URI = "hxl://grammar"
HXL_EXAMPLES_URI = "hxl://examples"

# The curated bundle doubles as the few-shot corpus: these rules run in
# production, so they cannot rot into non-compiling examples unnoticed.
HXL_EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "extractors" / "anthropic"

# Arity is enforced by the static checker; showing the call shape is the
# difference between "replace exists" and "replace takes two arguments".
_OPERATOR_NOTES: dict[str, str] = {
    "text": "visible text, whitespace-collapsed with single spaces (prose)",
    "raw": "descendant text exactly as authored, no separator or strip (code)",
    "html": "inner HTML of the matched element",
    "attr": "one attribute as a string; token lists (class, rel) are space-joined",
    "trim": "strip leading and trailing whitespace",
    "collapse": "collapse internal whitespace runs to single spaces",
    "absolute": "resolve a relative URL against the rule's `base`",
    "lower": "lowercase",
    "upper": "uppercase",
    "replace": "literal substring replacement",
    "match": "first regex capture group, or None when it misses",
    "default": "fallback for any absent value; never shadows a real one",
    "split": "split a string on a separator into a list",
    "join": "join a list into one string",
    "int": "parse digits into an integer, or None",
    "all": "keep every match instead of only the first",
    "first": "keep only the first match (the default)",
    "unique": "drop duplicates, preserving order",
    "required": "a record missing this field is dropped and reported",
    "optional": "explicitly allow absence",
    "closest": "walk up to the nearest ancestor matching a selector",
    "parent": "the immediate parent element",
    "select": "narrow the current selection by a selector",
    "reject": "remove nodes matching a selector from the selection",
    "has": "keep only nodes containing a descendant matching a selector",
    "nonempty": "drop empty strings from a list",
}

_ARGUMENT_NAMES: dict[str, tuple[str, ...]] = {
    "attr": ("name",),
    "replace": ("from", "to"),
    "match": ("regex",),
    "default": ("value",),
    "split": ("sep",),
    "join": ("sep",),
    "closest": ("css",),
    "select": ("css",),
    "reject": ("css",),
    "has": ("css",),
}

# A worked rule exercising every construct the parser accepts. It is compiled
# at import time, so it can never drift into an example that fails the very
# tool it teaches.
_WORKED_EXAMPLE = """extract "example.article" {
  base "https://example.com/"

  field title  = $("h1") | text | collapse | required
  field url    = $("meta[property='og:url']") | attr("content")
  field slug   = $("meta[property='og:url']") | attr("content") | match("/([^/]+)$")
  field words  = $("meta[name='wordcount']") | attr("content") | int | default("0")
  field body   = $("div.article p") | reject("p.ad")
               | text | collapse | nonempty | all | join("\\n\\n") | required

  block byline = $("div.authors a") {
    field name    = @self | text | collapse
    field profile = @self | attr("href") | absolute
    keep name exists
  }

  keep title matches ".{4,}"
  expect byline min 1 max 5
}"""


def _operator_reference() -> str:
    """Render the operator table from :data:`OP_ARITY`, never from memory."""
    rows = []
    for name in sorted(OP_ARITY):
        args = _ARGUMENT_NAMES.get(name, ())
        call = f"{name}({', '.join(f'"{arg}"' for arg in args)})" if args else name
        note = _OPERATOR_NOTES.get(name, "")
        rows.append(f"| `{call}` | {OP_ARITY[name]} | {note} |")
    return "\n".join(rows)


def hxl_grammar() -> str:
    """Return the complete HXL reference an agent needs to author a rule."""
    return f"""# HXL — HTML eXtraction Language

A declarative, Turing-incomplete DSL mapping HTML to a typed JSON record tree.
Pass a rule as `rule_source` to `create_extractor` or `update_extractor`.

HXL is **not** CSS, JSON, jq or XPath. A rule that is not wrapped in
`extract "<name>" {{ ... }}` does not compile.

## Shape

```hxl
{_WORKED_EXAMPLE}
```

## Declarations

- `base "<url>"` — resolution root for the `absolute` operator.
- `field <name> = <source> | <op> | <op> ...` — one scalar (or list) per record.
- `block <name> = <anchor> {{ ... }}` — one nested record per matched anchor node.
- `keep <field> exists` / `keep <field> matches "<regex>"` — drop records
  failing the guard.
- `expect <block> min N [max M]` — assert a block's yield. A violation is a
  **cardinality error**: it reports that the rule no longer fits the page and
  never drops data. Counts are taken after `keep` guards run. Use `max` to
  catch over-matching selectors that still emit well-formed records.

## Sources

- `$("<css>")` — a CSS selector.
- `@self` — the enclosing block's anchor node (only inside a `block`).
- `^parent` — an axis relative to the current node.

## Operators ({len(OP_ARITY)} total)

Chain them with `|`. Arity is enforced statically; a wrong count is a
compile error, not a runtime surprise.

| operator | args | meaning |
|---|---|---|
{_operator_reference()}

## Authoring loop

1. `create_extractor` — compile-validates and rejects with line-level detail.
2. `dry_run_extractor(extractor_id, content_id)` — run against a stored
   capture, persisting nothing. Returns records plus a per-field
   `coverage_report` flagging each field `OK`, `WARN` or `DEAD`.
3. A `DEAD` field means the selector matched nothing: fix it before relying on
   the extractor. Coverage is the signal that a rule silently stopped working.

## Worked examples

Read `hxl://examples` for the list, then `hxl://examples/{{name}}` for the
source of any production rule.
"""


def example_names() -> list[str]:
    """Return the available example rule names, sorted."""
    return sorted(path.stem for path in HXL_EXAMPLE_DIR.glob("*.hxl"))


def hxl_example_index() -> str:
    """Return a listing of the example rules and the construct each shows."""
    lines = ["# HXL example rules", "", "Read `hxl://examples/<name>` for the source.", ""]
    for name in example_names():
        source = (HXL_EXAMPLE_DIR / f"{name}.hxl").read_text(encoding="utf-8")
        first = next(
            (
                line.lstrip("# ").strip()
                for line in source.splitlines()
                if line.startswith("#") and line.lstrip("# ").strip()
            ),
            "",
        )
        lines.append(f"- `{name}` — {first}" if first else f"- `{name}`")
    return "\n".join(lines)


def hxl_example(name: str) -> str:
    """Return one example rule's source.

    Raises:
        LookupError: if ``name`` is not an available example. Inventing a rule
            for an unknown name would hand the agent something that never ran.
    """
    path = HXL_EXAMPLE_DIR / f"{name}.hxl"
    # Reject traversal and absent names alike: only curated stems are readable.
    if name not in set(example_names()) or not path.is_file():
        raise LookupError(f"no HXL example named {name!r}; available: {', '.join(example_names())}")
    return path.read_text(encoding="utf-8")


def register_hxl_resources(server: FastMCP) -> None:
    """Register the HXL grammar and example rules as MCP resources."""

    @server.resource(
        HXL_GRAMMAR_URI,
        name="hxl_grammar",
        description=(
            "The HXL grammar: declarations, sources, and the full operator table with "
            "arities. Read this before writing rule_source for create_extractor."
        ),
        mime_type="text/markdown",
    )
    def grammar() -> str:
        return hxl_grammar()

    @server.resource(
        HXL_EXAMPLES_URI,
        name="hxl_examples",
        description="Index of production HXL rules available as worked examples.",
        mime_type="text/markdown",
    )
    def examples() -> str:
        return hxl_example_index()

    # Register each example under its own concrete URI. A templated
    # "hxl://examples/{name}" resource is served only from
    # list_resource_templates(), so an agent enumerating list_resources()
    # would never see the examples exist -- and undiscoverable context is
    # the same defect as absent context.
    for example_name in example_names():
        _register_one_example(server, example_name)

    @server.resource(
        "hxl://examples/{name}",
        name="hxl_example",
        description="Source of one production HXL rule, to imitate when authoring a new one.",
        mime_type="text/plain",
    )
    def example(name: str) -> str:
        return hxl_example(name)


def _register_one_example(server: FastMCP, name: str) -> None:
    """Register a single example under its own concrete, enumerable URI.

    Bound in its own function so each closure captures its own ``name``
    rather than sharing the loop variable.
    """

    @server.resource(
        f"hxl://examples/{name}",
        name=f"hxl_example_{name.replace('-', '_')}",
        description=f"Production HXL rule '{name}', to imitate when authoring a new one.",
        mime_type="text/plain",
    )
    def one_example() -> str:
        return hxl_example(name)


# The grammar teaches by example, so an example that no longer compiles is a
# defect that must surface at import, not in an agent's failed tool call.
compile_rule(_WORKED_EXAMPLE)
