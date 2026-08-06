"""Operational command-line interface for inspecting persisted captures."""

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any, TextIO

from src.config import settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scrapper", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("content", "List stored HTML captures"),
        ("text", "List extracted text"),
    ):
        subparser = subparsers.add_parser(command, help=help_text)
        subparser.add_argument("--pretty", action="store_true", help="Indent JSON output")
    return parser


def _records(database: IDatabase, command: str) -> list[dict[str, Any]]:
    if command == "content":
        return [
            {"content_id": row[0], "url": row[1], "content": row[2]}
            for row in database.list_all_content()
        ]
    return [
        {"content_id": row[0], "url": row[1], "text_content": row[2]}
        for row in database.get_all_extracted_texts()
    ]


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the CLI and return a process-compatible status code."""
    arguments = build_parser().parse_args(argv)
    output = stdout or sys.stdout
    error_output = stderr or sys.stderr
    database: IDatabase | None = None
    try:
        database = DatabaseFactory.from_settings(settings)
        json.dump(
            _records(database, arguments.command),
            output,
            indent=2 if arguments.pretty else None,
            sort_keys=True,
        )
        output.write("\n")
        return 0
    except Exception as exc:
        print(f"scrapper: {exc}", file=error_output)
        return 1
    finally:
        if database is not None:
            database.close()


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    raise SystemExit(main())
