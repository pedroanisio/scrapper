import json
import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_VERSION = "2.3.0"


def test_compose_uses_environment_secrets_and_readiness_checks() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()

    assert "aYCbTjrq9SvcLy" not in compose
    assert "version:" not in compose
    assert "${POSTGRES_OWNER_PASSWORD" in compose
    assert "${POSTGRES_RUNTIME_PASSWORD" in compose
    assert "healthcheck:" in compose
    assert "condition: service_healthy" in compose


def test_database_users_wait_for_one_successful_migration_phase() -> None:
    """Every database consumer starts after the owner-only migration container exits."""
    document = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = document["services"]
    migration = services["migrate"]

    assert migration["command"] == ["python", "-m", "src.db.migrate"]
    assert migration["restart"] == "no"
    assert migration["depends_on"]["db"]["condition"] == "service_healthy"
    assert "POSTGRES_OWNER_PASSWORD" in migration["environment"]

    for name in (
        "web",
        "capture_worker",
        "scheduler_worker",
        "scraper_worker",
        "embed_worker",
        "sitemap_worker",
        "outbox_worker",
        "admin",
    ):
        assert services[name]["depends_on"]["migrate"] == {
            "condition": "service_completed_successfully"
        }

    assert (
        "POSTGRES_RUNTIME_PASSWORD" in document["x-data-environment"]["POSTGRES_RUNTIME_PASSWORD"]
    )
    assert "POSTGRES_OWNER_PASSWORD" in services["db"]["environment"]["POSTGRES_PASSWORD"]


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
    capture = compose.split("  capture:\n", 1)[1].split("\n  interaction:\n", 1)[0]

    assert "target: capture" in capture
    assert "POSTGRES_" not in capture
    assert "DATABASE_TYPE" not in capture
    assert "RABBITMQ_URL" not in capture
    assert "ports:" not in capture
    assert "read_only: true" in capture
    assert "cap_drop:\n      - ALL" in capture
    assert "no-new-privileges:true" in capture
    # A PID ceiling must exist — it is what turns a runaway browser into a
    # bounded failure. The value is deliberately not pinned: it scales with
    # CAPTURE_MAX_CONCURRENCY (pids_limit counts threads, ~100 per render), so
    # pinning a constant here would forbid raising render concurrency at all.
    assert "pids_limit:" in capture
    assert "pids_limit: 0" not in capture, "a zero pids_limit is unlimited, not hardened"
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


def test_interaction_image_contains_visible_browser_stack_without_solver() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    entrypoint = (ROOT / "docker/interaction-entrypoint.sh").read_text()

    assert "FROM capture AS interaction" in dockerfile
    for package in ("xvfb", "x11vnc", "novnc", "websockify", "openbox"):
        assert package in dockerfile
    assert "COPY docker/interaction-entrypoint.sh" in dockerfile
    assert "Xvfb :99" in entrypoint
    assert "x11vnc" in entrypoint and "-localhost" in entrypoint
    assert "--token-plugin=TokenFile" in entrypoint
    assert "--token-source=" in entrypoint
    assert "src.interaction_app:app" in entrypoint
    assert "captcha-solver" not in (dockerfile + entrypoint).lower()


