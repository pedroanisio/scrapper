"""Contract guard between the admin UI and the REST API it calls over HTTP.

Closes drift-risk-map finding #3 and #6 (CRITICAL / HIGH). The admin UI reaches
the API by building a URL string — ``f"{settings.scraper_api_url}/scrape"`` in
:mod:`src.admin.app` — and reads the JSON response through untyped
``payload.get(...)`` keys. Every existing admin test monkeypatches
``submit_scrape`` or patches ``urlopen``, so the real path string is never
compared against the real route table and the real payload keys are never
compared against the response model. Renaming the route or a response field
keeps ``mypy``, ``docs-check`` and the whole admin suite green while the
operator gets a 404 or a ``None`` capture id in production.

These tests assert the coupling against the authorities themselves — the
FastAPI route table and the Pydantic response model — with no HTTP, no network
and no mocking of the thing under test.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest

from src.api.schemas import ScrapeAcceptedResponse
from src.app import create_app
from src.config import settings

#: Paths the admin UI builds from ``scraper_api_url`` plus a hardcoded suffix,
#: mapped to the HTTP method it issues. Extend this whenever the admin gains a
#: new outbound API call.
#:
#: Placeholders are spelled exactly as the route table declares them, so a
#: renamed path *segment* fails here while the admin's f-string interpolation of
#: a concrete id stays irrelevant to the comparison.
ADMIN_API_CALLS: tuple[tuple[str, str], ...] = (
    ("/scrape", "post"),
    # Operator-only visible-browser interaction endpoints, built in
    # ``_interaction_api_request``.
    ("/captures/{capture_id}/interaction-sessions", "post"),
    ("/interaction-sessions/{session_id}/resolve", "post"),
    ("/interaction-sessions/{session_id}", "delete"),
)

#: Response keys the admin reads off the /scrape JSON payload by dict key.
ADMIN_READ_SCRAPE_KEYS: tuple[str, ...] = ("capture_id",)


@pytest.fixture(scope="module")
def api_paths() -> dict[str, dict[str, Any]]:
    """The live FastAPI route table — the authority on what paths exist."""
    return cast(dict[str, dict[str, Any]], create_app().openapi()["paths"])


def _admin_request_path(suffix: str) -> str:
    """Resolve what the admin actually requests, mirroring its URL construction."""
    base = str(settings.scraper_api_url).rstrip("/")
    return urlsplit(f"{base}{suffix}").path


def test_api_route_table_is_not_empty(api_paths: dict[str, dict[str, Any]]) -> None:
    """Guard the guard: an empty route table would make the assertions below vacuous."""
    assert api_paths, "FastAPI exposed no paths; the app failed to build"


@pytest.mark.parametrize(("suffix", "method"), ADMIN_API_CALLS)
def test_admin_target_path_exists_in_api(
    suffix: str, method: str, api_paths: dict[str, dict[str, Any]]
) -> None:
    """The path the admin UI builds must exist in the API's real route table."""
    requested = _admin_request_path(suffix)
    assert requested in api_paths, (
        f"admin requests {requested!r}, which is not a registered API route. "
        f"Known paths: {sorted(api_paths)}"
    )


@pytest.mark.parametrize(("suffix", "method"), ADMIN_API_CALLS)
def test_admin_target_path_supports_the_method_used(
    suffix: str, method: str, api_paths: dict[str, dict[str, Any]]
) -> None:
    """The route must accept the HTTP method the admin issues against it."""
    requested = _admin_request_path(suffix)
    operations = api_paths.get(requested, {})
    assert method in operations, (
        f"admin issues {method.upper()} {requested}, but the route only supports "
        f"{sorted(operations)}"
    )


def test_admin_outbound_api_calls_are_all_declared_here() -> None:
    """Every API path the admin source builds must appear in ``ADMIN_API_CALLS``.

    Without this, the guard silently stops covering the coupling as the admin
    grows: a new outbound call would simply never be checked. Scanning the source
    for the suffixes it constructs keeps the declared list honest.
    """
    source = Path("src/admin/app.py").read_text(encoding="utf-8")

    # Outbound API suffixes only. Two construction sites exist:
    #   1. f"{settings.scraper_api_url}<suffix>"
    #   2. _interaction_api_request("<suffix>", method=...)
    # Flask's own inbound @app.get("/captures/<int:capture_id>") decorators use
    # angle-bracket converters and must not be collected here — they are the
    # admin's own routes, not calls into the REST API.
    outbound = set(re.findall(r'\{settings\.scraper_api_url\}([^"\']+)', source))
    outbound |= set(re.findall(r'_interaction_api_request\(\s*f?["\']([^"\']+)', source))

    def normalise(suffix: str) -> str:
        """Rewrite f-string interpolations into the route table's placeholders."""
        suffix = suffix.replace("{capture_id}", "{capture_id}")
        return re.sub(r"\{(\w*session_id)\}", "{session_id}", suffix)

    # ``{path}`` is the forwarding parameter inside _interaction_api_request
    # itself; the concrete suffixes come from its call sites, matched above.
    found = {
        normalise(suffix)
        for suffix in outbound
        if "<" not in suffix and suffix.strip() not in {"{path}"}
    }
    declared = {suffix for suffix, _ in ADMIN_API_CALLS}
    undeclared = sorted(found - declared)
    assert not undeclared, (
        f"src/admin/app.py builds API paths not covered by ADMIN_API_CALLS: {undeclared}. "
        "Add them so the contract stays guarded."
    )


@pytest.mark.parametrize("key", ADMIN_READ_SCRAPE_KEYS)
def test_admin_read_keys_exist_on_the_scrape_response_model(key: str) -> None:
    """Keys the admin reads by ``dict.get`` must be real fields on the response model.

    Without this, renaming a response field degrades silently: ``dict.get``
    returns ``None`` and the flash message shows a missing capture id rather
    than raising anywhere a test would notice.
    """
    assert key in ScrapeAcceptedResponse.model_fields, (
        f"admin reads payload[{key!r}] but ScrapeAcceptedResponse declares "
        f"{sorted(ScrapeAcceptedResponse.model_fields)}"
    )


def test_scrape_route_advertises_the_response_model_the_admin_parses(
    api_paths: dict[str, dict[str, Any]],
) -> None:
    """The /scrape success response schema must be the model whose keys the admin reads.

    Ties the two halves of the contract together: asserting the field exists on
    the model is only meaningful if that model is what the route actually returns.
    """
    requested = _admin_request_path("/scrape")
    operation = api_paths[requested]["post"]
    assert isinstance(operation, dict)
    responses = operation["responses"]
    assert isinstance(responses, dict)

    # Derive the success response rather than pinning one status code: the route
    # legitimately returns 202 for the async capture path and could move between
    # 2xx codes. What must not drift is which model that response carries.
    success_codes = sorted(code for code in responses if code.startswith("2"))
    assert success_codes, f"POST {requested} declares no 2xx response: {sorted(responses)}"

    schema_refs = " ".join(
        str(responses[code].get("content", {}).get("application/json", {}).get("schema", ""))
        for code in success_codes
    )
    assert ScrapeAcceptedResponse.__name__ in schema_refs, (
        f"POST {requested} success responses {success_codes} do not reference "
        f"{ScrapeAcceptedResponse.__name__}: {schema_refs}"
    )
