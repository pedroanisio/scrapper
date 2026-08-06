import sqlite3

import pytest

from src.db.sqlite_db import SQLiteDB


def test_sqlite_store_and_retrieve_scraps(sqlite_db: SQLiteDB) -> None:
    first_id = sqlite_db.store_scrap("https://example.com/one", "<h1>Hello</h1>")
    second_id = sqlite_db.store_scrap("https://example.com/two", "<h1>Hello</h1>")

    assert first_id == 1
    assert second_id == 2
    assert sqlite_db.store_scrap("https://example.com/one", "<h1>Hello</h1>") is None
    assert sqlite_db.get_html_content(first_id) == "<h1>Hello</h1>"
    assert sqlite_db.get_html_content(999) is None
    assert sqlite_db.get_scrap_url(second_id) == "https://example.com/two"
    assert sqlite_db.get_scrap_url(999) is None


def test_sqlite_search_and_pagination_are_stable(sqlite_db: SQLiteDB) -> None:
    sqlite_db.store_scrap("https://example.com/a", "A")
    sqlite_db.store_scrap("https://other.test/b", "B")
    sqlite_db.store_scrap("https://example.com/c", "C")

    first_page = sqlite_db.get_all_scraps(page=1, per_page=2)
    second_page = sqlite_db.get_all_scraps(page=2, per_page=2)

    assert [row[1] for row in first_page] == [
        "https://example.com/a",
        "https://other.test/b",
    ]
    assert [row[1] for row in second_page] == ["https://example.com/c"]
    assert sqlite_db.count_scraps() == 3
    assert sqlite_db.count_scraps("example.com") == 2
    assert len(sqlite_db.search_scrap_by_url("example.com", 1, 10)) == 2
    assert len(sqlite_db.get_scrap_by_url("https://other.test/b", 1, 10)) == 1


def test_sqlite_extracted_text_is_upserted_and_listed(sqlite_db: SQLiteDB) -> None:
    content_id = sqlite_db.store_scrap("https://example.com", "<p>Hello</p>")
    assert content_id is not None

    sqlite_db.store_extracted_text(content_id, "Hello")
    sqlite_db.store_extracted_text(content_id, "Hello, updated")

    assert sqlite_db.get_extracted_text(content_id) == "Hello, updated"
    assert sqlite_db.get_extracted_text(999) is None
    assert sqlite_db.get_text_content_by_url("https://example.com") == "Hello, updated"
    assert sqlite_db.get_text_content_by_url("https://missing.test") is None
    assert sqlite_db.list_all_content() == [(content_id, "https://example.com", "<p>Hello</p>")]
    assert sqlite_db.get_all_extracted_texts() == [
        (content_id, "https://example.com", "Hello, updated")
    ]


def test_sqlite_close_releases_connection(sqlite_db: SQLiteDB) -> None:
    sqlite_db.close()

    with pytest.raises(sqlite3.ProgrammingError):
        sqlite_db.count_scraps()


def test_sqlite_admin_summaries_and_extracted_count(sqlite_db: SQLiteDB) -> None:
    first = sqlite_db.store_scrap("https://example.com/a", "A")
    second = sqlite_db.store_scrap("https://other.test/b", "B")
    assert first is not None and second is not None
    sqlite_db.store_extracted_text(first, "text a")

    summaries = sqlite_db.list_scrap_summaries(page=1, per_page=10)
    assert [row[0] for row in summaries] == [second, first]
    assert summaries[0][4] is False
    assert summaries[1][4] is True

    filtered = sqlite_db.list_scrap_summaries(page=1, per_page=10, url_contains="example.com")
    assert [row[0] for row in filtered] == [first]
    assert sqlite_db.list_scrap_summaries(page=2, per_page=10) == []
    assert sqlite_db.count_extracted_texts() == 1


def test_sqlite_get_and_delete_scrap_by_id(sqlite_db: SQLiteDB) -> None:
    content_id = sqlite_db.store_scrap("https://example.com", "<p>Hi</p>")
    assert content_id is not None
    sqlite_db.store_extracted_text(content_id, "Hi")

    row = sqlite_db.get_scrap_by_id(content_id)
    assert row is not None
    assert row[0] == content_id
    assert row[1] == "https://example.com"
    assert row[2] == "<p>Hi</p>"
    assert sqlite_db.get_scrap_by_id(999) is None

    assert sqlite_db.delete_scrap(content_id) is True
    assert sqlite_db.delete_scrap(content_id) is False
    assert sqlite_db.get_extracted_text(content_id) is None
    assert sqlite_db.count_scraps() == 0