def test_compose_wires_hardened_localhost_only_novnc_service() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    interaction = compose.split("  interaction:\n", 1)[1].split("\n  web:\n", 1)[0]
    web = compose.split("  web:\n", 1)[1].split("\n  capture_worker:\n", 1)[0]
    admin = compose.split("  admin:\n", 1)[1].split("\n  db:\n", 1)[0]

    assert "target: interaction" in interaction
    assert '"127.0.0.1:6080:6080"' in interaction
    assert '"5020"' in interaction
    assert "POSTGRES_" not in interaction
    assert "DATABASE_TYPE" not in interaction
    assert "RABBITMQ_URL" not in interaction
    assert "INTERACTION_SERVICE_TOKEN" in interaction
    assert "NOVNC_PUBLIC_URL" in interaction
    assert "NOVNC_TOKEN_FILE" in interaction
    assert "read_only: true" in interaction
    assert "cap_drop:\n      - ALL" in interaction
    assert "no-new-privileges:true" in interaction
    assert "init: true" in interaction
    assert "INTERACTION_SERVICE_URL: http://interaction:5020" in web
    assert "INTERACTION_SERVICE_TOKEN" in web
    assert "INTERACTION_OPERATOR_TOKEN" in web
    assert "INTERACTION_OPERATOR_TOKEN" in admin
    assert "interaction:\n        condition: service_healthy" in web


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
    assert "[2.3.0 migration guide](./docs/migrations/2.3.0-runtime-integrity.md)" in readme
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
    assert "CRAWL_DELAY_SECONDS=5.0" in env_example
    assert "MAX_CONCURRENT_PER_DOMAIN=1" in env_example
    assert "METRICS_DSN=" in env_example
    assert "CRAWL_SLOT_LEASE_SECONDS=120.0" in env_example


def test_every_crawl_policy_consumer_shares_persistent_state() -> None:
    """Pacing state lives in PostgreSQL, so every consumer must reach the same database.

    Crawl turns and per-domain slot leases were once a SQLite file on a shared
    Docker volume, which silently bound all four services to one host. They now
    live in PostgreSQL: the invariant is unchanged (one shared ledger or the
    fleet ignores its own rate limit) but it is carried by the database
    connection, so no service may reintroduce a private file-backed ledger.
    """
    compose = (ROOT / "docker-compose.yml").read_text()
    capture_worker = compose.split("  capture_worker:\n", 1)[1].split("\n  scheduler_worker:\n", 1)[
        0
    ]
    scheduler_worker = compose.split("  scheduler_worker:\n", 1)[1].split(
        "\n  scraper_worker:\n", 1
    )[0]
    scraper_worker = compose.split("  scraper_worker:\n", 1)[1].split("\n  outbox_worker:\n", 1)[0]

    for service in (capture_worker, scheduler_worker, scraper_worker):
        assert "<<: *data-environment" in service, (
            "a crawl-policy consumer no longer inherits the shared database settings"
        )
        assert "CRAWL_LEDGER_PATH" not in service, (
            "the file-backed crawl ledger is gone; pacing state belongs in PostgreSQL"
        )
    for service in (capture_worker, scheduler_worker):
        assert "CRAWL_DELAY_SECONDS" in service
        assert "MAX_CONCURRENT_PER_DOMAIN" in service
        assert "CRAWL_SLOT_LEASE_SECONDS" in service
    assert "crawl_policy_data" not in compose, (
        "the shared host volume is what bound these services to one machine"
    )


def test_capture_workers_scale_horizontally_behind_a_bounded_renderer() -> None:
    """Worker replicas are the throughput lever; the render cap is what makes it safe.

    One capture_worker with prefetch_count=1 serialized every crawl, so a large
    single-domain crawl blocked unrelated domains for its whole duration. The
    fix is replicas — but replicas multiply concurrent renders inside the one
    capture container, whose pids_limit and shm_size are fixed. Both halves must
    therefore stay together: scaling without the cap trades a slow queue for
    BlockingIOError under fork pressure.
    """
    compose = (ROOT / "docker-compose.yml").read_text()
    capture_worker = compose.split("  capture_worker:\n", 1)[1].split("\n  scheduler_worker:\n", 1)[
        0
    ]

    assert "replicas: ${CAPTURE_WORKER_REPLICAS:-4}" in capture_worker, (
        "capture_worker must be replicable, or distinct domains cannot crawl in parallel"
    )

    # Resolved rather than text-matched: the cap is supplied through the
    # x-capture-environment anchor, so reading the service block as raw text
    # would miss it and assert on the wrong thing.
    document = yaml.safe_load(compose)
    capture_environment = document["services"]["capture"]["environment"]
    assert "CAPTURE_MAX_CONCURRENCY" in capture_environment, (
        "the capture service must bound simultaneous renders once workers are replicated"
    )


