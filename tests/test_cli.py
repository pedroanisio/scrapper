import json
from unittest.mock import MagicMock

import pytest

from src.cli import main


def test_cli_lists_stored_content_as_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = MagicMock()
    database.list_all_content.return_value = [
        (1, "https://example.com", "<p>Hello</p>"),
    ]
    monkeypatch.setattr("src.cli.DatabaseFactory.from_settings", lambda _settings: database)

    assert main(["content"]) == 0

    assert json.loads(capsys.readouterr().out) == [
        {"content": "<p>Hello</p>", "content_id": 1, "url": "https://example.com"}
    ]
    database.close.assert_called_once_with()


def test_cli_lists_extracted_text_pretty_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = MagicMock()
    database.get_all_extracted_texts.return_value = [(2, "https://example.com", "Hello")]
    monkeypatch.setattr("src.cli.DatabaseFactory.from_settings", lambda _settings: database)

    assert main(["text", "--pretty"]) == 0

    output = capsys.readouterr().out
    assert "\n  {" in output
    assert json.loads(output) == [
        {"content_id": 2, "text_content": "Hello", "url": "https://example.com"}
    ]
    database.close.assert_called_once_with()


def test_cli_reports_database_error_and_still_closes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = MagicMock()
    database.list_all_content.side_effect = RuntimeError("database unavailable")
    monkeypatch.setattr("src.cli.DatabaseFactory.from_settings", lambda _settings: database)

    assert main(["content"]) == 1

    assert "database unavailable" in capsys.readouterr().err
    database.close.assert_called_once_with()
