import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_VERSION = "2.2.0"


def test_compose_uses_environment_secrets_and_readiness_checks() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()

    assert "aYCbTjrq9SvcLy" not in compose
    assert "version:" not in compose
    assert "${POSTGRES_PASSWORD" in compose
    assert "healthcheck:" in compose
    assert "condition: service_healthy" in compose


def test_container_installs_release_package_as_non_root() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert "pip install --no-cache-dir ." in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" not in dockerfile
    assert "COPY --chown=app:app src ./src" in dockerfile
    assert "USER app" in dockerfile
    assert "FROM runtime AS capture" in dockerfile
    assert "chromium-sandbox" in dockerfile
    assert "FROM capture AS capture-test" in dockerfile
    assert "FROM runtime AS final" in dockerfile


def test_admin_templates_are_included_in_built_package() -> None:
    project = (ROOT / "pyproject.toml").read_text()

    assert "[tool.setuptools.package-data]" in project
    assert '"src.admin" = ["templates/*.html"]' in project


def test_readme_has_required_disclaimer_metadata() -> None:
    readme = (ROOT / "README.md").read_text()

    assert readme.startswith("---\ndisclaimer:")
    assert "generated_by:" in readme
    assert "[DISCLAIMER.md](./DISCLAIMER.md)" in readme


def test_capture_safety_release_version_is_aligned() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    package = (ROOT / "src/__init__.py").read_text()
    lock = (ROOT / "uv.lock").read_text()

    assert project["project"]["version"] == EXPECTED_VERSION
    assert f'__version__ = "{EXPECTED_VERSION}"' in package
    assert re.search(rf'name = "scrapper"\nversion = "{re.escape(EXPECTED_VERSION)}"', lock)


def test_compose_propagates_bounded_capture_configuration() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()

    for variable in (
        "BROWSER_HEADLESS",
        "BROWSER_PAGE_LOAD_TIMEOUT",
        "BROWSER_CAPTURE_TIMEOUT",
        "NAVIGATION_RETRIES",
        "NAVIGATION_RETRY_DELAY",
    ):
        assert f"{variable}: ${{{variable}" in compose


def test_capture_service_is_isolated_from_credentials_and_hardened() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    capture = compose.split("  capture:\n", 1)[1].split("\n  web:\n", 1)[0]

    assert "target: capture" in capture
    assert "POSTGRES_" not in capture
    assert "DATABASE_TYPE" not in capture
    assert "RABBITMQ_URL" not in capture
    assert "ports:" not in capture
    assert "read_only: true" in capture
    assert "cap_drop:\n      - ALL" in capture
    assert "no-new-privileges:true" in capture
    assert "pids_limit: 256" in capture
    assert "shm_size: 2gb" in capture
    assert "tmpfs:" in capture
    assert "seccomp=./docker/chromium-seccomp.json" in capture
    assert "seccomp=unconfined" not in capture


def test_chromium_seccomp_profile_preserves_default_deny_and_opens_only_namespaces() -> None:
    profile = json.loads((ROOT / "docker/chromium-seccomp.json").read_text())

    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    chromium_rule = next(
        rule
        for rule in profile["syscalls"]
        if "Chromium 151 namespace sandbox" in rule.get("comment", "")
    )
    assert chromium_rule["action"] == "SCMP_ACT_ALLOW"
    assert set(chromium_rule["names"]) == {"chroot", "clone", "clone3", "unshare"}


def test_async_capture_and_scheduler_workers_are_wired() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    web = compose.split("  web:\n", 1)[1].split("\n  capture_worker:\n", 1)[0]
    capture_worker = compose.split("  capture_worker:\n", 1)[1].split("\n  scheduler_worker:\n", 1)[
        0
    ]
    scheduler_worker = compose.split("  scheduler_worker:\n", 1)[1].split(
        "\n  scraper_worker:\n", 1
    )[0]

    assert "CAPTURE_SERVICE_URL" not in web
    assert "capture:" not in web
    assert "src.workers.capture_worker" in capture_worker
    assert "CAPTURE_SERVICE_URL: http://capture:5010" in capture_worker
    assert "src.workers.scheduler_worker" in scheduler_worker
    assert "CAPTURE_SERVICE_URL: http://capture:5010" in scheduler_worker
    assert "outbox_worker:" in compose
    assert "src.workers.outbox_worker" in compose