def test_metrics_aggregates_are_not_file_backed() -> None:
    """Metrics aggregate in PostgreSQL when configured, never on a shared volume."""
    compose = (ROOT / "docker-compose.yml").read_text()

    assert "METRICS_PATH" not in compose, (
        "METRICS_PATH was the SQLite metrics file; the setting is now METRICS_DSN"
    )
    assert "crawl_policy_data" not in compose


def test_saved_openapi_exposes_capture_status_and_current_contract() -> None:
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
    assert {"http_status", "etag", "last_modified"} <= set(schema["properties"])
    assert "/api/schedules" in document["paths"]
    for path in (
        "/api/captures/{capture_id}/interaction-sessions",
        "/api/interaction-sessions/{session_id}",
        "/api/interaction-sessions/{session_id}/resolve",
    ):
        assert path in document["paths"]


def test_docs_gate_covers_config_and_saved_openapi() -> None:
    makefile = (ROOT / "Makefile").read_text()
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()

    assert "scripts/gen_openapi.py --check" in makefile
    assert "make docs-check" in workflow


def test_release_records_have_disclaimer_metadata_and_migration_contract() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    migration = (ROOT / "docs/migrations/2.3.0-runtime-integrity.md").read_text()
    release = (ROOT / "docs/releases/2.3.0.md").read_text()
    architecture = (ROOT / "docs/architecture.md").read_text()

    for document in (changelog, migration, release, architecture):
        assert document.startswith("---\ndisclaimer:")
        assert "generated_by:" in document
    assert "## [2.3.0] - 2026-08-19" in changelog
    for term in (
        "PostgreSQL",
        "POSTGRES_OWNER_PASSWORD",
        "POSTGRES_RUNTIME_PASSWORD",
        "docker compose run --rm migrate",
        "schema_version",
        "Rollback",
        "2.2.0",
    ):
        assert term in migration
    assert "queued → navigating → captured" in architecture
    assert "credential-free capture service" in architecture
    assert "credential-free interaction service" in architecture
    assert "interaction_sessions" in architecture
    assert "awaiting_human" in architecture
    assert "chroot" in architecture and "clone3" in architecture


def test_project_purpose_is_concise_and_declares_non_goals() -> None:
    purpose = (ROOT / "PURPOSE.md").read_text()

    assert purpose.startswith("---\ndisclaimer:")
    for heading in ("## Why", "## How", "## What", "## Who", "## Non-goals"):
        assert heading in purpose
    for boundary in ("authorized", "does not solve or bypass CAPTCHAs", "No language SDK"):
        assert boundary in purpose
    assert len(purpose.split()) < 500


def test_2_3_release_retires_unreleased_migration_drafts() -> None:
    drafts = list((ROOT / "docs/migrations").glob("unreleased-*.md"))

    assert drafts == []
    release = (ROOT / "docs/releases/2.3.0.md").read_text()
    for term in ("atomic", "migration", "runtime role", "500 lines", "RabbitMQ"):
        assert term in release


def test_readme_documents_end_to_end_human_interaction_flow() -> None:
    readme = (ROOT / "README.md").read_text()

    for term in (
        "awaiting_human",
        "X-Interaction-Token",
        "POST /api/captures/{capture_id}/interaction-sessions",
        "POST /api/interaction-sessions/{session_id}/resolve",
        "start_capture_interaction",
        "docs/novnc.md",
    ):
        assert term in readme
    assert "challenge_detected` | `challenge`" not in readme
    assert "does not solve or bypass CAPTCHAs" in readme


def test_novnc_operator_guide_covers_security_usage_and_failure_modes() -> None:
    guide = (ROOT / "docs/novnc.md").read_text()

    for term in (
        "X-Interaction-Token",
        "INTERACTION_SERVICE_TOKEN",
        "INTERACTION_OPERATOR_TOKEN",
        "NOVNC_PUBLIC_URL",
        "start_capture_interaction",
        "resolve_capture_interaction",
        "cancel_capture_interaction",
        "localhost:6080",
        "SSH tunnel",
        "return-once",
        "session-scoped",
        "does not solve or bypass CAPTCHAs",
        "challenge may remain",
    ):
        assert term in guide
    assert "external solver" in guide


