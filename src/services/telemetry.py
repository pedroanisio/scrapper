"""Small structured-logging and metrics primitives with no runtime dependency."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import psycopg

_capture_id: ContextVar[int | None] = ContextVar("capture_id", default=None)


@contextmanager
def capture_context(capture_id: int | None) -> Iterator[None]:
    """Scope log records and downstream calls to one durable capture workflow."""
    token = _capture_id.set(capture_id)
    try:
        yield
    finally:
        _capture_id.reset(token)


def current_capture_id() -> int | None:
    """Return the capture currently associated with this execution context."""
    return _capture_id.get()


class CaptureContextFilter(logging.Filter):
    """Stamp each log record with the capture active when it was emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.capture_id = current_capture_id()
        return True


class JsonLogFormatter(logging.Formatter):
    """Emit stable JSON with a machine-queryable top-level correlation field."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "capture_id": getattr(record, "capture_id", current_capture_id()),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class MetricsRegistry:
    """Thread-safe histogram aggregates rendered in Prometheus text format."""

    def __init__(self, dsn: str | None = None) -> None:
        self._lock = threading.Lock()
        self._count: dict[tuple[str, tuple[tuple[str, str], ...]], int] = defaultdict(int)
        self._sum: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._dsn = dsn or None
        if self._dsn is not None:
            with self._connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS metric_aggregates (
                        name TEXT NOT NULL,
                        labels TEXT NOT NULL,
                        observation_count BIGINT NOT NULL,
                        observation_sum DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (name, labels)
                    )
                    """
                )

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        assert self._dsn is not None
        connection = psycopg.connect(self._dsn, autocommit=True)
        try:
            yield connection
        finally:
            connection.close()

    def observe(self, name: str, value: float, **labels: str) -> None:
        """Record one non-negative duration or size observation."""
        key = (name, tuple(sorted(labels.items())))
        observed = max(0.0, float(value))
        if self._dsn is not None:
            encoded_labels = json.dumps(key[1], separators=(",", ":"))
            with self._connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO metric_aggregates
                        (name, labels, observation_count, observation_sum)
                    VALUES (%s, %s, 1, %s)
                    ON CONFLICT(name, labels) DO UPDATE SET
                        observation_count = metric_aggregates.observation_count + 1,
                        observation_sum =
                            metric_aggregates.observation_sum + excluded.observation_sum
                    """,
                    (name, encoded_labels, observed),
                )
            return
        with self._lock:
            self._count[key] += 1
            self._sum[key] += observed

    def reset(self) -> None:
        """Clear aggregates; intended for isolated tests."""
        if self._dsn is not None:
            with self._connect() as connection, connection.cursor() as cursor:
                cursor.execute("DELETE FROM metric_aggregates")
            return
        with self._lock:
            self._count.clear()
            self._sum.clear()

    @staticmethod
    def _suffix(labels: tuple[tuple[str, str], ...]) -> str:
        if not labels:
            return ""
        encoded = ",".join(
            f'{name}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
            for name, value in labels
        )
        return "{" + encoded + "}"

    def render_prometheus(self) -> str:
        """Render deterministic count/sum series for each observed histogram."""
        if self._dsn is not None:
            with self._connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT name, labels, observation_count, observation_sum
                    FROM metric_aggregates
                    ORDER BY name, labels
                    """
                )
                rows = cursor.fetchall()
            aggregates = [
                (
                    str(name),
                    tuple((str(key), str(value)) for key, value in json.loads(str(labels))),
                    int(count),
                    float(total),
                )
                for name, labels, count, total in rows
            ]
        else:
            with self._lock:
                aggregates = [
                    (name, labels, self._count[(name, labels)], self._sum[(name, labels)])
                    for name, labels in sorted(self._count)
                ]
        lines = [
            line
            for name, labels, count, total in aggregates
            for line in (
                f"{name}_count{self._suffix(labels)} {count}",
                f"{name}_sum{self._suffix(labels)} {total}",
            )
        ]
        return "\n".join(lines) + ("\n" if lines else "")


metrics = MetricsRegistry(os.environ.get("METRICS_DSN"))
