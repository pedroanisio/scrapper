from unittest.mock import MagicMock

from src.services.user_agent import (
    DEFAULT_POOL_SIZE,
    FALLBACK_USER_AGENT,
    UserAgentProvider,
    default_source,
)


class SequenceSource:
    """Deterministic stand-in for fake_useragent.UserAgent."""

    def __init__(self, values: list[str]) -> None:
        self._values = values
        self.calls = 0

    @property
    def random(self) -> str:
        value = self._values[min(self.calls, len(self._values) - 1)]
        self.calls += 1
        return value


def _chrome_agents(count: int, *, start: int = 120) -> list[str]:
    return [
        f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{start + index}.0.0.0 Safari/537.36"
        for index in range(count)
    ]


def test_provider_returns_generated_user_agent() -> None:
    source = SequenceSource(["Mozilla/5.0 (X11; Linux x86_64) Chrome/126.0.0.0"])
    provider = UserAgentProvider(source_factory=lambda: source)

    assert provider.build() == "Mozilla/5.0 (X11; Linux x86_64) Chrome/126.0.0.0"


def test_provider_skips_headless_and_blank_candidates() -> None:
    source = SequenceSource(
        [
            "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/126.0.0.0",
            "   ",
            "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0",
        ]
    )
    provider = UserAgentProvider(source_factory=lambda: source)

    assert provider.build() == "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0"


def test_provider_falls_back_when_source_never_yields_a_usable_value() -> None:
    source = SequenceSource(["HeadlessChrome/1.0"])
    provider = UserAgentProvider(source_factory=lambda: source)

    assert provider.build() == FALLBACK_USER_AGENT


def test_provider_falls_back_when_source_creation_fails() -> None:
    def broken_factory() -> SequenceSource:
        raise RuntimeError("data file unavailable")

    provider = UserAgentProvider(source_factory=broken_factory)

    assert provider.build() == FALLBACK_USER_AGENT


def test_provider_falls_back_when_generation_fails() -> None:
    source = MagicMock()
    type(source).random = property(MagicMock(side_effect=RuntimeError("boom")))
    provider = UserAgentProvider(source_factory=lambda: source)

    assert provider.build() == FALLBACK_USER_AGENT


def test_provider_creates_the_source_once_across_builds() -> None:
    source = SequenceSource(["Mozilla/5.0 Chrome/126.0.0.0"])
    factory = MagicMock(return_value=source)
    provider = UserAgentProvider(source_factory=factory)

    provider.build()
    provider.build()

    factory.assert_called_once_with()


def test_pool_size_default_is_ten() -> None:
    assert DEFAULT_POOL_SIZE == 10


def test_provider_rotates_round_robin_through_the_whole_pool() -> None:
    agents = _chrome_agents(DEFAULT_POOL_SIZE)
    provider = UserAgentProvider(source_factory=lambda: SequenceSource(agents))

    first_cycle = [provider.build() for _ in range(DEFAULT_POOL_SIZE)]

    assert first_cycle == agents
    assert len(set(first_cycle)) == DEFAULT_POOL_SIZE


def test_provider_wraps_to_the_start_after_exhausting_the_pool() -> None:
    agents = _chrome_agents(DEFAULT_POOL_SIZE)
    provider = UserAgentProvider(source_factory=lambda: SequenceSource(agents))

    observed = [provider.build() for _ in range(DEFAULT_POOL_SIZE * 2 + 3)]

    assert observed[:DEFAULT_POOL_SIZE] == agents
    assert observed[DEFAULT_POOL_SIZE : DEFAULT_POOL_SIZE * 2] == agents
    assert observed[DEFAULT_POOL_SIZE * 2 :] == agents[:3]


def test_provider_samples_the_pool_once_and_never_draws_again() -> None:
    agents = _chrome_agents(DEFAULT_POOL_SIZE)
    source = SequenceSource(agents)
    provider = UserAgentProvider(source_factory=lambda: source)

    for _ in range(DEFAULT_POOL_SIZE * 3):
        provider.build()

    assert source.calls == DEFAULT_POOL_SIZE


def test_provider_pool_holds_only_distinct_agents() -> None:
    """Repeated draws must not land the same agent twice inside one cycle."""
    unique = _chrome_agents(3, start=130)
    duplicated = ["Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0"] * 4 + unique
    provider = UserAgentProvider(source_factory=lambda: SequenceSource(duplicated))

    cycle = [provider.build() for _ in range(4)]

    assert len(set(cycle)) == len(cycle)


def test_provider_pool_shrinks_when_the_source_cannot_fill_it() -> None:
    """A source with fewer distinct agents than pool_size rotates through what it has."""
    agents = _chrome_agents(3)
    provider = UserAgentProvider(source_factory=lambda: SequenceSource(agents))

    observed = [provider.build() for _ in range(6)]

    assert observed == agents + agents


def test_provider_keeps_drawing_past_duplicate_collisions_to_fill_the_pool() -> None:
    """Duplicates interleaved with new agents must not end sampling early.

    The first implementation used a fixed 3-attempt budget per slot, which
    gave up on a small dataset whose random draws collide often.
    """
    agents = _chrome_agents(DEFAULT_POOL_SIZE)
    colliding: list[str] = []
    for agent in agents:
        colliding.extend([agents[0], agents[0], agents[0], agents[0], agent])
    provider = UserAgentProvider(source_factory=lambda: SequenceSource(colliding))

    cycle = [provider.build() for _ in range(DEFAULT_POOL_SIZE)]

    assert sorted(cycle) == sorted(agents)


def test_real_dataset_pool_is_distinct_and_rotates_stably() -> None:
    """Against the live fake-useragent dataset, not a stub.

    The constrained Chrome-on-Linux slice holds fewer than DEFAULT_POOL_SIZE
    distinct strings, so assert the invariants that must hold regardless of
    how many it yields.
    """
    provider = UserAgentProvider()

    drawn = [provider.build() for _ in range(DEFAULT_POOL_SIZE * 3)]
    period = drawn.index(drawn[0], 1)
    first_cycle = drawn[:period]

    assert period >= 2, "dataset yielded no rotation at all"
    assert len(set(first_cycle)) == period
    for agent in first_cycle:
        assert "Chrome/" in agent
        assert "Linux" in agent
        assert "headless" not in agent.lower()
    for start in range(0, len(drawn) - period, period):
        assert drawn[start : start + period] == first_cycle


def test_provider_pool_falls_back_when_no_agent_is_usable() -> None:
    source = SequenceSource(["HeadlessChrome/1.0", "  "])
    provider = UserAgentProvider(source_factory=lambda: source)

    assert [provider.build(), provider.build()] == [FALLBACK_USER_AGENT, FALLBACK_USER_AGENT]


def test_provider_honours_an_explicit_pool_size() -> None:
    agents = _chrome_agents(4)
    provider = UserAgentProvider(source_factory=lambda: SequenceSource(agents), pool_size=4)

    assert [provider.build() for _ in range(5)] == agents + agents[:1]


def test_default_source_generates_realistic_chrome_on_linux_user_agents() -> None:
    source = default_source()

    for _ in range(5):
        user_agent = source.random
        assert "Chrome/" in user_agent
        assert "Linux" in user_agent
        assert "Headless" not in user_agent


def test_fallback_user_agent_is_a_plain_chrome_on_linux_string() -> None:
    assert FALLBACK_USER_AGENT.startswith("Mozilla/5.0 (X11; Linux x86_64)")
    assert "Chrome/" in FALLBACK_USER_AGENT
    assert "Headless" not in FALLBACK_USER_AGENT