def test_mcp_reference_exposes_all_human_interaction_tools() -> None:
    mcp = (ROOT / "docs/mcp.md").read_text()

    for tool in (
        "start_capture_interaction",
        "get_interaction_session",
        "resolve_capture_interaction",
        "cancel_capture_interaction",
    ):
        assert tool in mcp
    for tool in ("start_crawl", "get_crawl", "list_crawl_captures", "cancel_crawl"):
        assert tool in mcp
    assert "thirty-six tools" in mcp
    assert "viewer_url_sensitive" in mcp


def test_project_mcp_config_uses_the_packaged_console_entrypoint() -> None:
    config = json.loads((ROOT / ".mcp.json").read_text())
    server = config["mcpServers"]["scrapper"]

    assert server["command"] == ".venv/bin/scrapper-mcp"
    assert server["args"] == []
    assert 'scrapper-mcp = "src.mcp_server.__main__:main"' in (ROOT / "pyproject.toml").read_text()


def test_project_mcp_config_targets_the_same_database_as_the_stack() -> None:
    """The MCP server runs OUTSIDE compose, so it must be pointed at the stack's DB.

    PostgreSQL is the only backend. This file overrides only the network
    coordinates that differ outside Compose; pydantic-settings reads the
    data-only runtime credentials from `.env`.

    `POSTGRES_HOST` must be a loopback literal, not the compose service name
    `db`, which only resolves inside the Docker network.
    """
    env = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["scrapper"]["env"]

    assert "DATABASE_TYPE" not in env
    assert env["POSTGRES_HOST"] in ("127.0.0.1", "localhost")
    # Credentials are deliberately NOT injected here: unset host variables would
    # expand to the literal "${POSTGRES_PASSWORD}". pydantic-settings reads them
    # from .env, and real env vars take precedence over it.
    assert "POSTGRES_RUNTIME_PASSWORD" not in env
    assert "POSTGRES_OWNER_PASSWORD" not in env


def test_compose_publishes_postgres_on_loopback_for_host_tooling() -> None:
    """The MCP config above is only reachable if `db` actually exposes a port.

    These two facts are separate files and drift independently, so the port
    binding is asserted rather than assumed. Loopback-only: the database must
    not be reachable from off-host.
    """
    compose = (ROOT / "docker-compose.yml").read_text()
    db_block = compose.split("\n  db:\n", 1)[1].split("\n  rabbitmq:", 1)[0]

    assert "127.0.0.1:${POSTGRES_PORT:-5432}:5432" in db_block


def test_mcp_tool_table_documents_every_registered_tool() -> None:
    """R1: a tool added without touching docs/mcp.md is otherwise silent.

    Agents discover capability from the documented table; an undocumented
    tool is invisible, and a documented-but-removed one fails at call time.
    """
    import asyncio

    from src.mcp_server.server import build_server

    registered = {tool.name for tool in asyncio.run(build_server().list_tools())}
    documented = (ROOT / "docs/mcp.md").read_text()

    missing = sorted(name for name in registered if f"`{name}`" not in documented)
    assert not missing, f"MCP tools missing from docs/mcp.md: {missing}"


def test_readme_links_every_document_under_docs() -> None:
    """Every public doc is discoverable; internal directives stay out of user docs."""
    readme = (ROOT / "README.md").read_text()
    manifest = json.loads((ROOT / "docs/public-docs.json").read_text())
    public = set(manifest["public"])
    internal = set(manifest["internal"])
    documents = {path.name for path in (ROOT / "docs").glob("*.md")}

    assert not public & internal
    assert public | internal == documents
    assert "goal-repo.md" in internal
    unlinked = sorted(name for name in public if f"./docs/{name}" not in readme)
    assert not unlinked, f"docs/ files not linked from README.md: {unlinked}"


