"""Architecture invariant: the domain layer stays free of framework and I/O imports."""

import ast
from pathlib import Path

SRC_DOMAIN = Path(__file__).parent.parent / "src" / "domain"

FORBIDDEN = {"fastapi", "flask", "psycopg", "sqlite3", "aio_pika", "selenium", "pika"}


def imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def test_domain_layer_imports_no_frameworks() -> None:
    offenders: list[str] = []
    for path in sorted(SRC_DOMAIN.rglob("*.py")):
        hits = imported_roots(path) & FORBIDDEN
        if hits:
            offenders.append(f"{path.relative_to(SRC_DOMAIN.parent.parent)}: {sorted(hits)}")
    assert not offenders, (
        "Domain purity violated - src/domain must not import frameworks or drivers:\n"
        + "\n".join(offenders)
    )


def test_domain_layer_exists_and_is_scanned() -> None:
    scanned = list(SRC_DOMAIN.rglob("*.py"))
    assert any(p.name == "hxl.py" for p in scanned)
    assert any(p.name == "model.py" for p in scanned)
