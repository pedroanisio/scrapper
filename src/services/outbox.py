"""Transactional-outbox delivery orchestration."""

import json
import logging

from src.db.database import IDatabase
from src.services.rabbitmq import RabbitMQ
from src.services.telemetry import capture_context

logger = logging.getLogger(__name__)


def _capture_id(payload: str) -> int | None:
    """Extract a valid correlation id without making malformed delivery fatal."""
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    value = parsed.get("capture_id") if isinstance(parsed, dict) else None
    return value if isinstance(value, int) and value > 0 else None


class OutboxDispatcher:
    """Publish pending database events and record durable delivery attempts."""

    def __init__(self, database: IDatabase, publisher: RabbitMQ) -> None:
        self.database = database
        self.publisher = publisher

    async def dispatch_once(self, *, limit: int) -> int:
        """Attempt one bounded batch; return the number published."""
        published = 0
        for event in self.database.list_pending_outbox_events(limit):
            with capture_context(_capture_id(event.payload)):
                try:
                    await self.publisher.publish_message(event.topic, event.payload)
                except Exception as exc:
                    error_code = type(exc).__name__
                    logger.warning("Outbox event %s failed with %s", event.id, error_code)
                    self.database.mark_outbox_failed(event.id, error_code)
                    continue
                self.database.mark_outbox_published(event.id)
                published += 1
        return published