def test_every_relative_doc_link_resolves() -> None:
    """R2: a renamed file breaks cross-references silently."""
    import re

    broken: list[str] = []
    for doc in [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]:
        for target in re.findall(r"\]\((\.\.?/[^)#]+)\)", doc.read_text()):
            if not (doc.parent / target).exists():
                broken.append(f"{doc.relative_to(ROOT)} -> {target}")
    assert not broken, f"broken relative links: {broken}"


def test_readme_api_table_matches_the_openapi_contract() -> None:
    """Every REST route must appear in the README table with its real path.

    The saved OpenAPI document is already gate-checked against the live
    FastAPI schema, so it is the source of truth here. Without this check a
    new endpoint ships undocumented, and a renamed path parameter leaves the
    README quietly describing a URL that does not exist.
    """
    import re

    spec = json.loads((ROOT / "docs/api/openapi.json").read_text())
    real = {
        (method.upper(), path)
        for path, operations in spec["paths"].items()
        for method in operations
        if method in {"get", "post", "put", "patch", "delete"}
    }
    readme = (ROOT / "README.md").read_text()
    documented = set(re.findall(r"\|\s*`(GET|POST|PUT|PATCH|DELETE)`\s*\|\s*`([^`]+)`", readme))

    undocumented = sorted(f"{m} {p}" for m, p in real - documented)
    assert not undocumented, f"routes missing from the README API table: {undocumented}"

    phantom = sorted(f"{m} {p}" for m, p in documented - real if p.startswith("/api"))
    assert not phantom, f"README documents routes that do not exist: {phantom}"


def test_object_storage_is_wired_with_secrets_healthcheck_and_loopback_publishing() -> None:
    """MinIO holds capture evidence (screenshots, raw bodies) as an S3 surface.

    It follows the same posture as the database: credentials come from the
    environment with no in-repo default, readiness is checked, and the API is
    published on loopback only so the lab never exposes an unauthenticated
    bucket to the network.
    """
    compose = (ROOT / "docker-compose.yml").read_text()

    assert "minio/minio" in compose, "no S3-compatible object storage service"
    # A root password must never carry a usable in-repo default.
    assert "${MINIO_ROOT_PASSWORD:?" in compose
    assert "minio_data:" in compose, "object storage must survive a container rebuild"
    # Published on loopback only, exactly like the database.
    assert "127.0.0.1:${MINIO_API_PORT:-9000}:9000" in compose
    # `mc ready local` is MinIO's own readiness probe and ships inside the
    # server image, so the healthcheck needs no extra tooling.
    assert '["CMD", "mc", "ready", "local"]' in compose
    assert "minio_data:/data" in compose


def test_object_storage_bucket_is_created_before_dependants_start() -> None:
    """An empty MinIO has no bucket; a service writing to a missing bucket
    fails at runtime rather than at boot."""
    compose = (ROOT / "docker-compose.yml").read_text()

    assert "minio_bootstrap:" in compose, "nothing creates the bucket"
    assert "${MINIO_BUCKET:-scrapper-evidence}" in compose


def test_object_storage_credentials_are_documented_in_the_env_example() -> None:
    example = (ROOT / ".env.example").read_text()

    for key in ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD", "MINIO_BUCKET"):
        assert key in example, f"{key} is undocumented"


