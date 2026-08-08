"""Tests for the crawl admin UI."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from flask.testing import FlaskClient

from src.admin.app import create_app
from src.db.crawl_repositories import PostgresCrawlRepository, ensure_crawl_schema
from src.db.postgres_db import PostgresDB
from src.domain.scoping import ScopeKind, UrlScope

SEED = "https://www.example.com/"
SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


@pytest.fixture
def database(new_database: Callable[[], PostgresDB]) -> Iterator[PostgresDB]:
    db = new_database()
    ensure_crawl_schema(db)
    yield db
    db.close()


@pytest.fixture
def client(database: PostgresDB, new_database: Callable[[], PostgresDB]) -> Iterator[FlaskClient]:
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, DB_PROVIDER=new_database)
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def repo(database: PostgresDB) -> PostgresCrawlRepository:
    return PostgresCrawlRepository(database.connection)


def _seed(repo: PostgresCrawlRepository):  # type: ignore[no-untyped-def]
    return repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)


class TestCrawlList:
    def test_empty_list(self, client: FlaskClient) -> None:
        response = client.get("/crawls")
        assert response.status_code == 200
        assert b"No crawls yet" in response.data

    def test_lists_crawls(self, client: FlaskClient, repo: PostgresCrawlRepository) -> None:
        _seed(repo)
        response = client.get("/crawls")
        assert response.status_code == 200
        assert SEED.encode() in response.data


class TestCrawlCreate:
    def test_form_renders(self, client: FlaskClient) -> None:
        assert client.get("/crawls/new").status_code == 200

    def test_creates_and_redirects_to_detail(
        self, client: FlaskClient, repo: PostgresCrawlRepository
    ) -> None:
        response = client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "2"})
        assert response.status_code == 302
        crawls = repo.list_all()
        assert len(crawls) == 1
        assert crawls[0].seed_url == SEED
        assert response.headers["Location"].endswith(f"/crawls/{crawls[0].id}")
        # The seed was admitted to the frontier and enqueued.
        assert repo.count_urls(crawls[0].id) == 1

    def test_rejects_non_numeric_depth(self, client: FlaskClient) -> None:
        response = client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "deep"})
        assert response.status_code == 200
        assert b"whole numbers" in response.data

    def test_rejects_depth_over_limit(self, client: FlaskClient) -> None:
        response = client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "999"})
        assert response.status_code == 200
        assert b"max_depth" in response.data

    def test_form_offers_a_robots_toggle(self, client: FlaskClient) -> None:
        assert b"Respect robots.txt" in client.get("/crawls/new").data

    def test_checked_robots_box_enables_compliance(
        self, client: FlaskClient, repo: PostgresCrawlRepository
    ) -> None:
        client.post(
            "/crawls/new", data={"seed_url": SEED, "max_depth": "1", "respect_robots": "on"}
        )
        assert repo.list_all()[0].respect_robots is True

    def test_unchecked_robots_box_opts_out(
        self, client: FlaskClient, repo: PostgresCrawlRepository
    ) -> None:
        client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "1"})
        assert repo.list_all()[0].respect_robots is False


class TestCrawlDetail:
    def test_detail_shows_counts(self, client: FlaskClient, repo: PostgresCrawlRepository) -> None:
        crawl = _seed(repo)
        response = client.get(f"/crawls/{crawl.id}")
        assert response.status_code == 200
        assert b"Depth budget" in response.data

    def test_detail_missing_is_404(self, client: FlaskClient) -> None:
        assert client.get("/crawls/999").status_code == 404

    def test_detail_pages_through_admitted_urls(
        self, client: FlaskClient, repo: PostgresCrawlRepository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Admitted URLs are capped per page; the cap must be navigable, not silent."""
        monkeypatch.setattr("src.admin.app.CRAWL_CAPTURE_PAGE_SIZE", 2)
        crawl = _seed(repo)
        assert crawl.id is not None
        for index in range(5):
            repo.reserve_url(crawl.id, f"{SEED}page-{index}", 1, None)

        first = client.get(f"/crawls/{crawl.id}").data.decode()
        assert "page 1 / 3" in first
        assert f"{SEED}page-0" in first
        assert f"{SEED}page-2" not in first

        second = client.get(f"/crawls/{crawl.id}?page=2").data.decode()
        assert "page 2 / 3" in second
        assert f"{SEED}page-2" in second
        assert f"{SEED}page-0" not in second

        # The total is stated so a capped page never reads as the whole set.
        assert "5 URLs admitted" in first


