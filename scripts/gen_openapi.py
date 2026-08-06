"""Generate the committed OpenAPI contract from the application schema."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

from src.app import create_app
from src.config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENAPI_PATH = REPO_ROOT / "docs" / "api" / "openapi.json"


def package_version() -> str:
    """Read the release version from the packaging source of truth."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(project["project"]["version"])


def openapi_text() -> str:
    """Render a deterministic OpenAPI document without external I/O."""
    application = create_app(Settings(app_version=package_version(), _env_file=None))
    return json.dumps(application.openapi(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    check_only = "--check" in (argv if argv is not None else sys.argv[1:])
    rendered = openapi_text()
    current = OPENAPI_PATH.read_text(encoding="utf-8") if OPENAPI_PATH.exists() else None
    if check_only:
        if current != rendered:
            print("DRIFT: docs/api/openapi.json is out of sync — run `make docs-gen`")
            return 1
        print("Saved OpenAPI document is in sync with the FastAPI schema")
        return 0
    OPENAPI_PATH.parent.mkdir(parents=True, exist_ok=True)
    OPENAPI_PATH.write_text(rendered, encoding="utf-8")
    print(f"Regenerated {OPENAPI_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
