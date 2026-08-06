"""Domain tests for cron parsing and refetch schedule state transitions."""

from datetime import UTC, datetime

import pytest

from src.domain.schedule import (
    CronExpression,
    InvalidCronExpression,
    RefetchSchedule,
    ScheduleRun,
    ScheduleRunOutcome,
)


def at(spec: str) -> datetime:
    """Parse a compact UTC timestamp used throughout these tests."""
    return datetime.fromisoformat(spec).replace(tzinfo=UTC)


class TestCronParsing:
    """Standard 5-field cron: minute hour day-of-month month day-of-week."""

    def test_parses_every_two_hours(self) -> None:
        cron = CronExpression.parse("0 */2 * * *")
        assert cron.minutes == frozenset({0})
        assert cron.hours == frozenset({0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22})

    def test_wildcard_expands_to_full_range(self) -> None:
        cron = CronExpression.parse("* * * * *")
        assert cron.minutes == frozenset(range(60))
        assert cron.hours == frozenset(range(24))
        assert cron.days_of_month == frozenset(range(1, 32))
        assert cron.months == frozenset(range(1, 13))
        assert cron.days_of_week == frozenset(range(7))

    def test_parses_lists_ranges_and_steps(self) -> None:
        cron = CronExpression.parse("0,30 9-17 1,15 */3 1-5")
        assert cron.minutes == frozenset({0, 30})
        assert cron.hours == frozenset({9, 10, 11, 12, 13, 14, 15, 16, 17})
        assert cron.days_of_month == frozenset({1, 15})
        assert cron.months == frozenset({1, 4, 7, 10})
        assert cron.days_of_week == frozenset({1, 2, 3, 4, 5})

    def test_stepped_range_honors_bounds(self) -> None:
        assert CronExpression.parse("10-40/10 * * * *").minutes == frozenset({10, 20, 30, 40})

    def test_sunday_seven_normalizes_to_zero(self) -> None:
        assert CronExpression.parse("0 0 * * 7").days_of_week == frozenset({0})

    def test_expression_round_trips_to_source_text(self) -> None:
        assert str(CronExpression.parse("0 */2 * * *")) == "0 */2 * * *"

    @pytest.mark.parametrize(
        "expression",
        [
            "",
            "   ",
            "0 */2 * *",  # too few fields
            "0 */2 * * * *",  # too many fields
            "60 * * * *",  # minute out of range
            "* 24 * * *",  # hour out of range
            "* * 0 * *",  # day-of-month below 1
            "* * 32 * *",  # day-of-month above 31
            "* * * 13 *",  # month out of range
            "* * * * 8",  # day-of-week out of range
            "abc * * * *",  # non-numeric
            "*/0 * * * *",  # zero step
            "*/-1 * * * *",  # negative step
            "30-10 * * * *",  # inverted range
            "0 */2 * * *extra",  # trailing junk in a field
        ],
    )
    def test_rejects_malformed_expressions(self, expression: str) -> None:
        with pytest.raises(InvalidCronExpression):
            CronExpression.parse(expression)


