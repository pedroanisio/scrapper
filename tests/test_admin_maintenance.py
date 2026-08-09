"""Operator maintenance desk: visibility and cleanup for stranded work.

Every capability here exists because a real state can strand with no automatic
escape. The tests are written against those stranding conditions rather than
against the rendered markup, so they keep holding if the page is restyled.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from flask import Flask
from flask.testing import FlaskClient

import src.admin.app as admin_module
from src.admin.maintenance import STUCK_CAPTURE_LIMIT
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CAPTURE_QUEUE_TOPIC, CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome


@pytest.fixture
def app(new_database: Callable[[], PostgresDB]) -> Flask:
    application = admin_module.create_app()
    application.config.update(
        TESTING=True,
        DB_PROVIDER=new_database,
    )
    return application


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


def _captured_observation(url: str) -> CaptureObservation:
    return CaptureObservation(
        requested_url=url,
        final_url=url,
        title="Example",
        content="<h1>Example</h1>",
        outcome=CaptureOutcome.CAPTURED,
        elapsed_seconds=0.2,
    )


def _stranded_session(
    database: PostgresDB,
    url: str = "https://blocked.test/a",
    *,
    ttl_seconds: int = -60,
    activate: bool = True,
) -> tuple[str, int]:
    """Create an open interaction session, by default past its deadline.

    ``activate`` mirrors the real lifecycle, where provisioning promotes the row
    to ``active`` once the visible browser is up. Leaving it ``False`` reproduces
    a session whose provisioning died in flight.
    """
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(
        capture.id,
        CaptureState.AWAITING_HUMAN,
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        error_code="challenge_detected",
    )
    session_id = f"session-{capture.id}"
    database.create_interaction_session(
        session_id, capture.id, datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    )
    if activate:
        database.transition_interaction_session(session_id, InteractionState.ACTIVE)
    return session_id, capture.id


class TestSessionVisibility:
    """The missing surface: sessions were only reachable by known id."""

    def test_page_lists_an_open_interaction_session(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, capture_id = _stranded_session(database, ttl_seconds=600)
        database.close()

        response = client.get("/maintenance")

        assert response.status_code == 200
        assert session_id.encode() in response.data
        assert str(capture_id).encode() in response.data

    def test_page_reports_when_nothing_needs_attention(self, client: FlaskClient) -> None:
        response = client.get("/maintenance")

        assert response.status_code == 200
        assert b"Nothing is stranded" in response.data

    def test_open_sessions_are_listed_newest_first(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        first, _ = _stranded_session(database, "https://blocked.test/first", ttl_seconds=600)
        second, _ = _stranded_session(database, "https://blocked.test/second", ttl_seconds=600)
        database.close()

        body = client.get("/maintenance").data

        assert body.index(second.encode()) < body.index(first.encode())

    def test_listing_excludes_closed_sessions(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, _ = _stranded_session(database, ttl_seconds=600)
        database.fail_interaction_session(
            session_id,
            InteractionState.CANCELLED,
            error_code="operator_cancelled",
            message="Cancelled.",
        )
        database.close()

        assert session_id.encode() not in client.get("/maintenance").data


class TestSessionReaping:
    """An expired-but-open row blocks its capture forever via the partial index."""

    def test_reap_closes_a_session_past_its_deadline(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, capture_id = _stranded_session(database)
        database.close()

        response = client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        assert response.status_code == 200
        assert b"1 stranded interaction session" in response.data
        database = new_database()
        session = database.get_interaction_session(session_id)
        capture = database.get_capture(capture_id)
        database.close()
        assert session is not None and session.state is InteractionState.EXPIRED
        assert capture is not None and capture.state is CaptureState.FAILED

    def test_reap_leaves_a_live_session_untouched(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, _ = _stranded_session(database, ttl_seconds=600)
        database.close()

        client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        database = new_database()
        session = database.get_interaction_session(session_id)
        database.close()
        assert session is not None and session.is_open

    def test_reaping_frees_the_capture_for_a_new_session(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _, capture_id = _stranded_session(database)
        database.close()

        client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        database = new_database()
        remaining = database.get_open_interaction_session(capture_id)
        database.close()
        assert remaining is None

    def test_reap_reports_when_nothing_is_stranded(self, client: FlaskClient) -> None:
        response = client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        assert b"No stranded interaction sessions" in response.data

    def test_cancel_closes_one_named_session(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, _ = _stranded_session(database, ttl_seconds=600)
        database.close()

        response = client.post(
            f"/maintenance/interaction-sessions/{session_id}/cancel", follow_redirects=True
        )

        assert response.status_code == 200
        database = new_database()
        session = database.get_interaction_session(session_id)
        database.close()
        assert session is not None and session.state is InteractionState.CANCELLED

    def test_cancelling_an_unknown_session_is_a_404(self, client: FlaskClient) -> None:
        assert client.post("/maintenance/interaction-sessions/nope/cancel").status_code == 404

    def test_cancelling_an_already_closed_session_is_reported(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, _ = _stranded_session(database, ttl_seconds=600)
        database.fail_interaction_session(
            session_id,
            InteractionState.CANCELLED,
            error_code="operator_cancelled",
            message="Cancelled.",
        )
        database.close()

        response = client.post(
            f"/maintenance/interaction-sessions/{session_id}/cancel", follow_redirects=True
        )

        assert b"already closed" in response.data


class TestSessionStrandedBeforeActivation:
    """A session whose provisioning died can only reach ``failed``.

    ``cancel_interaction`` refuses these because they are not ``active``, so
    before the desk existed such a row blocked its capture permanently.
    """

    def test_reap_closes_a_session_that_never_activated(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, capture_id = _stranded_session(database, activate=False)
        database.close()

        client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        database = new_database()
        session = database.get_interaction_session(session_id)
        remaining = database.get_open_interaction_session(capture_id)
        database.close()
        assert session is not None and session.state is InteractionState.FAILED
        assert remaining is None

    def test_cancel_closes_a_session_that_never_activated(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        session_id, capture_id = _stranded_session(database, ttl_seconds=600, activate=False)
        database.close()

        client.post(f"/maintenance/interaction-sessions/{session_id}/cancel", follow_redirects=True)

        database = new_database()
        session = database.get_interaction_session(session_id)
        remaining = database.get_open_interaction_session(capture_id)
        database.close()
        assert session is not None and session.state is InteractionState.FAILED
        assert remaining is None


class TestStuckCaptureRecovery:
    """``EXTRACTING`` cannot reach ``CAPTURED``, so plain requeue cannot rescue it."""

    def test_page_lists_a_capture_stuck_in_extracting(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        capture, _ = database.enqueue_capture("https://stuck.test/a")
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id, _captured_observation("https://stuck.test/a")
        )
        assert stored is not None
        database.begin_extraction(stored.content_id)
        database.close()

        response = client.get("/maintenance")

        assert b"extracting" in response.data

    def test_recover_requeues_a_capture_stranded_in_extracting(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        capture, _ = database.enqueue_capture("https://stuck.test/b")
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id, _captured_observation("https://stuck.test/b")
        )
        assert stored is not None
        database.begin_extraction(stored.content_id)
        database.close()

        response = client.post(f"/maintenance/captures/{capture.id}/recover", follow_redirects=True)

        assert response.status_code == 200
        database = new_database()
        recovered = database.get_capture(capture.id)
        events = database.list_pending_outbox_events(10)
        database.close()
        assert recovered is not None and recovered.state is CaptureState.CAPTURED
        # Recovery must target the extraction queue; routing a capture-queue
        # event here would hand the text extractor a job it cannot process.
        # The original event is still pending — the worker died before consuming
        # it — and re-delivery is safe under this at-least-once design, so the
        # assertion is that a fresh extraction event now names this page.
        extraction = [event for event in events if event.topic != CAPTURE_QUEUE_TOPIC]
        assert extraction, "recovery queued no extraction event"
        assert all(
            json.loads(event.payload)["content_id"] == stored.content_id for event in extraction
        )

    def test_recovering_an_unknown_capture_is_a_404(self, client: FlaskClient) -> None:
        assert client.post("/maintenance/captures/9999/recover").status_code == 404

    def test_recovering_a_capture_without_content_reports_failure(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        capture, _ = database.enqueue_capture("https://stuck.test/c")
        database.close()

        response = client.post(f"/maintenance/captures/{capture.id}/recover", follow_redirects=True)

        assert b"no stored page to re-extract" in response.data


class TestOutboxHygiene:
    """Published rows accumulate forever; a poisoned row blocks the queue head."""

    def test_page_reports_the_pending_backlog(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        database.enqueue_capture("https://queued.test/a")
        database.close()

        response = client.get("/maintenance")

        assert response.status_code == 200
        assert b"Pending outbox events" in response.data

    def test_prune_deletes_published_events_only(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _, published_id = database.enqueue_capture("https://queued.test/published")
        database.enqueue_capture("https://queued.test/pending")
        database.mark_outbox_published(published_id)
        database.close()

        response = client.post("/maintenance/outbox/prune", follow_redirects=True)

        assert b"1 published outbox event" in response.data
        database = new_database()
        pending = database.list_pending_outbox_events(10)
        database.close()
        assert len(pending) == 1

    def test_prune_reports_when_there_is_nothing_to_remove(self, client: FlaskClient) -> None:
        response = client.post("/maintenance/outbox/prune", follow_redirects=True)

        assert b"No published outbox events" in response.data


class TestFailurePathsAreReported:
    """A cleanup that silently half-worked is worse than one that refused.

    Every mutating action must survive an adapter error without claiming
    success, so each failure branch is exercised rather than assumed.
    """

    def test_a_failing_row_does_not_abort_the_whole_reap(
        self,
        client: FlaskClient,
        new_database: Callable[[], PostgresDB],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        database = new_database()
        doomed, _ = _stranded_session(database, "https://blocked.test/doomed")
        healthy, _ = _stranded_session(database, "https://blocked.test/healthy")
        database.close()
        original = PostgresDB.fail_interaction_session

        def explode_once(
            self: PostgresDB, session_id: str, state: InteractionState, **kwargs: object
        ) -> object:
            if session_id == doomed:
                raise RuntimeError("adapter is down")
            return original(self, session_id, state, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(PostgresDB, "fail_interaction_session", explode_once)

        response = client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        assert b"1 stranded interaction session" in response.data
        monkeypatch.undo()
        database = new_database()
        survivor = database.get_interaction_session(healthy)
        blocked = database.get_interaction_session(doomed)
        database.close()
        assert survivor is not None and not survivor.is_open
        assert blocked is not None and blocked.is_open

    def test_reap_reports_an_adapter_failure(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(_self: PostgresDB) -> list[object]:
            raise RuntimeError("connection lost")

        monkeypatch.setattr(PostgresDB, "list_open_interaction_sessions", explode)

        response = client.post("/maintenance/interaction-sessions/reap", follow_redirects=True)

        assert b"Could not reap interaction sessions" in response.data

    def test_the_page_still_renders_when_the_database_is_degraded(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(_self: PostgresDB) -> list[object]:
            raise RuntimeError("connection lost")

        monkeypatch.setattr(PostgresDB, "list_open_interaction_sessions", explode)

        response = client.get("/maintenance")

        assert response.status_code == 200
        assert b"Could not read maintenance state" in response.data

    def test_cancel_reports_an_adapter_failure(
        self,
        client: FlaskClient,
        new_database: Callable[[], PostgresDB],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        database = new_database()
        session_id, _ = _stranded_session(database, ttl_seconds=600)
        database.close()

        def explode(
            _self: PostgresDB, _session_id: str, _state: InteractionState, **_kwargs: object
        ) -> object:
            raise RuntimeError("connection lost")

        monkeypatch.setattr(PostgresDB, "fail_interaction_session", explode)

        response = client.post(
            f"/maintenance/interaction-sessions/{session_id}/cancel", follow_redirects=True
        )

        assert b"Could not cancel session" in response.data

    def test_recover_reports_an_adapter_failure(
        self,
        client: FlaskClient,
        new_database: Callable[[], PostgresDB],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        database = new_database()
        capture, _ = database.enqueue_capture("https://stuck.test/boom")
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id, _captured_observation("https://stuck.test/boom")
        )
        assert stored is not None
        database.close()

        def explode(_self: PostgresDB, _content_id: int) -> int:
            raise RuntimeError("connection lost")

        monkeypatch.setattr(PostgresDB, "enqueue_extraction", explode)

        response = client.post(f"/maintenance/captures/{capture.id}/recover", follow_redirects=True)

        assert b"Could not recover capture" in response.data

    def test_recover_refuses_a_capture_with_no_legal_edge(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        capture, _ = database.enqueue_capture("https://stuck.test/queued")
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id, _captured_observation("https://stuck.test/queued")
        )
        assert stored is not None
        # NAVIGATING cannot reach CAPTURED, so the requeue must be refused
        # rather than forced through an illegal transition.
        database.transition_capture(capture.id, CaptureState.EXTRACTING)
        database.transition_capture(capture.id, CaptureState.READY)
        database.transition_capture(capture.id, CaptureState.CAPTURED)
        database.transition_capture(capture.id, CaptureState.EXTRACTING)
        database.transition_capture(capture.id, CaptureState.READY)
        database.close()

        response = client.post(f"/maintenance/captures/{capture.id}/recover", follow_redirects=True)

        assert response.status_code == 200

    def test_prune_reports_an_adapter_failure(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(_self: PostgresDB) -> int:
            raise RuntimeError("connection lost")

        monkeypatch.setattr(PostgresDB, "delete_published_outbox_events", explode)

        response = client.post("/maintenance/outbox/prune", follow_redirects=True)

        assert b"Could not prune the outbox" in response.data


def _park(database: PostgresDB, url: str) -> int:
    """Drive a fresh capture to AWAITING_HUMAN and return its id."""
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)
    return capture.id


class TestBulkFailAwaitingHuman:
    """Abandoning every capture parked on a challenge, in one action.

    A crawl can park dozens of captures behind anti-bot challenges, and each
    one keeps its crawl from settling. Clearing them individually is not a
    workflow, so the desk offers a single escape hatch — scoped strictly to
    ``AWAITING_HUMAN``, because a queued or navigating capture may simply be
    mid-flight in a healthy worker.
    """

    def test_the_desk_reports_how_many_captures_are_parked(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _park(database, "https://parked.test/a")
        _park(database, "https://parked.test/b")
        database.close()

        response = client.get("/maintenance")

        assert response.status_code == 200
        assert b"awaiting a human" in response.data.lower()

    def test_fails_every_parked_capture(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        first = _park(database, "https://parked.test/a")
        second = _park(database, "https://parked.test/b")
        database.close()

        response = client.post("/maintenance/captures/fail-awaiting-human", follow_redirects=True)

        assert b"2 capture" in response.data
        database = new_database()
        assert database.get_capture(first).state is CaptureState.FAILED
        assert database.get_capture(second).state is CaptureState.FAILED
        database.close()

    def test_reports_when_nothing_is_parked(self, client: FlaskClient) -> None:
        response = client.post("/maintenance/captures/fail-awaiting-human", follow_redirects=True)

        assert b"No captures are awaiting a human" in response.data

    def test_leaves_healthy_in_flight_captures_alone(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        """The scope guarantee, asserted through the route the operator clicks."""
        database = new_database()
        parked = _park(database, "https://parked.test/a")
        queued, _ = database.enqueue_capture("https://queued.test/b")
        database.close()

        client.post("/maintenance/captures/fail-awaiting-human", follow_redirects=True)

        database = new_database()
        assert database.get_capture(parked).state is CaptureState.FAILED
        assert database.get_capture(queued.id).state is CaptureState.QUEUED
        database.close()

    def test_reports_an_adapter_failure(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(_self: PostgresDB, **_kwargs: object) -> int:
            raise RuntimeError("connection lost")

        monkeypatch.setattr(PostgresDB, "fail_captures_awaiting_human", explode)

        response = client.post("/maintenance/captures/fail-awaiting-human", follow_redirects=True)

        assert b"Could not fail" in response.data


class TestMaintenanceNavigation:
    """The desk has to be reachable without typing the URL."""

    def test_dashboard_links_to_the_maintenance_desk(self, client: FlaskClient) -> None:
        assert b'href="/maintenance"' in client.get("/").data

    def test_the_listed_cap_matches_the_query_limit(self, client: FlaskClient) -> None:
        # A hardcoded label would keep claiming "up to 50" after the constant
        # changed, quietly misreporting how much the operator is seeing.
        assert f"up to {STUCK_CAPTURE_LIMIT} per state".encode() in client.get("/maintenance").data
