"""Network policy for browser requests to untrusted destinations."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

type Resolver = Callable[..., list[tuple[Any, ...]]]


def _redact_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname or ""
    except ValueError:
        return "<malformed-url>"
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        port = ""
    return urlunsplit((parsed.scheme, f"{hostname}{port}", parsed.path, parsed.query, ""))


class UnsafeDestination(ValueError):
    """A browser request violates the public-network-only policy."""

    def __init__(self, url: str, reason: str) -> None:
        self.url = _redact_url(url)
        self.reason = reason
        super().__init__(f"Unsafe destination: {reason}")


class UnresolvableDestination(UnsafeDestination):
    """A request target has no DNS answer at all.

    This is a reachability failure, not an SSRF signal: a name that resolves
    to nothing cannot reach a private network. Navigation targets still
    refuse it (the capture cannot proceed), but sub-resource guards may let
    the individual request fail without condemning the whole capture.
    """


class PublicNetworkPolicy:
    """Allow HTTP(S) requests only when every DNS answer is globally routable."""

    def __init__(self, *, resolver: Resolver | None = None) -> None:
        self._resolver = resolver or socket.getaddrinfo

    def validate(self, url: str) -> tuple[str, ...]:
        """Validate one browser request and return its unique public addresses."""
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise UnsafeDestination(url, "URL is malformed") from exc
        if parsed.scheme not in {"http", "https"}:
            raise UnsafeDestination(url, "scheme must be http or https")
        if parsed.hostname is None:
            raise UnsafeDestination(url, "hostname is required")
        if parsed.username is not None or parsed.password is not None:
            raise UnsafeDestination(url, "embedded credentials are not allowed")

        try:
            answers = self._resolver(
                parsed.hostname,
                port,
                type=socket.SOCK_STREAM,
            )
        except (socket.gaierror, UnicodeError) as exc:
            raise UnresolvableDestination(url, "hostname could not be resolved") from exc
        if not answers:
            raise UnresolvableDestination(url, "hostname could not be resolved")

        addresses: list[str] = []
        for answer in answers:
            address = str(answer[4][0]).split("%", maxsplit=1)[0]
            try:
                parsed_address = ipaddress.ip_address(address)
            except ValueError as exc:
                raise UnsafeDestination(url, "resolver returned an invalid address") from exc
            if not parsed_address.is_global:
                raise UnsafeDestination(url, "hostname must resolve only to public addresses")
            if address not in addresses:
                addresses.append(address)
        return tuple(addresses)
