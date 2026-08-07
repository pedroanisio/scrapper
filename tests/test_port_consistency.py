"""Consistency guard for the service ports declared across deployment artifacts.

Closes drift-risk-map finding #12 (MODERATE). The report names two sites
(``src/config.py`` and ``docker-compose.yml``); reading the tree found **six**:

* ``src/config.py`` — inside the ``scraper_api_url`` default (``http://web:5006/api``)
* ``src/admin/app.py`` — ``app.run(..., port=5007)``
* ``Dockerfile`` — ``EXPOSE`` and the uvicorn ``CMD``
* ``Makefile`` — the ``run`` and ``admin`` targets
* ``docker-compose.yml`` — published port maps, the uvicorn command, the
  healthcheck URL, and ``SCRAPER_API_URL``

Nothing ties them together. Changing the API port in ``docker-compose.yml``
without updating ``SCRAPER_API_URL`` leaves the admin UI pointing at a closed
port: no build error, no type error, no test failure — just a broken button in
production. That is a **runtime-error** propagation mode with no guard.

These tests assert the ports agree across every artifact that names them. They
are intentionally value-based rather than templating the artifacts: generating
compose from config is the report's structural fix and is a larger change, while
this makes the existing duplication *loud* immediately.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from src.config import settings

COMPOSE = Path("docker-compose.yml")
DOCKERFILE = Path("Dockerfile")
MAKEFILE = Path("Makefile")
ADMIN_APP = Path("src/admin/app.py")

#: The canonical ports. ``API_PORT`` is derived from the one value that is real
#: configuration (``scraper_api_url``); the admin port is read from its only
#: declaration in Python. Everything else must agree with these.
API_PORT = urlsplit(str(settings.scraper_api_url)).port or 5006


def _admin_port_from_source() -> int:
    """The port the admin app binds when run directly."""
    match = re.search(r"app\.run\([^)]*port=(\d+)", ADMIN_APP.read_text(encoding="utf-8"))
    assert match, f"could not find the admin app.run(port=...) declaration in {ADMIN_APP}"
    return int(match.group(1))


ADMIN_PORT = _admin_port_from_source()


def test_canonical_ports_are_plausible() -> None:
    """Guard the guard: unresolved ports would make the comparisons vacuous."""
    assert API_PORT and 1 <= API_PORT <= 65535, f"implausible API port: {API_PORT}"
    assert ADMIN_PORT and 1 <= ADMIN_PORT <= 65535, f"implausible admin port: {ADMIN_PORT}"
    assert API_PORT != ADMIN_PORT, "the API and admin ports must differ"


def test_compose_publishes_both_service_ports() -> None:
    """``docker-compose.yml`` must publish the API and admin ports it is expected to."""
    compose = COMPOSE.read_text(encoding="utf-8")
    published = set(re.findall(r'"[\d.]*:?(\d+):(\d+)"', compose))
    published_container_ports = {int(container) for _host, container in published}
    for port, label in ((API_PORT, "API"), (ADMIN_PORT, "admin")):
        assert port in published_container_ports, (
            f"{COMPOSE} does not publish the {label} port {port}. "
            f"Published container ports: {sorted(published_container_ports)}"
        )


def test_compose_scraper_api_url_matches_the_api_port() -> None:
    """The admin service's ``SCRAPER_API_URL`` must point at the API's real port.

    This is the specific silent failure finding #12 describes: the admin UI
    resolves the API through this variable, so a port change here or in the API
    service breaks every admin→API call with no signal at build or test time.
    """
    compose = COMPOSE.read_text(encoding="utf-8")
    match = re.search(r"SCRAPER_API_URL:\s*(\S+)", compose)
    assert match, f"{COMPOSE} does not set SCRAPER_API_URL for the admin service"
    configured_port = urlsplit(match.group(1)).port
    assert configured_port == API_PORT, (
        f"{COMPOSE} points SCRAPER_API_URL at port {configured_port} but the API "
        f"listens on {API_PORT}; the admin UI would call a closed port."
    )


def test_compose_api_command_binds_the_api_port() -> None:
    """The uvicorn command in compose must bind the same port compose publishes."""
    compose = COMPOSE.read_text(encoding="utf-8")
    bound = {int(port) for port in re.findall(r'"--port",\s*"(\d+)"', compose)}
    assert API_PORT in bound, (
        f"{COMPOSE} never binds uvicorn to {API_PORT}; bound ports: {sorted(bound)}"
    )


def test_compose_healthcheck_targets_the_api_port() -> None:
    """The API's healthcheck must target the port the API actually binds.

    Other services (capture, interaction) legitimately healthcheck their own
    ports, so this asserts the API port is among them rather than demanding a
    single value — while :func:`test_every_compose_healthcheck_port_is_bound`
    below covers those services with the same invariant.
    """
    compose = COMPOSE.read_text(encoding="utf-8")
    health_ports = {int(port) for port in re.findall(r"localhost:(\d+)/health", compose)}
    assert health_ports, f"{COMPOSE} declares no localhost health check URL"
    assert API_PORT in health_ports, (
        f"{COMPOSE} healthchecks target {sorted(health_ports)}, none of which is the "
        f"API port {API_PORT}; the API would be reported unhealthy."
    )


def test_every_compose_healthcheck_port_is_bound_by_some_service() -> None:
    """No healthcheck may target a port that nothing in compose listens on.

    Generalises the API case to every service: a healthcheck pointed at an
    unbound port fails forever, and the only symptom is a container stuck
    ``unhealthy``. Catches a port renamed in a ``command`` but not its probe.
    """
    compose = COMPOSE.read_text(encoding="utf-8")
    health_ports = {int(port) for port in re.findall(r"localhost:(\d+)/health", compose)}
    bound = {int(port) for port in re.findall(r'"--port",\s*"(\d+)"', compose)}
    # Ports published or declared for internal service discovery also count as
    # listening, since not every service is started via an explicit --port.
    bound |= {int(container) for _host, container in re.findall(r'"[\d.]*:?(\d+):(\d+)"', compose)}
    bound |= {int(port) for port in re.findall(r'^\s+-\s+"(\d{4,5})"\s*$', compose, re.MULTILINE)}
    unbound = sorted(health_ports - bound)
    assert not unbound, (
        f"{COMPOSE} healthchecks target ports nothing listens on: {unbound}. "
        f"Bound ports: {sorted(bound)}"
    )


def test_compose_service_urls_point_at_ports_that_are_bound() -> None:
    """Every ``*_SERVICE_URL`` / ``*_API_URL`` must name a port some service binds.

    The admin→API coupling is one instance of a general pattern: services locate
    each other through URL environment variables holding a hardcoded port. A port
    changed on the listening side leaves every caller pointing at a closed port,
    silently.
    """
    compose = COMPOSE.read_text(encoding="utf-8")
    referenced: dict[str, int] = {}
    for name, url in re.findall(r"([A-Z_]*(?:SERVICE|API)_URL):\s*(\S+)", compose):
        port = urlsplit(url).port
        if port is not None:
            referenced[name] = port

    assert referenced, f"{COMPOSE} declares no service URLs with explicit ports"

    bound = {int(port) for port in re.findall(r'"--port",\s*"(\d+)"', compose)}
    bound |= {int(container) for _host, container in re.findall(r'"[\d.]*:?(\d+):(\d+)"', compose)}
    bound |= {int(port) for port in re.findall(r'^\s+-\s+"(\d{4,5})"\s*$', compose, re.MULTILINE)}

    broken = sorted(
        f"{name}->{port}" for name, port in referenced.items() if port not in bound
    )
    assert not broken, (
        f"{COMPOSE} service URLs reference ports nothing binds: {broken}. "
        f"Bound ports: {sorted(bound)}"
    )


def test_dockerfile_exposes_and_binds_the_service_ports() -> None:
    """``EXPOSE`` and the default ``CMD`` must agree with the canonical ports."""
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    exposed = {
        int(port)
        for line in re.findall(r"^EXPOSE\s+(.+)$", dockerfile, re.MULTILINE)
        for port in re.findall(r"\d+", line)
    }
    for port, label in ((API_PORT, "API"), (ADMIN_PORT, "admin")):
        assert port in exposed, (
            f"{DOCKERFILE} does not EXPOSE the {label} port {port}; exposed: {sorted(exposed)}"
        )
    bound = {int(port) for port in re.findall(r'"--port",\s*"(\d+)"', dockerfile)}
    assert API_PORT in bound, (
        f"{DOCKERFILE} CMD does not bind the API port {API_PORT}; bound: {sorted(bound)}"
    )


@pytest.mark.parametrize(
    ("port", "label"), [(API_PORT, "API"), (ADMIN_PORT, "admin")], ids=["api", "admin"]
)
def test_makefile_targets_use_the_canonical_ports(port: int, label: str) -> None:
    """The developer-facing ``make run`` / ``make admin`` ports must match deployment.

    A Makefile that starts the API on a different port than compose sends the
    admin UI to produces a confusing local-only failure.
    """
    makefile = MAKEFILE.read_text(encoding="utf-8")
    assert str(port) in makefile, (
        f"{MAKEFILE} never mentions the {label} port {port}, so local runs will not "
        "match the deployed topology."
    )
