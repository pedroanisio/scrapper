"""Documentation contracts for the survey remediation release."""

from pathlib import Path


def _read(path: str) -> str:
    return Path(path).read_text()


def test_architecture_documents_runtime_observability_and_queue_decision() -> None:
    architecture = _read("docs/architecture.md")

    for term in (
        "capture_id",
        "GET /health",
        "GET /metrics",
        "capture_render_seconds",
        "crawl_delay_wait_seconds",
        "concurrency_slot_wait_seconds",
        "0001-retain-rabbitmq-transactional-outbox.md",
    ):
        assert term in architecture


def test_scheduler_guide_documents_revalidation_and_worker_safety() -> None:
    scheduler = _read("docs/scheduler.md")

    for term in (
        "If-None-Match",
        "If-Modified-Since",
        "304 Not Modified",
        "FOR UPDATE SKIP LOCKED",
        "SCHEDULER_CLAIM_LEASE_SECONDS",
        "exactly one scheduler worker",
        "max(site Crawl-delay, configured delay)",
    ):
        assert term in scheduler


def test_upgrade_note_documents_forward_only_schema_and_rollback() -> None:
    migration = _read("docs/migrations/unreleased-http-revalidation-and-leases.md")

    for term in (
        "schema_version",
        "http_status",
        "etag",
        "last_modified",
        "claim_token",
        "claimed_until",
        "PostgreSQL",
        "SQLite",
        "Rollback",
    ):
        assert term in migration


def test_dual_track_guide_records_the_contextual_source_limit() -> None:
    guide = _read("docs/dual-track-capture.md")

    assert "contextual" in guide.lower()
    assert "does not justify replacing" in guide.lower()


def test_readme_aligns_usage_configuration_and_upgrade_guidance() -> None:
    readme = _read("README.md")

    for term in (
        "not_modified_without_prior",
        '"http_status": 200',
        '"etag":',
        '"last_modified":',
        "dependency readiness",
        "JSON",
        "SCHEDULER_CLAIM_LEASE_SECONDS",
        "unreleased-http-revalidation-and-leases.md",
    ):
        assert term in readme
    assert "in the separate single-replica scheduler worker" not in readme
    assert "```\n```" not in readme
    api_table = readme.split("| Method | Path | Purpose |", 1)[1].split(
        "Accepted submission example", 1
    )[0]
    assert "<!--" not in api_table


def test_mcp_guide_documents_validator_metadata_and_security_scope() -> None:
    guide = _read("docs/mcp.md")

    for term in (
        "http_status",
        "etag",
        "last_modified",
        "PostgreSQL supports multiple scheduler workers",
        "SQLite",
        "server-side hardening",
        "contextual",
    ):
        assert term in guide


def test_mcp_guide_documents_extractor_mutation_parity_and_consequences() -> None:
    guide = _read("docs/mcp.md")

    for term in (
        "create_extractor",
        "update_extractor",
        "delete_extractor",
        "twenty-seven tools",
        "cascade",
    ):
        assert term in guide
    assert "read-only list, results, dry-run" not in guide
    assert "mutation** (create/update/delete) is deliberately not exposed" not in guide


def test_changelog_records_each_deployed_survey_capability() -> None:
    changelog = _read("CHANGELOG.md")

    for term in (
        "conditional HTTP revalidation",
        "FOR UPDATE SKIP LOCKED",
        "schema_version",
        "correlation",
        "GET /metrics",
        "form controls",
        "registry",
    ):
        assert term in changelog
    assert "scheduler must run as exactly one replica" not in changelog
