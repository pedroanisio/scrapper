import socket

import pytest

from src.services.network_policy import (
    PublicNetworkPolicy,
    UnresolvableDestination,
    UnsafeDestination,
)


def _addresses(*hosts: str) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    return [
        (socket.AF_INET6 if ":" in host else socket.AF_INET, 1, 6, "", (host, 0)) for host in hosts
    ]


def test_public_network_policy_accepts_only_http_destinations_with_public_addresses() -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: _addresses("93.184.216.34"))

    assert policy.validate("https://example.com/path") == ("93.184.216.34",)
    assert policy.validate("http://example.com/") == ("93.184.216.34",)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("file:///etc/passwd", "scheme"),
        ("https:///missing-host", "hostname"),
        ("https://user:secret@example.com/", "credentials"),
        ("https://example.com:not-a-port/", "malformed"),
    ],
)
def test_public_network_policy_rejects_unsafe_url_shapes(url: str, reason: str) -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: _addresses("93.184.216.34"))

    with pytest.raises(UnsafeDestination, match=reason):
        policy.validate(url)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.7", "169.254.169.254", "::1", "fc00::1"])
def test_public_network_policy_rejects_any_non_public_resolution(address: str) -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: _addresses(address))

    with pytest.raises(UnsafeDestination, match="public"):
        policy.validate("https://example.com/")


def test_public_network_policy_rejects_mixed_public_and_private_dns_answers() -> None:
    policy = PublicNetworkPolicy(
        resolver=lambda *_args, **_kwargs: _addresses("93.184.216.34", "127.0.0.1")
    )

    with pytest.raises(UnsafeDestination, match="public"):
        policy.validate("https://example.com/")


@pytest.mark.parametrize("answers", [[], socket.gaierror("not found")])
def test_public_network_policy_rejects_unresolved_destinations(answers: object) -> None:
    def resolver(*_args: object, **_kwargs: object) -> list[tuple]:
        if isinstance(answers, Exception):
            raise answers
        return []

    with pytest.raises(UnsafeDestination, match="resolved"):
        PublicNetworkPolicy(resolver=resolver).validate("https://missing.example/")


def test_public_network_policy_rejects_invalid_resolver_address() -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: _addresses("not-an-ip"))

    with pytest.raises(UnsafeDestination, match="invalid address"):
        policy.validate("https://example.com/")


def test_public_network_policy_deduplicates_addresses() -> None:
    policy = PublicNetworkPolicy(
        resolver=lambda *_args, **_kwargs: _addresses("93.184.216.34", "93.184.216.34")
    )

    assert policy.validate("https://example.com/") == ("93.184.216.34",)


def test_unsafe_destination_redacts_ipv6_credentials_and_fragment() -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: [])

    with pytest.raises(UnsafeDestination) as error:
        policy.validate("https://user:secret@[2606:4700:4700::1111]/private#token")

    assert error.value.url == "https://[2606:4700:4700::1111]/private"
    assert "secret" not in str(error.value)


def test_unresolvable_hostname_raises_the_resolution_failure_subtype() -> None:
    """A name that does not resolve is a reachability failure, not an SSRF signal."""

    def resolver(*_args: object, **_kwargs: object) -> list[tuple]:
        raise socket.gaierror("not found")

    with pytest.raises(UnresolvableDestination) as caught:
        PublicNetworkPolicy(resolver=resolver).validate("https://missing.example/")

    # Still an UnsafeDestination: top-level callers keep blocking unchanged.
    assert isinstance(caught.value, UnsafeDestination)
    assert caught.value.reason == "hostname could not be resolved"


def test_empty_resolver_answer_raises_the_resolution_failure_subtype() -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: [])

    with pytest.raises(UnresolvableDestination):
        policy.validate("https://missing.example/")


def test_private_address_is_not_a_resolution_failure() -> None:
    """Private answers must stay a hard SSRF violation, never the softer subtype."""
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: _addresses("127.0.0.1"))

    with pytest.raises(UnsafeDestination) as caught:
        policy.validate("https://localhost.example/")

    assert not isinstance(caught.value, UnresolvableDestination)


def test_malformed_url_and_bad_scheme_are_not_resolution_failures() -> None:
    policy = PublicNetworkPolicy(resolver=lambda *_args, **_kwargs: _addresses("93.184.216.34"))

    for url in ("file:///etc/passwd", "https:///missing-host"):
        with pytest.raises(UnsafeDestination) as caught:
            policy.validate(url)
        assert not isinstance(caught.value, UnresolvableDestination)