class TestServicePortsAgreeAcrossEveryDeclaration:
    """A service's listening port and the port its consumers dial must match.

    Each internal port is written in three independent places: the process's
    ``--port`` argument (a Compose ``command`` or an entrypoint script), the
    service's ``expose`` block, and the ``*_SERVICE_URL`` its consumers dial. A
    change to one is silent -- the container starts, the port opens, and the
    caller connects to nothing. Captures then fail with a connection error whose
    cause is two files away.

    Previously each port was asserted as a hardcoded literal
    (``"CAPTURE_SERVICE_URL: http://capture:5010"``). That catches a change, but
    only by failing in the test file too, so the "fix" is to edit the literal and
    the two sides can still be edited apart. These tests derive both sides from
    the deployment files and compare them, so agreement is what is asserted
    rather than a particular number.
    """

    @staticmethod
    def _compose() -> str:
        return (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    @classmethod
    def _listen_ports(cls) -> dict[str, str]:
        """Map each service to the port its process actually binds.

        ``web`` and ``capture`` pass ``--port`` in their Compose ``command``;
        ``interaction`` runs an entrypoint script, so its port is read from there.
        """
        ports: dict[str, str] = {}
        for block in re.split(r"\n(?=  [a-z_]+:\n)", cls._compose()):
            name = re.match(r"\s*([a-z_]+):", block)
            port = re.search(r'"--port",\s*"(\d+)"', block)
            if name and port:
                ports[name.group(1)] = port.group(1)
        entrypoint = (ROOT / "docker" / "interaction-entrypoint.sh").read_text(encoding="utf-8")
        interaction = re.search(r"--port\s+(\d+)", entrypoint)
        assert interaction, "interaction entrypoint no longer names a --port"
        ports["interaction"] = interaction.group(1)
        return ports

    @classmethod
    def _dialled(cls) -> set[tuple[str, str]]:
        """Return every ``(host, port)`` a ``*_SERVICE_URL`` points at."""
        return {
            (host, port)
            for _var, host, port in re.findall(
                r"([A-Z_]+_SERVICE_URL):\s*http://([a-z_]+):(\d+)", cls._compose()
            )
        }

    def test_the_extractors_find_both_sides(self) -> None:
        """Guard the guard: empty sets would make the comparisons vacuous."""
        listens = self._listen_ports()
        dialled = self._dialled()

        assert {"web", "capture", "interaction"} <= set(listens), (
            f"listen-port extractor found only {sorted(listens)}"
        )
        assert len(dialled) >= 2, f"service-URL extractor found only {dialled}"

    def test_every_dialled_port_is_one_a_service_listens_on(self) -> None:
        """The core invariant: nobody dials a port no process binds."""
        listens = self._listen_ports()
        mismatched = [
            (host, port) for host, port in sorted(self._dialled()) if listens.get(host) != port
        ]

        assert not mismatched, (
            "these *_SERVICE_URL entries dial a port the named service does not "
            f"bind: {mismatched}; listening ports are {listens}"
        )

    def test_every_internal_service_exposes_the_port_it_binds(self) -> None:
        """``expose`` documents the container's reachable surface.

        A service that binds 5020 but exposes 5010 is reachable only by accident
        of Compose's default network; the mismatch is a deployment landmine.
        """
        listens = self._listen_ports()
        offenders: list[str] = []
        for block in re.split(r"\n(?=  [a-z_]+:\n)", self._compose()):
            name = re.match(r"\s*([a-z_]+):", block)
            if not name or name.group(1) not in {"capture", "interaction"}:
                continue
            exposed = set(re.findall(r'- "(\d+)"', block))
            bound = listens[name.group(1)]
            if bound not in exposed:
                offenders.append(f"{name.group(1)} binds {bound} but exposes {sorted(exposed)}")

        assert not offenders, "; ".join(offenders)

    def test_the_published_api_port_matches_the_image_default(self) -> None:
        """Compose overrides the Dockerfile ``CMD``; a divergence hides an outage.

        Running the image without Compose (a bare ``docker run``, a Kubernetes
        manifest) uses the Dockerfile's port. If that drifts from the one Compose
        publishes, the same image serves a different port depending on how it was
        started.
        """
        dockerfile_ports = re.findall(r'"--port",\s*"(\d+)"', (ROOT / "Dockerfile").read_text())
        listens = self._listen_ports()

        assert listens["web"] in dockerfile_ports, (
            f"compose runs the API on {listens['web']} but the Dockerfile CMD "
            f"declares {dockerfile_ports}"
        )
        assert listens["capture"] in dockerfile_ports, (
            f"compose runs the capture service on {listens['capture']} but the "
            f"Dockerfile CMD declares {dockerfile_ports}"
        )