class TestCrawlCancel:
    def test_cancel_sets_state(self, client: FlaskClient, repo: PostgresCrawlRepository) -> None:
        crawl = _seed(repo)
        response = client.post(f"/crawls/{crawl.id}/cancel")
        assert response.status_code == 302
        reloaded = repo.get(crawl.id)
        assert reloaded is not None and reloaded.state.value == "cancelled"

    def test_cancel_missing_is_404(self, client: FlaskClient) -> None:
        assert client.post("/crawls/999/cancel").status_code == 404

    def test_cancel_finished_crawl_flashes_error(
        self, client: FlaskClient, repo: PostgresCrawlRepository
    ) -> None:
        crawl = _seed(repo)
        client.post(f"/crawls/{crawl.id}/cancel")
        response = client.post(f"/crawls/{crawl.id}/cancel", follow_redirects=True)
        assert b"already finished" in response.data


class TestStalledCrawlDiagnosis:
    """A running crawl whose frontier is exhausted is finished in every way that
    matters, but reads as in-progress. Crawl #2 sat at 1/128 URLs with a green
    'running' badge because the seed was an interstitial with no links."""

    def _exhausted_seed_only_crawl(
        self, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> int:
        from src.domain.capture_job import CaptureState
        from src.services.capture import CaptureObservation, CaptureOutcome

        crawl = _seed(repo)
        assert crawl.id is not None
        capture, _ = database.enqueue_capture(SEED)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id,
            CaptureObservation(
                outcome=CaptureOutcome.CAPTURED,
                requested_url=SEED,
                final_url=SEED,
                title="t",
                content="<html><body>no links</body></html>",
            ),
        )
        assert stored is not None
        # Expansion runs off text extraction, so a crawl only truly stalls once
        # its captures reach READY. Stopping at CAPTURED is still work in flight.
        database.begin_extraction(stored.content_id)
        database.complete_extraction(stored.content_id, "no links")
        frontier_id = repo.reserve_url(crawl.id, SEED, 0, None)
        assert frontier_id is not None
        repo.attach_capture(frontier_id, capture.id)
        return crawl.id

    def test_detail_flags_a_running_crawl_whose_frontier_is_exhausted(
        self, client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> None:
        crawl_id = self._exhausted_seed_only_crawl(database, repo)

        body = client.get(f"/crawls/{crawl_id}").data.decode()

        assert "no new URLs" in body.lower() or "stalled" in body.lower(), (
            "a crawl that can admit nothing further still reads as running"
        )

    def test_detail_does_not_flag_a_crawl_with_work_outstanding(
        self, client: FlaskClient, repo: PostgresCrawlRepository
    ) -> None:
        crawl = _seed(repo)
        assert crawl.id is not None
        repo.reserve_url(crawl.id, SEED, 0, None)  # admitted, no capture yet

        body = client.get(f"/crawls/{crawl.id}").data.decode()

        assert "stalled" not in body.lower()


class TestCompletedCrawlIsNotStalled:
    """Crawl #4 (java.com) reached 81/81 READY at its depth budget and was
    reported "Stalled — no new URLs ... check for an unexpectedly small stored
    page". That was false: those pages did yield links, and the budget refused
    them. Exhausting a budget is completion, not a stall."""

    def _budget_exhausted_crawl(self, database: PostgresDB, repo: PostgresCrawlRepository) -> int:
        """Admit one READY URL sitting exactly at max_depth."""
        from src.domain.capture_job import CaptureState
        from src.services.capture import CaptureObservation, CaptureOutcome

        # max_depth=0: the seed itself is a leaf, so the frontier is exhausted.
        crawl = repo.add(seed_url=SEED, max_depth=0, scope=SCOPE, max_pages=10)
        capture, _ = database.enqueue_capture(SEED)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id,
            CaptureObservation(
                outcome=CaptureOutcome.CAPTURED,
                requested_url=SEED,
                final_url=SEED,
                title="t",
                content='<a href="/deeper">a real link the budget refuses</a>',
            ),
        )
        assert stored is not None
        database.begin_extraction(stored.content_id)
        database.complete_extraction(stored.content_id, "text")
        frontier_id = repo.reserve_url(crawl.id, SEED, 0, None)
        assert frontier_id is not None
        repo.attach_capture(frontier_id, capture.id)
        return crawl.id

    def test_a_crawl_at_its_depth_budget_is_not_reported_stalled(
        self, client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> None:
        crawl_id = self._budget_exhausted_crawl(database, repo)

        body = client.get(f"/crawls/{crawl_id}").data.decode()

        assert "stalled" not in body.lower(), (
            "a crawl that spent its depth budget is complete, not stalled"
        )

    def test_a_crawl_at_its_page_cap_is_not_reported_stalled(
        self, client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> None:
        from src.domain.capture_job import CaptureState
        from src.services.capture import CaptureObservation, CaptureOutcome

        crawl = repo.add(seed_url=SEED, max_depth=5, scope=SCOPE, max_pages=1)
        capture, _ = database.enqueue_capture(SEED)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id,
            CaptureObservation(
                outcome=CaptureOutcome.CAPTURED,
                requested_url=SEED,
                final_url=SEED,
                title="t",
                content='<a href="/more">more</a>',
            ),
        )
        assert stored is not None
        database.begin_extraction(stored.content_id)
        database.complete_extraction(stored.content_id, "text")
        frontier_id = repo.reserve_url(crawl.id, SEED, 0, None)
        assert frontier_id is not None
        repo.attach_capture(frontier_id, capture.id)

        body = client.get(f"/crawls/{crawl.id}").data.decode()

        assert "stalled" not in body.lower()


class TestBlockedCrawlIsActionable:
    """The awaiting_human banner told the operator to "resolve the challenge on
    those captures" while rendering the only capture as unclickable text. A
    banner that states a required action must offer the means to take it."""

    def _challenged_crawl(
        self, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> tuple[int, int]:
        from src.domain.capture_job import CaptureState

        crawl = repo.add(seed_url=SEED, max_depth=2, scope=SCOPE, max_pages=10)
        capture, _ = database.enqueue_capture(SEED)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)
        frontier_id = repo.reserve_url(crawl.id, SEED, 0, None)
        assert frontier_id is not None
        repo.attach_capture(frontier_id, capture.id)
        return crawl.id, capture.id

    def test_banner_links_to_the_blocked_capture(
        self, client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> None:
        crawl_id, capture_id = self._challenged_crawl(database, repo)

        body = client.get(f"/crawls/{crawl_id}").data.decode()

        assert "awaiting human" in body.lower()
        assert f"Resolve capture #{capture_id}" in body, (
            "the banner demands an operator action but offers no link to it"
        )
        assert f'href="/captures/{capture_id}"' in body

    def test_admitted_urls_table_links_every_capture(
        self, client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> None:
        crawl_id, capture_id = self._challenged_crawl(database, repo)

        body = client.get(f"/crawls/{crawl_id}").data.decode()

        # The capture column was inert text; every other admin surface links out.
        assert f'<a href="/captures/{capture_id}">#{capture_id}</a>' in body

    def test_a_crawl_whose_below_budget_urls_already_expanded_is_not_stalled(
        self, client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
    ) -> None:
        """The exact java.com shape: URLs remain below max_depth, but every one
        already reached READY and expanded, so nothing can grow. Testing only
        whether URLs *sit* below the budget reported this as stalled."""
        from src.domain.capture_job import CaptureState
        from src.services.capture import CaptureObservation, CaptureOutcome

        crawl = repo.add(seed_url=SEED, max_depth=2, scope=SCOPE, max_pages=256)
        # A depth-0 seed that already expanded, plus its depth-2 leaf child.
        for url, depth in ((SEED, 0), (f"{SEED}leaf", 2)):
            capture, _ = database.enqueue_capture(url)
            database.transition_capture(capture.id, CaptureState.NAVIGATING)
            stored = database.complete_capture(
                capture.id,
                CaptureObservation(
                    outcome=CaptureOutcome.CAPTURED,
                    requested_url=url,
                    final_url=url,
                    title="t",
                    content='<a href="/leaf">leaf</a>',
                ),
            )
            assert stored is not None
            database.begin_extraction(stored.content_id)
            database.complete_extraction(stored.content_id, "text")
            frontier_id = repo.reserve_url(crawl.id, url, depth, None)
            assert frontier_id is not None
            repo.attach_capture(frontier_id, capture.id)

        # The seed sits below max_depth=2, so the depth test alone says "not
        # exhausted" — but it is READY and has already had its one expansion.
        assert repo.frontier_is_exhausted(crawl.id, crawl.max_depth, crawl.max_pages) is True

        body = client.get(f"/crawls/{crawl.id}").data.decode()

        assert "stalled" not in body.lower()
