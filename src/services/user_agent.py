"""Build realistic user-agent strings for browser captures.

Captures render in headless Chrome on Linux, whose default user-agent
advertises ``HeadlessChrome`` — a well-known bot fingerprint. This module
generates replacement strings from fake-useragent's real-world dataset,
constrained to Chrome on Linux so the advertised identity stays consistent
with the actual rendering engine.

Strings are drawn once into a fixed pool of distinct agents and then handed
out round-robin. Rotation spreads captures across identities instead of
repeating one, while the fixed pool keeps each identity stable enough to
recur — an unbounded stream of fresh agents is itself an anomaly.

``DEFAULT_POOL_SIZE`` is a ceiling, not a guarantee: the constrained
Chrome-on-Linux dataset holds fewer distinct strings than that (7 as of
fake-useragent 2.2.0), so sampling draws until the source stops yielding
new values and rotates through however many it found. Padding the pool to
a fixed count would mean repeating agents inside one cycle, which defeats
the point of rotating.
"""

import logging
from collections.abc import Callable
from itertools import cycle
from typing import Protocol

from fake_useragent import UserAgent

logger = logging.getLogger(__name__)

FALLBACK_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_POOL_SIZE = 10

# Consecutive duplicate draws that mean the source has no new strings left.
_EXHAUSTION_STREAK = 25
_MIN_CHROME_VERSION = 120.0


class UserAgentSource(Protocol):
    """Typed subset of ``fake_useragent.UserAgent`` used by the provider."""

    @property
    def random(self) -> str: ...


type SourceFactory = Callable[[], UserAgentSource]


def default_source() -> UserAgentSource:
    """Return a fake-useragent source constrained to desktop Chrome on Linux."""
    return UserAgent(
        browsers=["Chrome"],
        os=["Linux"],
        platforms=["desktop"],
        min_version=_MIN_CHROME_VERSION,
        fallback=FALLBACK_USER_AGENT,
    )


class UserAgentProvider:
    """Rotate round-robin through a fixed pool of distinct user agents.

    The pool is sampled once, on first use, and reused for the process
    lifetime. A capture must not fail because user-agent generation did:
    every failure path degrades to :data:`FALLBACK_USER_AGENT`.
    """

    def __init__(
        self,
        *,
        source_factory: SourceFactory | None = None,
        pool_size: int = DEFAULT_POOL_SIZE,
    ) -> None:
        self._source_factory = source_factory or default_source
        self._pool_size = max(1, pool_size)
        self._rotation: Callable[[], str] | None = None

    def _sample_pool(self) -> list[str]:
        """Draw distinct, non-headless agents until the source repeats itself.

        Stops at ``pool_size`` or when the source yields nothing new for
        :data:`_EXHAUSTION_STREAK` consecutive draws, whichever comes first.
        """
        source = self._source_factory()
        pool: list[str] = []
        streak = 0
        while len(pool) < self._pool_size and streak < _EXHAUSTION_STREAK:
            candidate = source.random.strip()
            if candidate and "headless" not in candidate.lower() and candidate not in pool:
                pool.append(candidate)
                streak = 0
            else:
                streak += 1
        if len(pool) < self._pool_size:
            logger.info(
                "user-agent pool holds %d of %d requested agents; "
                "the constrained dataset has no more distinct strings",
                len(pool),
                self._pool_size,
            )
        return pool

    def build(self) -> str:
        """Return the next agent in the rotation, falling back on any failure."""
        try:
            if self._rotation is None:
                pool = self._sample_pool()
                if not pool:
                    return FALLBACK_USER_AGENT
                self._rotation = cycle(pool).__next__
            return self._rotation()
        except Exception:
            return FALLBACK_USER_AGENT
