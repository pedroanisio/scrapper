"""Queue decision guard: durable writes stop at the transactional outbox."""

from pathlib import Path

ADR = Path("docs/adr/0001-retain-rabbitmq-transactional-outbox.md")


def test_queue_architecture_decision_is_recorded() -> None:
    text = ADR.read_text(encoding="utf-8")

    assert text.startswith("---\ndisclaimer:")
    assert "Status: accepted" in text
    assert "Retain RabbitMQ" in text
    assert "sole atomicity boundary" in text
    assert "LISTEN/NOTIFY" in text
    assert "consumer back-pressure" in text
    assert "SQLite" not in text


def test_database_writes_do_not_publish_directly_to_rabbitmq() -> None:
    write_side = [
        Path("src/db/postgres_captures.py"),
        Path("src/db/postgres_events.py"),
        Path("src/db/postgres_interactions.py"),
        Path("src/application/capture_use_cases.py"),
        Path("src/api/routes.py"),
    ]
    combined = "\n".join(path.read_text(encoding="utf-8") for path in write_side)

    assert "publish_message" not in combined
    assert "import pika" not in combined
    assert "import aio_pika" not in combined
    persistence = "\n".join(path.read_text(encoding="utf-8") for path in write_side[:3])
    assert "INSERT INTO outbox_events" in persistence
