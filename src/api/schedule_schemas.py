"""Pydantic schemas for the refetch schedule management API.

Kept separate from src/api/schemas.py deliberately, following the precedent set
by src/api/extractor_schemas.py: that module is a shared surface with the
capture endpoints and is under concurrent change.

Cron validation happens here so a malformed cadence is a 422 at the transport
boundary rather than a 500 from the domain layer.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from src.domain.schedule import (
    CronExpression,
    InvalidCronExpression,
    RefetchSchedule,
    ScheduleRun,
)


def _validate_cron(value: str) -> str:
    """Reject malformed cron expressions with a caller-actionable message."""
    try:
        return str(CronExpression.parse(value))
    except InvalidCronExpression as exc:
        raise ValueError(f"Invalid cron expression: {exc}") from exc


class ScheduleCreateRequest(BaseModel):
    """Schedule one URL for recurring recapture."""

    url: str = Field(min_length=1, max_length=2048, examples=["https://www.estadao.com.br"])
    cron: str = Field(
        min_length=1,
        max_length=200,
        description="Standard 5-field cron: minute hour day-of-month month day-of-week",
        examples=["0 */2 * * *"],
    )

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.lower().startswith(("http://", "https://")):
            raise ValueError("url must use the http or https scheme")
        return normalized

    @field_validator("cron")
    @classmethod
    def check_cron(cls, value: str) -> str:
        return _validate_cron(value)


class ScheduleUpdateRequest(BaseModel):
    """In-place partial update; only supplied fields change."""

    cron: str | None = Field(default=None, min_length=1, max_length=200)
    enabled: bool | None = None

    @field_validator("cron")
    @classmethod
    def check_cron(cls, value: str | None) -> str | None:
        return None if value is None else _validate_cron(value)


class ScheduleResponse(BaseModel):
    """A stored refetch schedule."""

    id: int
    url: str
    cron: str
    enabled: bool
    next_run_at: datetime | None
    last_run_at: datetime | None

    @classmethod
    def from_schedule(cls, schedule: RefetchSchedule) -> ScheduleResponse:
        assert schedule.id is not None  # persisted schedules always carry ids
        return cls(
            id=schedule.id,
            url=schedule.url,
            cron=str(schedule.cron),
            enabled=schedule.enabled,
            next_run_at=schedule.next_run_at,
            last_run_at=schedule.last_run_at,
        )


class ScheduleListResponse(BaseModel):
    """Every configured schedule."""

    schedules: list[ScheduleResponse]
    total: int


class ScheduleRunResponse(BaseModel):
    """One recorded fetch attempt.

    ``unchanged`` reports that this fetch produced HTML byte-identical to a
    previously stored body: the capture is still an independent record, it just
    shares the stored content instead of duplicating it.
    """

    id: int | None
    capture_id: int | None
    content_id: int | None
    outcome: str
    unchanged: bool
    started_at: datetime
    error_code: str | None
    message: str | None

    @classmethod
    def from_run(cls, run: ScheduleRun) -> ScheduleRunResponse:
        return cls(
            id=run.id,
            capture_id=run.capture_id,
            content_id=run.content_id,
            outcome=run.outcome.value,
            unchanged=run.unchanged,
            started_at=run.started_at,
            error_code=run.error_code,
            message=run.message,
        )


class ScheduleRunListResponse(BaseModel):
    """Recent fetch history for one schedule, newest first."""

    runs: list[ScheduleRunResponse]
    total: int
