"""robots.txt compliance and Crawl-delay extraction for crawling.

A crawler that follows links across a site must respect the site's stated
crawling policy. :class:`RobotsPolicy` answers "may I fetch this URL?" against a
host's ``/robots.txt`` and surfaces the site's requested ``Crawl-delay`` so the
politeness gate can honor it.

Fetching is injected (``fetcher``) so the policy is pure and unit-testable; the
default fetcher (:func:`build_robots_fetcher`) validates the robots URL through
the same SSRF guard as every other request before issuing a bounded GET. Robots
is a small text file, so it is fetched directly here rather than through the
browser capture service — see ``docs/architecture.md`` for the egress boundary.

Behavior is fail-open: a missing, unreachable, or malformed ``robots.txt`` never
blocks a crawl (the site is treated as permitting the fetch). Enforcement is a
per-crawl choice; blocking a disallowed *discovered* link is the point, not
blocking the operator's explicitly chosen seed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

from src.services.crawl_policy import registrable_domain

logger = logging.getLogger(__name__)

type RobotsFetcher = Callable[[str], str | None]
type DelayRecorder = Callable[[str, float], None]


class NetworkPolicy(Protocol):  # pragma: no cover - structural typing contract
    """The SSRF guard subset the default fetcher depends on.

    Only the raise-on-unsafe side effect matters here, so the return value is
    left unconstrained (``PublicNetworkPolicy.validate`` returns the resolved
    addresses).
    """

    def validate(self, url: str) -> object: ...


class _HostRules:
    """Parsed robots rules for one scheme+host, or a fail-open sentinel."""

    __slots__ = ("parser", "delay")

    def __init__(self, parser: RobotFileParser | None, delay: float | None) -> None:
        self.parser = parser
        self.delay = delay


class RobotsPolicy:
    """Decide fetchability against per-host robots.txt, with a delay side channel.

    ``record_delay`` is invoked once per host, when its robots.txt first loads
    and declares a ``Crawl-delay``, with that host's registrable domain and the
    delay in seconds — the seam the capture worker uses to pace the domain.
    """

    def __init__(
        self,
        *,
        fetcher: RobotsFetcher,
        user_agent: str,
        respect: bool = True,
        record_delay: DelayRecorder | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._user_agent = user_agent
        self._respect = respect
        self._record_delay = record_delay
        self._cache: dict[str, _HostRules] = {}

    def _rules_for(self, url: str) -> _HostRules | None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        host_key = f"{parts.scheme}://{parts.netloc}"
        cached = self._cache.get(host_key)
        if cached is not None:
            return cached

        text = self._fetcher(f"{host_key}/robots.txt")
        if text is None:
            rules = _HostRules(parser=None, delay=None)  # fail-open
        else:
            parser = RobotFileParser()
            parser.parse(text.splitlines())
            delay = _as_delay(parser.crawl_delay(self._user_agent))
            rules = _HostRules(parser=parser, delay=delay)
            if delay is not None and self._record_delay is not None:
                self._record_delay(registrable_domain(url), delay)
        self._cache[host_key] = rules
        return rules

    def can_fetch(self, url: str) -> bool:
        """Return whether the configured agent may fetch ``url``."""
        if not self._respect:
            return True
        rules = self._rules_for(url)
        if rules is None or rules.parser is None:
            return True
        return rules.parser.can_fetch(self._user_agent, url)

    def crawl_delay(self, url: str) -> float | None:
        """Return the host's requested Crawl-delay in seconds, if any."""
        if not self._respect:
            return None
        rules = self._rules_for(url)
        return None if rules is None else rules.delay


def _as_delay(value: object) -> float | None:
    try:
        return None if value is None else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):  # pragma: no cover - robotparser returns num/None
        return None


def build_robots_fetcher(*, timeout: float, network_policy: NetworkPolicy) -> RobotsFetcher:
    """Build the default robots fetcher: SSRF-guarded, bounded, fail-open.

    The robots URL is validated by the network policy before any request, so a
    robots.txt served from a private or loopback address is refused exactly like
    any other capture destination. Any error — policy rejection, network
    failure, or a non-200 response — yields ``None`` (fail-open).
    """

    def fetch(url: str) -> str | None:
        try:
            network_policy.validate(url)
        except Exception:
            logger.info("robots.txt refused by network policy: %s", url)
            return None
        try:
            request = Request(url, headers={"User-Agent": "scrapper-robots"})
            with urlopen(request, timeout=timeout) as response:  # noqa: S310 - validated above
                if getattr(response, "status", 200) != 200:
                    return None
                body: bytes = response.read()
                return body.decode("utf-8", errors="replace")
        except Exception:
            logger.info("robots.txt fetch failed: %s", url)
            return None

    return fetch
