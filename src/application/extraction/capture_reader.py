"""Port + adapter for reading stored captures from the legacy persistence layer."""

from __future__ import annotations

from typing import Protocol

from src.db.database import IDatabase


class CaptureReader(Protocol):  # pragma: no cover - structural typing contract
    """Read-only access to a stored capture's URL and HTML."""

    def get_url(self, content_id: int) -> str | None: ...

    def get_html(self, content_id: int) -> str | None: ...


class DatabaseCaptureReader:
    """CaptureReader over the existing IDatabase adapter."""

    def __init__(self, database: IDatabase) -> None:
        self.database = database

    def get_url(self, content_id: int) -> str | None:
        return self.database.get_scrap_url(content_id)

    def get_html(self, content_id: int) -> str | None:
        return self.database.get_html_content(content_id)
