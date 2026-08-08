"""Structured correlation logging and dependency-free boundary metrics."""

import json
import logging

from src.services.telemetry import (
    CaptureContextFilter,
    JsonLogFormatter,
    MetricsRegistry,
    capture_context,
)


def test_logging_filter_stamps_capture_id_on_the_record() -> None:
    record = logging.getLogger("scrapper.test").makeRecord(
        "scrapper.test", logging.INFO, __file__, 12, "captured", (), None
    )

    with capture_context(37):
        accepted = CaptureContextFilter().filter(record)

    assert accepted is True
    assert record.capture_id == 37


def test_json_formatter_emits_capture_id_as_a_top_level_field() -> None:
    formatter = JsonLogFormatter()
    with capture_context(37):
        record = logging.getLogger("scrapper.test").makeRecord(
            "scrapper.test",
            logging.INFO,
            __file__,
            12,
            "rendered %s",
            ("page",),
            None,
        )
        payload = json.loads(formatter.format(record))

    assert payload["level"] == "INFO"
    assert payload["logger"] == "scrapper.test"
    assert payload["message"] == "rendered page"
    assert payload["capture_id"] == 37


def test_metrics_registry_renders_labelled_histogram_count_and_sum() -> None:
    registry = MetricsRegistry()
    registry.observe("capture_render_seconds", 1.25, outcome="captured")
    registry.observe("capture_render_seconds", 0.75, outcome="captured")

    rendered = registry.render_prometheus()

    assert 'capture_render_seconds_count{outcome="captured"} 2' in rendered
    assert 'capture_render_seconds_sum{outcome="captured"} 2.0' in rendered


def test_metrics_registry_shares_persistent_aggregates_across_processes(
    postgres_dsn: str, postgres_schema: str
) -> None:
    """Two registries on one DSN aggregate as two worker processes do."""
    storage = f"{postgres_dsn}?options=-csearch_path%3D{postgres_schema}"
    writer = MetricsRegistry(storage)
    reader = MetricsRegistry(storage)

    writer.observe("crawl_delay_wait_seconds", 2.5)
    writer.observe("crawl_delay_wait_seconds", 1.5)

    rendered = reader.render_prometheus()
    assert "crawl_delay_wait_seconds_count 2" in rendered
    assert "crawl_delay_wait_seconds_sum 4.0" in rendered
