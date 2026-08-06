"""Per-URL refetch scheduling: cron expressions and durable schedule state.

This module is deliberately dependency-free. ``tests/test_architecture.py``
forbids framework and driver imports under ``src/domain``, and a scheduler is
exactly the kind of component that attracts them, so the standard 5-field cron
grammar is parsed here in pure Python rather than delegated to a library.

Scheduling semantics that callers depend on:

* A schedule stores an absolute ``next_run_at``. Due-ness is a comparison, not
  a recomputation, so a restarted worker reaches the same verdict.
* ``mark_run`` advances relative to the *current instant*, never relative to the
  slot that was just served. A worker offline for seven hours therefore performs
  one catch-up fetch instead of replaying every missed slot.
* Every fetch attempt is recorded as its own :class:`ScheduleRun`, including
  attempts whose HTML turned out to be byte-identical to a prior body.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

__all__ = [
    "CronExpression",
    "InvalidCronExpression",
    "RefetchSchedule",
    "ScheduleRun",
    "ScheduleRunOutcome",
]

# A cron search that has not matched within four years has no match at all:
# the only calendar cycle longer than a year is the 4-year leap rule, so
# impossible dates such as "Feb 30" terminate instead of spinning forever.
_MAX_SEARCH_DAYS = 366 * 4

_FIELD_BOUNDS: tuple[tuple[str, int, int], ...] = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day-of-month", 1, 31),
    ("month", 1, 12),
    ("day-of-week", 0, 7),
)


class InvalidCronExpression(ValueError):
    """Raised when a cron expression is malformed or out of range."""


def _parse_field(raw: str, name: str, low: int, high: int) -> frozenset[int]:
    """Expand one comma-separated cron field into its explicit value set."""
    if not raw:
        raise InvalidCronExpression(f"Empty {name} field")

    values: set[int] = set()
    for term in raw.split(","):
        body, _, step_text = term.partition("/")
        if step_text == "" and "/" in term:
            raise InvalidCronExpression(f"Missing step in {name} field: {term!r}")

        step = 1
        if step_text:
            if not step_text.isdigit():
                raise InvalidCronExpression(f"Invalid step in {name} field: {term!r}")
            step = int(step_text)
            if step < 1:
                raise InvalidCronExpression(f"Step must be >= 1 in {name} field: {term!r}")

        if body == "*":
            start, end = low, high
        elif "-" in body.lstrip("-"):
            start_text, _, end_text = body.partition("-")
            if not (start_text.isdigit() and end_text.isdigit()):
                raise InvalidCronExpression(f"Invalid range in {name} field: {term!r}")
            start, end = int(start_text), int(end_text)
            if start > end:
                raise InvalidCronExpression(f"Inverted range in {name} field: {term!r}")
        else:
            if not body.isdigit():
                raise InvalidCronExpression(f"Invalid value in {name} field: {term!r}")
            start = end = int(body)

        if start < low or end > high:
            raise InvalidCronExpression(
                f"{name} value out of range [{low}-{high}] in {term!r}"
            )
        values.update(range(start, end + 1, step))

    if not values:
        raise InvalidCronExpression(f"No values matched in {name} field: {raw!r}")
    return frozenset(values)


@dataclass(frozen=True)
class CronExpression:
    """An immutable, pre-expanded standard 5-field cron expression."""

    source: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> CronExpression:
        """Parse ``minute hour day-of-month month day-of-week``."""
        if not expression or not expression.strip():
            raise InvalidCronExpression("Cron expression must not be empty")

        fields = expression.split()
        if len(fields) != 5:
            raise InvalidCronExpression(
                f"Cron expression must have exactly 5 fields, got {len(fields)}: {expression!r}"
            )

        parsed = [
            _parse_field(field, name, low, high)
            for field, (name, low, high) in zip(fields, _FIELD_BOUNDS, strict=True)
        ]
        # Cron treats both 0 and 7 as Sunday.
        days_of_week = frozenset(0 if day == 7 else day for day in parsed[4])

        return cls(
            source=" ".join(fields),
            minutes=parsed[0],
            hours=parsed[1],
            days_of_month=parsed[2],
            months=parsed[3],
            days_of_week=days_of_week,
            dom_restricted=fields[2] != "*",
            dow_restricted=fields[4] != "*",
        )

    def __str__(self) -> str:
        return self.source

    def matches(self, moment: datetime) -> bool:
        """Report whether ``moment`` falls on a firing minute."""
        if moment.minute not in self.minutes or moment.hour not in self.hours:
            return False
        if moment.month not in self.months:
            return False

        # Python's Monday=0 differs from cron's Sunday=0.
        dow_match = ((moment.weekday() + 1) % 7) in self.days_of_week
        dom_match = moment.day in self.days_of_month

        # Standard cron: when both day fields are restricted the match is a
        # union; when only one is restricted the other must not veto it.
        if self.dom_restricted and self.dow_restricted:
            return dom_match or dow_match
        if self.dom_restricted:
            return dom_match
        if self.dow_restricted:
            return dow_match
        return True

    def next_after(self, moment: datetime) -> datetime | None:
        """Return the first firing time strictly after ``moment``, if any."""
        cursor = _as_utc(moment).replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = cursor + timedelta(days=_MAX_SEARCH_DAYS)

        while cursor <= limit:
            if cursor.month not in self.months:
                cursor = _advance_month(cursor)
                continue
            if not self._day_matches(cursor):
                cursor = (cursor + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if cursor.hour not in self.hours:
                cursor = (cursor + timedelta(hours=1)).replace(minute=0)
                continue
            if cursor.minute in self.minutes:
                return cursor
            cursor += timedelta(minutes=1)
        return None

    def _day_matches(self, moment: datetime) -> bool:
        dow_match = ((moment.weekday() + 1) % 7) in self.days_of_week
        dom_match = moment.day in self.days_of_month
        if self.dom_restricted and self.dow_restricted:
            return dom_match or dow_match
        if self.dom_restricted:
            return dom_match
        if self.dow_restricted:
            return dow_match
        return True


def _advance_month(moment: datetime) -> datetime:
    """Jump to midnight on the first day of the following month."""
    if moment.month == 12:
        return moment.replace(year=moment.year + 1, month=1, day=1, hour=0, minute=0)
    return moment.replace(month=moment.month + 1, day=1, hour=0, minute=0)


def _as_utc(moment: datetime) -> datetime:
    """Interpret naive datetimes as UTC so comparisons never raise."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