class TestNextFireTime:
    """`next_after` must return the first strictly-later matching minute."""

    def test_advances_to_next_even_hour(self) -> None:
        cron = CronExpression.parse("0 */2 * * *")
        assert cron.next_after(at("2026-08-06T09:15:00")) == at("2026-08-06T10:00:00")

    def test_is_strictly_after_an_exact_match(self) -> None:
        cron = CronExpression.parse("0 */2 * * *")
        assert cron.next_after(at("2026-08-06T10:00:00")) == at("2026-08-06T12:00:00")

    def test_truncates_sub_minute_precision(self) -> None:
        cron = CronExpression.parse("* * * * *")
        assert cron.next_after(at("2026-08-06T10:00:30")) == at("2026-08-06T10:01:00")

    def test_rolls_over_to_next_day(self) -> None:
        cron = CronExpression.parse("0 */2 * * *")
        assert cron.next_after(at("2026-08-06T23:30:00")) == at("2026-08-07T00:00:00")

    def test_rolls_over_across_year_boundary(self) -> None:
        cron = CronExpression.parse("0 0 1 1 *")
        assert cron.next_after(at("2026-12-31T23:59:00")) == at("2027-01-01T00:00:00")

    def test_day_of_month_and_day_of_week_union(self) -> None:
        # Cron semantics: when both DOM and DOW are restricted, a match on
        # EITHER field fires. 2026-08-10 is a Monday; the 15th is a Saturday.
        cron = CronExpression.parse("0 0 15 * 1")
        assert cron.next_after(at("2026-08-09T12:00:00")) == at("2026-08-10T00:00:00")
        assert cron.next_after(at("2026-08-10T00:00:00")) == at("2026-08-15T00:00:00")

    def test_restricted_dom_with_wildcard_dow_uses_dom_only(self) -> None:
        cron = CronExpression.parse("0 0 15 * *")
        assert cron.next_after(at("2026-08-01T00:00:00")) == at("2026-08-15T00:00:00")

    def test_skips_february_30th_forever_without_hanging(self) -> None:
        # Feb 30 never exists; the search must terminate and report no match.
        cron = CronExpression.parse("0 0 30 2 *")
        assert cron.next_after(at("2026-01-01T00:00:00")) is None

    def test_naive_datetime_is_treated_as_utc(self) -> None:
        cron = CronExpression.parse("0 */2 * * *")
        assert cron.next_after(datetime(2026, 8, 6, 9, 15)) == at("2026-08-06T10:00:00")