def test_final_image_test_runner_targets_real_capture_image() -> None:
    makefile = (ROOT / "Makefile").read_text()
    script = (ROOT / "scripts/run_final_image_tests.sh").read_text()

    assert "test-final-image:" in makefile
    assert "--target capture-test" in script
    assert "SCRAPPER_FINAL_IMAGE_TESTS=1" in script
    assert "seccomp=$PWD/docker/chromium-seccomp.json" in script
    assert "seccomp=unconfined" not in script


def test_readme_documents_lab_posture_outcomes_and_client_surfaces() -> None:
    readme = (ROOT / "README.md").read_text()

    assert "assessing alternatives" in readme
    assert "validating behavior" in readme
    assert "does not solve or bypass CAPTCHAs" in readme
    for outcome in (
        "captured",
        "challenge_detected",
        "blocked_by_policy",
        "navigation_failed",
        "deadline_exceeded",
        "capture_failed",
    ):
        assert f"`{outcome}`" in readme
    assert "[CHANGELOG.md](./CHANGELOG.md)" in readme
    assert "[2.2.0 migration guide](./docs/migrations/2.2.0-durable-capture.md)" in readme
    # An MCP server IS shipped; the README must name it and the surfaces it
    # keeps in step, and must not resurrect the old "no MCP" claim.
    assert "No SDK or MCP server is shipped" not in readme
    assert "No language SDK is shipped" in readme
    assert "[MCP server](./docs/mcp.md)" in readme
    assert "scrapper-mcp" in readme
    assert "GET /api/captures/{capture_id}" in readme
    assert "transactional outbox" in readme
    assert "`202 Accepted`" in readme
    assert "Capture worker (`src.workers.capture_worker`)" in readme
    assert "Scheduler worker (`src.workers.scheduler_worker`)" in readme
    assert "[Scheduler](./docs/scheduler.md)" in readme
    assert "A successful `201`" not in readme
    submission_example = readme.split("Accepted submission example", 1)[1].split(
        "Poll persisted workflow state", 1
    )[0]
    assert '"state": "captured"' not in submission_example
    assert '"state": "queued"' in submission_example


def test_generated_config_examples_cover_p1_runtime_controls() -> None:
    env_example = (ROOT / ".env.example").read_text()

    assert "OUTBOX_POLL_INTERVAL=1.0" in env_example
    assert "OUTBOX_BATCH_SIZE=100" in env_example
    assert "CAPTURE_SERVICE_URL=" in env_example
    assert "CAPTURE_SERVICE_URL=None" not in env_example
    assert "CAPTURE_SERVICE_REQUEST_TIMEOUT=100" in env_example


def test_saved_openapi_exposes_capture_status_and_2_2_0_contract() -> None:
    document = json.loads((ROOT / "docs/api/openapi.json").read_text())

    assert document["info"]["version"] == EXPECTED_VERSION
    assert "/api/captures/{capture_id}" in document["paths"]
    schema = document["components"]["schemas"]["CaptureMetadataResponse"]
    assert {
        "capture_id",
        "state",
        "requested_url",
        "elapsed_seconds",
        "unresolved_resources",
    } <= set(schema["required"])
    assert "/api/schedules" in document["paths"]


def test_docs_gate_covers_config_and_saved_openapi() -> None:
    makefile = (ROOT / "Makefile").read_text()
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()

    assert "scripts/gen_openapi.py --check" in makefile
    assert "make docs-check" in workflow


def test_release_records_have_disclaimer_metadata_and_migration_contract() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    migration = (ROOT / "docs/migrations/2.2.0-durable-capture.md").read_text()
    architecture = (ROOT / "docs/architecture.md").read_text()

    for document in (changelog, migration, architecture):
        assert document.startswith("---\ndisclaimer:")
        assert "generated_by:" in document
    assert "## [2.2.0] - 2026-08-06" in changelog
    for term in (
        "capture_jobs",
        "capture_transitions",
        "outbox_events",
        "GET /api/captures/{capture_id}",
        "CAPTURE_SERVICE_URL",
        "No language SDK is shipped",
        "MCP",
    ):
        assert term in migration
    assert "queued → navigating → captured" in architecture
    assert "credential-free capture service" in architecture
    assert "chroot" in architecture and "clone3" in architecture
