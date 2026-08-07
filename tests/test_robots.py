"""Tests for robots.txt compliance and Crawl-delay extraction."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from src.services.robots import RobotsPolicy, build_robots_fetcher

DISALLOW_PRIVATE = "User-agent: *\nDisallow: /private\n"
WITH_DELAY = "User-agent: *\nCrawl-delay: 7\nDisallow: /no\n"


def fetcher_from(mapping: dict[str, str | None]) -> Callable[[str], str | None]:
    calls: list[str] = []

    def fetch(url: str) -> str | None:
        calls.append(url)
        return mapping.get(url)

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


class TestCanFetch:
    def test_disallowed_path_is_blocked_allowed_path_is_permitted(self) -> None:
        fetch = fetcher_from({"https://example.com/robots.txt": DISALLOW_PRIVATE})
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper")
        assert policy.can_fetch("https://example.com/private/x") is False
        assert policy.can_fetch("https://example.com/public/y") is True

    def test_missing_robots_fails_open(self) -> None:
        fetch = fetcher_from({"https://example.com/robots.txt": None})
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper")
        assert policy.can_fetch("https://example.com/anything") is True

    def test_respect_disabled_allows_everything_without_fetching(self) -> None:
        fetch = fetcher_from({"https://example.com/robots.txt": DISALLOW_PRIVATE})
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper", respect=False)
        assert policy.can_fetch("https://example.com/private/x") is True
        assert fetch.calls == []  # type: ignore[attr-defined]

    def test_robots_is_fetched_once_per_host(self) -> None:
        fetch = fetcher_from({"https://example.com/robots.txt": DISALLOW_PRIVATE})
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper")
        policy.can_fetch("https://example.com/a")
        policy.can_fetch("https://example.com/private/b")
        policy.can_fetch("https://example.com/c")
        assert fetch.calls == ["https://example.com/robots.txt"]  # type: ignore[attr-defined]

    def test_distinct_hosts_fetch_separately(self) -> None:
        fetch = fetcher_from(
            {
                "https://a.com/robots.txt": "User-agent: *\nDisallow: /\n",
                "https://b.com/robots.txt": "User-agent: *\nDisallow:\n",
            }
        )
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper")
        assert policy.can_fetch("https://a.com/x") is False
        assert policy.can_fetch("https://b.com/x") is True

    def test_non_http_url_is_allowed_without_crashing(self) -> None:
        fetch = fetcher_from({})
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper")
        assert policy.can_fetch("mailto:a@b.com") is True


class TestCrawlDelay:
    def test_records_crawl_delay_by_registrable_domain(self) -> None:
        recorded: list[tuple[str, float]] = []
        fetch = fetcher_from({"https://www.example.com/robots.txt": WITH_DELAY})
        policy = RobotsPolicy(
            fetcher=fetch,
            user_agent="scrapper",
            record_delay=lambda domain, delay: recorded.append((domain, delay)),
        )
        policy.can_fetch("https://www.example.com/a")
        assert recorded == [("example.com", 7.0)]

    def test_crawl_delay_lookup_returns_value_and_none(self) -> None:
        fetch = fetcher_from(
            {
                "https://d.com/robots.txt": WITH_DELAY,
                "https://n.com/robots.txt": "User-agent: *\nDisallow: /x\n",
            }
        )
        policy = RobotsPolicy(fetcher=fetch, user_agent="scrapper")
        assert policy.crawl_delay("https://d.com/a") == 7.0
        assert policy.crawl_delay("https://n.com/a") is None

    def test_no_delay_recorded_when_absent(self) -> None:
        recorded: list[tuple[str, float]] = []
        fetch = fetcher_from({"https://example.com/robots.txt": DISALLOW_PRIVATE})
        policy = RobotsPolicy(
            fetcher=fetch,
            user_agent="scrapper",
            record_delay=lambda domain, delay: recorded.append((domain, delay)),
        )
        policy.can_fetch("https://example.com/a")
        assert recorded == []


class TestDefaultFetcher:
    def test_refuses_unsafe_destination_without_network(self) -> None:
        class RejectingPolicy:
            def validate(self, url: str) -> None:
                raise _Unsafe(url)

        fetch = build_robots_fetcher(timeout=5.0, network_policy=RejectingPolicy())
        # Must return None (fail-open) without attempting a real request.
        assert fetch("https://169.254.169.254/robots.txt") is None

    def test_returns_body_on_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class AllowPolicy:
            def validate(self, url: str) -> None:
                return None

        class FakeResponse:
            status = 200

            def read(self) -> bytes:
                return b"User-agent: *\nDisallow: /x\n"

            def __enter__(self) -> FakeResponse:
                return self

            def __exit__(self, *_: object) -> None:
                return None

        monkeypatch.setattr("src.services.robots.urlopen", lambda *a, **k: FakeResponse())
        fetch = build_robots_fetcher(timeout=5.0, network_policy=AllowPolicy())
        assert fetch("https://example.com/robots.txt") == "User-agent: *\nDisallow: /x\n"

    def test_returns_none_on_http_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class AllowPolicy:
            def validate(self, url: str) -> None:
                return None

        def boom(*_a: object, **_k: object) -> object:
            raise OSError("connection refused")

        monkeypatch.setattr("src.services.robots.urlopen", boom)
        fetch = build_robots_fetcher(timeout=5.0, network_policy=AllowPolicy())
        assert fetch("https://example.com/robots.txt") is None


class _Unsafe(Exception):
    pass