class TestRefetchSchedule:
    """A schedule is due when its cron matched at or before now."""

    def test_create_normalizes_and_computes_first_run(self) -> None:
        schedule = RefetchSchedule.create(
            url="https://www.estadao.com.br",
            cron="0 */2 * * *",
            now=at("2026-08-06T09:15:00"),
        )
        assert schedule.url == "https://www.estadao.com.br"
        assert str(schedule.cron) == "0 */2 * * *"
        assert schedule.enabled is True
        assert schedule.next_run_at == at("2026-08-06T10:00:00")
        assert schedule.last_run_at is None

    def test_create_rejects_blank_url(self) -> None:
        with pytest.raises(ValueError, match="url"):
            RefetchSchedule.create(url="   ", cron="0 */2 * * *", now=at("2026-08-06T09:00:00"))

    def test_create_rejects_non_http_scheme(self) -> None:
        with pytest.raises(ValueError, match="http"):
            RefetchSchedule.create(
                url="ftp://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:00:00")
            )

    def test_is_due_only_when_next_run_has_arrived(self) -> None:
        schedule = RefetchSchedule.create(
            url="https://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        )
        assert schedule.is_due(at("2026-08-06T09:59:00")) is False
        assert schedule.is_due(at("2026-08-06T10:00:00")) is True
        assert schedule.is_due(at("2026-08-06T11:00:00")) is True

    def test_disabled_schedule_is_never_due(self) -> None:
        schedule = RefetchSchedule.create(
            url="https://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        ).disable()
        assert schedule.enabled is False
        assert schedule.is_due(at("2026-08-06T23:00:00")) is False

    def test_enable_recomputes_next_run_from_now(self) -> None:
        schedule = RefetchSchedule.create(
            url="https://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        ).disable()
        resumed = schedule.enable(now=at("2026-08-07T15:30:00"))
        assert resumed.enabled is True
        assert resumed.next_run_at == at("2026-08-07T16:00:00")

    def test_mark_run_advances_past_now_not_past_due_time(self) -> None:
        # A worker that was down for 7 hours must not replay every missed slot;
        # it schedules the next slot after the current instant.
        schedule = RefetchSchedule.create(
            url="https://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        )
        advanced = schedule.mark_run(at("2026-08-06T17:05:00"))
        assert advanced.last_run_at == at("2026-08-06T17:05:00")
        assert advanced.next_run_at == at("2026-08-06T18:00:00")

    def test_mark_run_is_monotonic_under_repeated_calls(self) -> None:
        schedule = RefetchSchedule.create(
            url="https://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        )
        first = schedule.mark_run(at("2026-08-06T10:00:00"))
        second = first.mark_run(at("2026-08-06T12:00:00"))
        assert first.next_run_at == at("2026-08-06T12:00:00")
        assert second.next_run_at == at("2026-08-06T14:00:00")

    def test_retarget_cron_recomputes_next_run(self) -> None:
        schedule = RefetchSchedule.create(
            url="https://example.com", cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        )
        retargeted = schedule.with_cron("*/15 * * * *", now=at("2026-08-06T09:15:00"))
        assert str(retargeted.cron) == "*/15 * * * *"
        assert retargeted.next_run_at == at("2026-08-06T09:30:00")


class TestScheduleRun:
    """Each fetch attempt is recorded as its own immutable run row."""

    def test_records_a_captured_run(self) -> None:
        run = ScheduleRun.captured(
            schedule_id=1, capture_id=42, content_id=7, started_at=at("2026-08-06T10:00:00")
        )
        assert run.outcome is ScheduleRunOutcome.CAPTURED
        assert run.capture_id == 42
        assert run.content_id == 7
        assert run.unchanged is False

    def test_records_an_unchanged_run_sharing_a_prior_body(self) -> None:
        run = ScheduleRun.captured(
            schedule_id=1,
            capture_id=43,
            content_id=7,
            started_at=at("2026-08-06T12:00:00"),
            unchanged=True,
        )
        assert run.outcome is ScheduleRunOutcome.CAPTURED
        assert run.unchanged is True
        assert run.content_id == 7

    def test_records_a_failed_run(self) -> None:
        run = ScheduleRun.failed(
            schedule_id=1,
            capture_id=44,
            started_at=at("2026-08-06T14:00:00"),
            error_code="navigation_failed",
            message="timeout",
        )
        assert run.outcome is ScheduleRunOutcome.FAILED
        assert run.content_id is None
        assert run.error_code == "navigation_failed"

    def test_naive_started_at_is_normalized_to_utc(self) -> None:
        run = ScheduleRun.captured(
            schedule_id=1, capture_id=1, content_id=1, started_at=datetime(2026, 8, 6, 10, 0)
        )
        assert run.started_at == at("2026-08-06T10:00:00")

    def test_naive_failed_started_at_is_normalized_to_utc(self) -> None:
        run = ScheduleRun.failed(
            schedule_id=1,
            capture_id=None,
            started_at=datetime(2026, 8, 6, 10, 0),
            error_code="boom",
        )
        assert run.started_at == at("2026-08-06T10:00:00")


class TestCronFieldErrorBranches:
    """Each guard in the field parser reports a distinct, actionable message."""

    @pytest.mark.parametrize(
        ("expression", "match"),
        [
            ("0 */2 * * ,", "Invalid value"),  # an empty comma term
            ("0,,5 * * * *", "Invalid value"),  # empty term between commas
            ("0/ * * * *", "Missing step"),  # trailing slash, no step value
            ("a-b * * * *", "Invalid range"),  # non-numeric range bounds
            ("*/2 * * 13 *", "out of range"),  # month above its bound
        ],
    )
    def test_reports_the_specific_field_defect(self, expression: str, match: str) -> None:
        with pytest.raises(InvalidCronExpression, match=match):
            CronExpression.parse(expression)

    def test_day_of_week_only_restriction_ignores_day_of_month(self) -> None:
        # 2026-08-10 is the first Monday strictly after the 9th.
        cron = CronExpression.parse("0 0 * * 1")
        assert cron.next_after(at("2026-08-09T12:00:00")) == at("2026-08-10T00:00:00")

    def test_an_aware_non_utc_input_is_converted(self) -> None:
        from datetime import timedelta, timezone

        sao_paulo = timezone(timedelta(hours=-3))
        # 06:15 UTC-3 is 09:15 UTC, so the next even UTC hour is 10:00 UTC.
        moment = datetime(2026, 8, 6, 6, 15, tzinfo=sao_paulo)
        assert CronExpression.parse("0 */2 * * *").next_after(moment) == at("2026-08-06T10:00:00")
