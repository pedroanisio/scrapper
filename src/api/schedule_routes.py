"""REST surface for per-URL refetch schedule management.

Thin adapter over the schedule repository: handlers translate domain errors to
HTTP statuses and hold no scheduling logic themselves. Actually firing the
schedules is the scheduler worker's job (src/workers/scheduler_worker.py), so
these endpoints never block on a capture.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.concurrency import run_in_threadpool

from src.api.routes import DatabaseDependency
from src.api.schedule_schemas import (
    ScheduleCreateRequest,
    ScheduleListResponse,
    ScheduleResponse,
    ScheduleRunListResponse,
    ScheduleRunResponse,
    ScheduleUpdateRequest,
)
from src.db.schedule_repositories import (
    DuplicateSchedule,
    PostgresScheduleRepository,
    SqliteScheduleRepository,
    build_schedule_repository,
    ensure_schedule_schema,
)
from src.domain.schedule import RefetchSchedule

router = APIRouter()

ScheduleRepo = SqliteScheduleRepository | PostgresScheduleRepository


def get_schedule_repository(database: DatabaseDependency) -> ScheduleRepo:
    """Build a repository sharing the request-scoped adapter connection.

    The schema call is idempotent and keeps the scheduler self-contained: a
    deployment gains the tables by using the endpoints, with no separate
    migration step to forget.
    """
    ensure_schedule_schema(database)
    return build_schedule_repository(database)


RepositoryDependency = Annotated[ScheduleRepo, Depends(get_schedule_repository)]


@router.post(
    "/schedules",
    response_model=ScheduleResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["schedules"],
)
async def create_schedule(
    request: ScheduleCreateRequest, repository: RepositoryDependency
) -> ScheduleResponse:
    """Schedule a URL for recurring recapture on a cron cadence."""
    try:
        schedule = RefetchSchedule.create(url=request.url, cron=request.cron, now=datetime.now(UTC))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        stored = await run_in_threadpool(repository.add, schedule)
    except DuplicateSchedule as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ScheduleResponse.from_schedule(stored)


@router.get("/schedules", response_model=ScheduleListResponse, tags=["schedules"])
async def list_schedules(repository: RepositoryDependency) -> ScheduleListResponse:
    """List every configured refetch schedule."""
    schedules = await run_in_threadpool(repository.list_all)
    return ScheduleListResponse(
        schedules=[ScheduleResponse.from_schedule(s) for s in schedules],
        total=len(schedules),
    )


@router.get("/schedules/{schedule_id}", response_model=ScheduleResponse, tags=["schedules"])
async def get_schedule(
    schedule_id: Annotated[int, Path(gt=0)], repository: RepositoryDependency
) -> ScheduleResponse:
    """Return one schedule's current cadence and arming state."""
    schedule = await run_in_threadpool(repository.get, schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return ScheduleResponse.from_schedule(schedule)


@router.patch("/schedules/{schedule_id}", response_model=ScheduleResponse, tags=["schedules"])
async def update_schedule(
    schedule_id: Annotated[int, Path(gt=0)],
    request: ScheduleUpdateRequest,
    repository: RepositoryDependency,
) -> ScheduleResponse:
    """Retarget the cadence and/or pause and resume the schedule."""
    schedule = await run_in_threadpool(repository.get, schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="Schedule not found")

    now = datetime.now(UTC)
    updated = schedule
    if request.cron is not None:
        updated = updated.with_cron(request.cron, now=now)
    if request.enabled is not None and request.enabled != updated.enabled:
        updated = updated.enable(now=now) if request.enabled else updated.disable()

    stored = await run_in_threadpool(repository.save, updated)
    return ScheduleResponse.from_schedule(stored)


@router.delete(
    "/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["schedules"]
)
async def delete_schedule(
    schedule_id: Annotated[int, Path(gt=0)], repository: RepositoryDependency
) -> None:
    """Remove a schedule and its recorded run history."""
    deleted = await run_in_threadpool(repository.delete, schedule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Schedule not found")


@router.get(
    "/schedules/{schedule_id}/runs",
    response_model=ScheduleRunListResponse,
    tags=["schedules"],
)
async def list_schedule_runs(
    schedule_id: Annotated[int, Path(gt=0)],
    repository: RepositoryDependency,
    limit: Annotated[int, Query(gt=0, le=200)] = 50,
) -> ScheduleRunListResponse:
    """Return recent fetch attempts for one schedule, newest first."""
    schedule = await run_in_threadpool(repository.get, schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="Schedule not found")

    runs = await run_in_threadpool(repository.list_runs, schedule_id, limit)
    return ScheduleRunListResponse(
        runs=[ScheduleRunResponse.from_run(run) for run in runs], total=len(runs)
    )
