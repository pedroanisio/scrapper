from unittest.mock import MagicMock, patch

from src.db.postgres_db import PostgresDB


def make_database() -> tuple[PostgresDB, MagicMock, MagicMock]:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    database = PostgresDB(connection=connection)
    cursor.reset_mock()
    connection.reset_mock()
    return database, connection, cursor


def test_postgres_connects_and_creates_schema() -> None:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value

    with patch("src.db.postgres_db.psycopg.connect", return_value=connection) as connect:
        PostgresDB(
            db_name="scraps",
            user="api",
            password="secret",
            host="postgres",
            port=5433,
        )

    connect.assert_called_once_with(
        dbname="scraps",
        user="api",
        password="secret",
        host="postgres",
        port=5433,
        autocommit=True,
    )
    assert cursor.execute.call_count == 2


def test_postgres_store_scrap_returns_id_or_none() -> None:
    database, _connection, cursor = make_database()
    cursor.fetchone.side_effect = [(7,), None]

    assert database.store_scrap("https://example.com", "content") == 7
    assert database.store_scrap("https://example.com", "content") is None
    assert "ON CONFLICT" in cursor.execute.call_args_list[0].args[0]


def test_postgres_query_methods_return_database_results() -> None:
    database, _connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        ("<h1>Hello</h1>",),
        None,
        ("https://example.com",),
        None,
        ("Extracted",),
        None,
        ("By URL",),
        None,
        (3,),
        (2,),
    ]
    cursor.fetchall.side_effect = [
        [(1, "https://example.com", "A", "timestamp", 1, "hash")],
        [(2, "https://example.com/b", "B", "timestamp", 1, "hash2")],
        [(3, "https://example.com/c", "C", "timestamp", 1, "hash3")],
        [(1, "https://example.com", "A")],
        [(1, "https://example.com", "Extracted")],
    ]

    assert database.get_html_content(1) == "<h1>Hello</h1>"
    assert database.get_html_content(999) is None
    assert database.get_scrap_url(1) == "https://example.com"
    assert database.get_scrap_url(999) is None
    assert database.get_extracted_text(1) == "Extracted"
    assert database.get_extracted_text(999) is None
    assert database.get_text_content_by_url("https://example.com") == "By URL"
    assert database.get_text_content_by_url("https://missing.test") is None
    assert database.count_scraps() == 3
    assert database.count_scraps("example.com") == 2
    assert len(database.get_all_scraps(1, 10)) == 1
    assert len(database.get_scrap_by_url("https://example.com/b", 1, 10)) == 1
    assert len(database.search_scrap_by_url("example.com", 1, 10)) == 1
    assert database.list_all_content() == [(1, "https://example.com", "A")]
    assert database.get_all_extracted_texts() == [(1, "https://example.com", "Extracted")]


def test_postgres_upserts_extracted_text_and_closes() -> None:
    database, connection, cursor = make_database()

    database.store_extracted_text(4, "Text")
    database.close()

    assert "ON CONFLICT" in cursor.execute.call_args.args[0]
    connection.close.assert_called_once_with()


def test_postgres_admin_helpers() -> None:
    database, _connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        (1, "https://example.com", "<h1>A</h1>", "timestamp", 9, "hash"),
        None,
        (4,),
    ]
    cursor.fetchall.side_effect = [
        [(2, "https://example.com/b", "timestamp", 1, False)],
        [(1, "https://example.com", "timestamp", 9, True)],
    ]

    assert database.get_scrap_by_id(1) == (
        1,
        "https://example.com",
        "<h1>A</h1>",
        "timestamp",
        9,
        "hash",
    )
    assert database.get_scrap_by_id(999) is None
    assert database.count_extracted_texts() == 4

    unfiltered = database.list_scrap_summaries(page=1, per_page=10)
    assert unfiltered == [(2, "https://example.com/b", "timestamp", 1, False)]
    assert "LIKE" not in cursor.execute.call_args.args[0]

    filtered = database.list_scrap_summaries(page=1, per_page=10, url_contains="example")
    assert filtered == [(1, "https://example.com", "timestamp", 9, True)]
    assert "LIKE" in cursor.execute.call_args.args[0]


def test_postgres_delete_scrap_reports_row_count() -> None:
    database, _connection, cursor = make_database()

    cursor.rowcount = 1
    assert database.delete_scrap(1) is True
    cursor.rowcount = 0
    assert database.delete_scrap(999) is False
