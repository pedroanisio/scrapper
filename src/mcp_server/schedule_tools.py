"""MCP tools for recurring capture schedules."""

from datetime import UTC, datetime
from typing import Any

from mcp.server.fastmcp import FastMCP

from src.api.schedule_schemas import (
    ScheduleCreateRequest,
    ScheduleResponse,
    ScheduleRunResponse,
    ScheduleUpdateRequest,
)
from src.db.schedule_repositories import build_schedule_repository, ensure_schedule_schema
from src.domain.schedule import RefetchSchedule
from src.mcp_server.tool_support import DatabaseProvider


def register_schedule_tools(server: FastMCP, new_database: DatabaseProvider) -> None:
    """Register recurring-refetch schedule tools."""

    @server.tool()
    def create_schedule(url: str, cron: str) -> dict[str, Any]:
        """Create a recurring URL capture using a standard five-field cron."""
        request = ScheduleCreateRequest(url=url, cron=cron)
        database = new_database()
        try:
            ensure_schedule_schema(database)
            repository = build_schedule_repository(database)
            schedule = RefetchSchedule.create(
                url=request.url,
                cron=request.cron,
                now=datetime.now(UTC),
            )
            stored = repository.add(schedule)
            return ScheduleResponse.from_schedule(stored).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def get_schedule(schedule_id: int) -> dict[str, Any]:
        """Return one recurring capture schedule."""
        database = new_database()
        try:
            ensure_schedule_schema(database)
            schedule = build_schedule_repository(database).get(schedule_id)
            if schedule is None:
                raise LookupError(f"schedule {schedule_id} not found")
            return ScheduleResponse.from_schedule(schedule).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def list_schedules() -> dict[str, Any]:
        """List all recurring capture schedules."""
        database = new_database()
        try:
            ensure_schedule_schema(database)
            schedules = build_schedule_repository(database).list_all()
            rows = [
                ScheduleResponse.from_schedule(schedule).model_dump(mode="json")
                for schedule in schedules
            ]
            return {"schedules": rows, "total": len(rows)}
        finally:
            database.close()

    @server.tool()
    def update_schedule(
        schedule_id: int,
        cron: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Change a schedule's cadence and/or enabled state."""
        request = ScheduleUpdateRequest(cron=cron, enabled=enabled)
        database = new_database()
        try:
            ensure_schedule_schema(database)
            repository = build_schedule_repository(database)
            schedule = repository.get(schedule_id)
            if schedule is None:
                raise LookupError(f"schedule {schedule_id} not found")
            now = datetime.now(UTC)
            updated = schedule
            if request.cron is not None:
                updated = updated.with_cron(request.cron, now=now)
            if request.enabled is not None and request.enabled != updated.enabled:
                updated = updated.enable(now=now) if request.enabled else updated.disable()
            return ScheduleResponse.from_schedule(repository.save(updated)).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def delete_schedule(schedule_id: int) -> dict[str, Any]:
        """Delete a recurring capture schedule and its run history."""
        database = new_database()
        try:
            ensure_schedule_schema(database)
            deleted = build_schedule_repository(database).delete(schedule_id)
            if not deleted:
                raise LookupError(f"schedule {schedule_id} not found")
            return {"deleted": True, "schedule_id": schedule_id}
        finally:
            database.close()

    @server.tool()
    def list_schedule_runs(schedule_id: int, limit: int = 50) -> dict[str, Any]:
        """List recent capture attempts for one recurring schedule."""
        database = new_database()
        try:
            ensure_schedule_schema(database)
            repository = build_schedule_repository(database)
            if repository.get(schedule_id) is None:
                raise LookupError(f"schedule {schedule_id} not found")
            runs = repository.list_runs(schedule_id, limit)
            rows = [ScheduleRunResponse.from_run(run).model_dump(mode="json") for run in runs]
            return {"runs": rows, "total": len(rows)}
        finally:
            database.close()
