"""PostgreSQL adapter facade composed from cohesive persistence domains."""

from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState

from .database import IDatabase
from .postgres_captures import _CAPTURE_COLUMNS, PostgresCaptureMixin
from .postgres_content import _SCRAP_COLUMNS, PostgresContentMixin
from .postgres_events import PostgresEventMixin
from .postgres_interactions import PostgresInteractionMixin

# Public compatibility metadata used by the schema parity guard. The migration
# layer owns enforcement; this tuple keeps the adapter's domain mapping visible
# without allowing runtime construction to execute DDL.
_STATE_CONSTRAINTS: tuple[
    tuple[str, str, type[CaptureState] | type[InteractionState], bool], ...
] = (
    ("capture_jobs", "state", CaptureState, False),
    ("capture_transitions", "from_state", CaptureState, True),
    ("capture_transitions", "to_state", CaptureState, False),
    ("interaction_sessions", "state", InteractionState, False),
)


class PostgresDB(
    PostgresCaptureMixin,
    PostgresInteractionMixin,
    PostgresEventMixin,
    PostgresContentMixin,
    IDatabase,
):
    """PostgreSQL persistence adapter with a DDL-free runtime lifecycle."""


__all__ = [
    "PostgresDB",
    "_CAPTURE_COLUMNS",
    "_SCRAP_COLUMNS",
    "_STATE_CONSTRAINTS",
]
