"""Which submission surfaces feed which queue.

Regression guard for a stale claim in ``capture_worker.process_capture_job``,
which stated that "REST, MCP, the scheduler, and admin requeue all arrive as
jobs on this queue". Two of those four are wrong: the scheduler calls its
capture gateway directly and never publishes to ``capture_queue``, and admin
requeue re-runs *extraction*, so it targets ``scrape_queue``.

The comment sits directly above the politeness gates and is what a reader uses
to decide where a new rate limit belongs. Believing it would put a gate on a
path the scheduler never takes -- leaving scheduled refetches ungated -- so the
topology is asserted here rather than trusted to prose.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _source(relative: str) -> str:
    return (ROOT / relative).read_text()


class TestCaptureQueueProducers:
    """`enqueue_capture` is the only way onto `capture_queue`."""

    def test_rest_and_mcp_submit_through_the_queue(self) -> None:
        assert "database.enqueue_capture" in _source("src/api/routes.py")
        assert "database.enqueue_capture" in _source("src/mcp_server/capture_tools.py")

    def test_crawl_seed_and_children_use_the_same_boundary(self) -> None:
        crawl = _source("src/application/crawl/use_cases.py")
        # Seed and expansion both go through the ordinary capture path, which is
        # what makes crawl children inherit the shared politeness gates.
        assert crawl.count("database.enqueue_capture") >= 2

    def test_scheduler_never_publishes_to_the_capture_queue(self) -> None:
        """The documented fork: refetch runs its own capture, in-process."""
        scheduler = _source("src/services/scheduler.py")
        assert "enqueue_capture" not in scheduler
        assert "gateway.capture(" in scheduler

    def test_admin_requeue_targets_extraction_not_capture(self) -> None:
        admin = _source("src/admin/scrap_routes.py")
        assert "enqueue_extraction" in admin
        assert "enqueue_capture" not in admin


class TestScrapeQueueIsTheUniversalJoin:
    """Every mode converges on extraction, whatever its capture path was."""

    def test_scheduler_rejoins_by_enqueuing_extraction(self) -> None:
        assert "enqueue_extraction" in _source("src/services/scheduler.py")

    def test_interaction_resolution_rejoins_in_the_same_transaction(self) -> None:
        for adapter in ("src/db/postgres_interactions.py",):
            assert "complete_interaction_session" in _source(adapter)


class TestEveryQueueTopicIsANamedDomainConstant:
    """No producer may name a queue with a bare string literal.

    ``capture_queue`` and ``sitemap_queue`` are already domain constants shared
    by producer and consumer, so a typo is an ImportError at startup. The three
    ``scrape_queue`` producers in the PostgreSQL adapter and its consumer in
    ``scrape_worker`` spelled the topic inline instead, and a queue name is the
    one string where a typo is both silent and total: the row commits, the
    dispatcher publishes to a queue nobody declared, and extraction simply
    stops. Nothing raises and no test fails -- captures just never gain text.

    These tests pin the *mechanism* (one shared symbol), not the spelling, so
    the failure mode cannot return the next time a producer is added.
    """

    #: Every module that names the extraction topic, producer or consumer.
    SCRAPE_TOPIC_MODULES = (
        "src/db/postgres_captures.py",
        "src/db/postgres_events.py",
        "src/db/postgres_interactions.py",
        "src/workers/scrape_worker.py",
    )

    def test_the_extraction_topic_is_defined_once_in_the_domain(self) -> None:
        """The constant lives beside the other two topics, not in an adapter.

        The literal is asserted, not just the symbol: ``scrape_queue`` is a
        wire value shared with queues that already exist in every deployed
        RabbitMQ broker. Renaming the Python constant is free, but changing
        the string it holds strands every message already sitting in the old
        durable queue, so the value itself is a compatibility contract.
        """
        from src.domain.capture_job import SCRAPE_QUEUE_TOPIC

        assert SCRAPE_QUEUE_TOPIC == "scrape_queue"

    def test_no_module_spells_the_extraction_topic_inline(self) -> None:
        """The literal survives only where the constant is bound to it."""
        domain = _source("src/domain/capture_job.py")
        assert domain.count('"scrape_queue"') == 1, (
            "src/domain/capture_job.py must bind the literal exactly once, "
            "on the SCRAPE_QUEUE_TOPIC assignment"
        )

        for module in self.SCRAPE_TOPIC_MODULES:
            source = _source(module)
            assert "'scrape_queue'" not in source and '"scrape_queue"' not in source, (
                f"{module} spells the extraction topic inline; import "
                "SCRAPE_QUEUE_TOPIC from src.domain.capture_job instead"
            )
            assert "SCRAPE_QUEUE_TOPIC" in source, (
                f"{module} names the extraction topic but does not use the shared constant"
            )

    def test_the_consumer_declares_the_queue_it_is_given(self) -> None:
        """A constant nobody passes to declare_queue guards nothing."""
        worker = _source("src/workers/scrape_worker.py")
        assert "declare_queue(SCRAPE_QUEUE_TOPIC, durable=True)" in worker

    def test_all_three_topics_are_distinct(self) -> None:
        """Distinct stages, distinct consumers, therefore distinct topics."""
        from src.domain.capture_job import CAPTURE_QUEUE_TOPIC, SCRAPE_QUEUE_TOPIC
        from src.domain.sitemap import SITEMAP_QUEUE_TOPIC

        topics = (CAPTURE_QUEUE_TOPIC, SCRAPE_QUEUE_TOPIC, SITEMAP_QUEUE_TOPIC)
        assert len(set(topics)) == 3


class TestSitemapQueueOwnsRecursiveXmlDiscovery:
    """Sitemap fan-out is durable work, never nested request-thread concurrency."""

    def test_sitemap_documents_have_a_dedicated_worker_and_topic(self) -> None:
        worker = _source("src/workers/sitemap_worker.py")
        repository = _source("src/db/sitemap_repositories.py")
        assert "declare_queue(SITEMAP_QUEUE_TOPIC, durable=True)" in worker
        assert "SITEMAP_QUEUE_TOPIC" in repository
        assert "ThreadPoolExecutor" not in worker

    def test_compose_deploys_the_sitemap_consumer(self) -> None:
        compose = _source("docker-compose.yml")
        assert "sitemap_worker:" in compose
        assert "src.workers.sitemap_worker" in compose


class TestWorkerCommentMatchesTheTopology:
    """The prose above the politeness gates must not contradict the code."""

    def test_capture_worker_does_not_claim_the_scheduler_uses_this_queue(self) -> None:
        """Scans every docstring and comment, not one function's.

        `capture_worker` defines more than one `process_capture_job`-prefixed
        function, so slicing to "the" docstring silently reads the wrong one
        and passes vacuously.
        """
        worker = _source("src/workers/capture_worker.py")
        lowered = " ".join(worker.split()).lower()

        assert "the scheduler, and admin requeue" not in lowered, (
            "capture_worker claims the scheduler and admin requeue produce jobs on "
            "capture_queue; refetch_and_store bypasses it and admin requeue targets "
            "scrape_queue"
        )


class TestRobotsAppliesOnlyToDiscoveredLinks:
    """Pinning a DELIBERATE asymmetry, not a defect.

    robots.txt gates autonomously discovered links; a directly submitted URL
    (`POST /scrape`, MCP `scrape_url`, a refetch schedule, a resolved
    interaction) is never robots-checked -- the same posture that always
    enqueues an operator's crawl seed. See docs/crawl.md, "robots.txt and
    Crawl-delay".

    Asserted so the asymmetry cannot be silently removed by someone reading it
    as an oversight, and so the behaviour and its documentation stay coupled.
    """

    def test_only_crawl_expansion_consults_robots(self) -> None:
        assert "can_fetch" in _source("src/application/crawl/use_cases.py")
        for direct in (
            "src/api/routes.py",
            "src/mcp_server/capture_tools.py",
            "src/services/scheduler.py",
            "src/application/capture_use_cases.py",
        ):
            assert "can_fetch" not in _source(direct), (
                f"{direct} gained a robots check; direct submissions are "
                "authorized by the operator (docs/crawl.md)"
            )

    def test_the_asymmetry_is_documented_for_non_crawl_modes(self) -> None:
        """Behaviour this surprising must not live only in the code."""
        # Collapsed: the sentence is line-wrapped in the rendered Markdown.
        crawl_doc = " ".join(_source("docs/crawl.md").split())
        assert "robots.txt gates only autonomously discovered links" in crawl_doc
        assert "scrape_url" in crawl_doc

    def test_politeness_is_shared_even_though_robots_is_not(self) -> None:
        """Pacing applies to every fetching mode; only permission differs.

        The two paths apply it in different layers: the queue worker gates each
        job itself, while the scheduler gates inside `RefetchScheduler._fire`
        and its worker only wires the policy in. Both are asserted at the layer
        that actually calls the gate.
        """
        assert "wait_for_turn" in _source("src/workers/capture_worker.py")
        assert "wait_for_turn" in _source("src/services/scheduler.py")
        assert "crawl_policy=get_crawl_policy()" in _source("src/workers/scheduler_worker.py")