class ScheduleRunOutcome(StrEnum):
    """Terminal classification of one scheduled fetch attempt."""

    CAPTURED = "captured"
    FAILED = "failed"


@dataclass(frozen=True)
class ScheduleRun:
    """One independent, append-only record of a scheduled fetch attempt."""

    schedule_id: int
    capture_id: int | None
    content_id: int | None
    outcome: ScheduleRunOutcome
    started_at: datetime
    unchanged: bool = False
    error_code: str | None = None
    message: str | None = None
    id: int | None = None

    @classmethod
    def captured(
        cls,
        *,
        schedule_id: int,
        capture_id: int,
        content_id: int,
        started_at: datetime,
        unchanged: bool = False,
    ) -> ScheduleRun:
        """Record a successful fetch, optionally reusing an unchanged body."""
        return cls(
            schedule_id=schedule_id,
            capture_id=capture_id,
            content_id=content_id,
            outcome=ScheduleRunOutcome.CAPTURED,
            started_at=_as_utc(started_at),
            unchanged=unchanged,
        )

    @classmethod
    def failed(
        cls,
        *,
        schedule_id: int,
        capture_id: int | None,
        started_at: datetime,
        error_code: str,
        message: str | None = None,
    ) -> ScheduleRun:
        """Record a fetch that never produced storable content."""
        return cls(
            schedule_id=schedule_id,
            capture_id=capture_id,
            content_id=None,
            outcome=ScheduleRunOutcome.FAILED,
            started_at=_as_utc(started_at),
            error_code=error_code,
            message=message,
        )


@dataclass(frozen=True)
class RefetchSchedule:
    """A durable instruction to recapture one URL on a cron cadence."""

    url: str
    cron: CronExpression
    next_run_at: datetime | None
    enabled: bool = True
    last_run_at: datetime | None = None
    id: int | None = None

    @classmethod
    def create(cls, *, url: str, cron: str, now: datetime) -> RefetchSchedule:
        """Validate a new schedule and compute its first firing time."""
        normalized = url.strip()
        if not normalized:
            raise ValueError("Schedule url must not be blank")
        if not normalized.lower().startswith(("http://", "https://")):
            raise ValueError("Schedule url must use the http or https scheme")

        parsed = CronExpression.parse(cron)
        return cls(
            url=normalized,
            cron=parsed,
            next_run_at=parsed.next_after(_as_utc(now)),
        )

    def is_due(self, now: datetime) -> bool:
        """Report whether this schedule should fire at or before ``now``."""
        if not self.enabled or self.next_run_at is None:
            return False
        return _as_utc(now) >= _as_utc(self.next_run_at)

    def mark_run(self, now: datetime) -> RefetchSchedule:
        """Record a fetch at ``now`` and arm the next slot after that instant."""
        moment = _as_utc(now)
        return replace(self, last_run_at=moment, next_run_at=self.cron.next_after(moment))

    def disable(self) -> RefetchSchedule:
        """Pause the schedule without discarding its history."""
        return replace(self, enabled=False, next_run_at=None)

    def enable(self, *, now: datetime) -> RefetchSchedule:
        """Resume a paused schedule, re-arming relative to ``now``."""
        return replace(self, enabled=True, next_run_at=self.cron.next_after(_as_utc(now)))

    def with_cron(self, cron: str, *, now: datetime) -> RefetchSchedule:
        """Retarget the cadence and recompute the next firing time."""
        parsed = CronExpression.parse(cron)
        next_run = parsed.next_after(_as_utc(now)) if self.enabled else None
        return replace(self, cron=parsed, next_run_at=next_run)
