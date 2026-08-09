"""Every domain-record field must be consciously exposed or consciously withheld.

``from_record`` classmethods copy a domain record into an API response model
field by field, by hand. Adding a field to the record and forgetting the mapping
is silent in every direction that normally catches things:

* ``mypy`` sees a valid constructor call, because the omitted field simply keeps
  its default.
* ``docs/api/openapi.json`` regenerates from the *response model*, so the docs
  gate agrees with the omission instead of flagging it.
* Feature tests assert the fields they were written for, and a field nobody
  wrote a test for is exactly the one that goes missing.

The result is a capture whose API representation quietly lacks data the database
holds — indistinguishable, from the client's side, from a capture where that
data was never collected.

These tests close that by requiring every record field to appear in one of three
declared sets: exposed under the same name, exposed under a *documented* rename,
or deliberately withheld with a stated reason. A new field belongs to none of
them, so it fails until someone decides which it is. That decision is the point;
the test cannot make it, and should not let it be skipped.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from src.api.interaction_schemas import InteractionMetadataResponse
from src.api.schemas import CaptureMetadataResponse
from src.domain.capture_job import CaptureRecord
from src.domain.interaction_session import InteractionSession

#: Record field -> response field, where the API deliberately uses a different
#: name. Each entry is a public-contract decision, not an accident: ``id`` is
#: ambiguous on the wire once several kinds of id exist, and ``scrap_id`` is
#: internal vocabulary the API surfaces as ``content_id``.
_CAPTURE_RENAMES = {
    "id": "capture_id",
    "scrap_id": "content_id",
}

#: Record fields the capture response withholds, with the reason it withholds
#: them. Absence must be a decision with a rationale, not an oversight.
_CAPTURE_WITHHELD = {
    "created_at": "capture timing is exposed via elapsed_seconds, not raw row timestamps",
    "updated_at": "same as created_at; a row's mtime is not part of the public contract",
    "screenshot_key": (
        "internal object-store key; the response exposes a presigned "
        "screenshot_url instead so the storage layout stays private"
    ),
}

#: Same two declarations for the interaction lifecycle response.
_INTERACTION_RENAMES = {"id": "session_id"}
_INTERACTION_WITHHELD: dict[str, str] = {}


def _record_fields(record: type) -> set[str]:
    return {field.name for field in dataclasses.fields(record)}


def _response_fields(model: type[Any]) -> set[str]:
    return set(model.model_fields)


PAIRS = [
    pytest.param(
        CaptureRecord,
        CaptureMetadataResponse,
        _CAPTURE_RENAMES,
        _CAPTURE_WITHHELD,
        id="capture",
    ),
    pytest.param(
        InteractionSession,
        InteractionMetadataResponse,
        _INTERACTION_RENAMES,
        _INTERACTION_WITHHELD,
        id="interaction",
    ),
]


@pytest.mark.parametrize(("record", "model", "renames", "withheld"), PAIRS)
def test_the_reflection_finds_fields_on_both_sides(
    record: type,
    model: type[Any],
    renames: dict[str, str],
    withheld: dict[str, str],
) -> None:
    """Guard the guard: two empty sets satisfy every assertion below."""
    assert len(_record_fields(record)) > 5, f"{record.__name__} reflected almost no fields"
    assert len(_response_fields(model)) > 5, f"{model.__name__} reflected almost no fields"


@pytest.mark.parametrize(("record", "model", "renames", "withheld"), PAIRS)
def test_every_record_field_is_exposed_renamed_or_declared_withheld(
    record: type,
    model: type[Any],
    renames: dict[str, str],
    withheld: dict[str, str],
) -> None:
    """A new domain field cannot reach the API layer undecided.

    This is the assertion that closes the finding. Adding a field to the record
    and forgetting the response mapping leaves it in none of the three sets, so
    the suite fails naming the field rather than shipping a response that
    silently omits it.
    """
    unaccounted = sorted(
        _record_fields(record) - _response_fields(model) - set(renames) - set(withheld)
    )

    assert not unaccounted, (
        f"{record.__name__} fields {unaccounted} are neither exposed by "
        f"{model.__name__}, nor declared as a rename, nor declared as "
        "deliberately withheld. Add the field to the response model, or record "
        "the rename or the reason for withholding it in "
        "tests/test_response_field_parity.py."
    )


@pytest.mark.parametrize(("record", "model", "renames", "withheld"), PAIRS)
def test_declared_renames_land_on_a_real_response_field(
    record: type,
    model: type[Any],
    renames: dict[str, str],
    withheld: dict[str, str],
) -> None:
    """A rename whose target does not exist hides the field it claims to cover.

    Without this, misspelling the target silently re-exempts the source field:
    the previous test sees it in ``renames`` and stops looking.
    """
    record_names = _record_fields(record)
    response_names = _response_fields(model)

    for source, target in sorted(renames.items()):
        assert source in record_names, f"rename source {source!r} is not a {record.__name__} field"
        assert target in response_names, (
            f"rename {source!r} -> {target!r} names no field on {model.__name__}"
        )


@pytest.mark.parametrize(("record", "model", "renames", "withheld"), PAIRS)
def test_withheld_fields_are_real_and_actually_withheld(
    record: type,
    model: type[Any],
    renames: dict[str, str],
    withheld: dict[str, str],
) -> None:
    """A withheld declaration must describe reality, with a stated reason.

    Two failure modes: naming a field the record does not have (dead exemption
    that will silently cover a future field of that name), and naming a field the
    response *does* expose (a stale note claiming data is private when it ships).
    """
    record_names = _record_fields(record)
    response_names = _response_fields(model)

    for name, reason in sorted(withheld.items()):
        assert name in record_names, f"withheld field {name!r} is not a {record.__name__} field"
        assert name not in response_names, (
            f"{name!r} is declared withheld but {model.__name__} exposes it; delete the declaration"
        )
        assert len(reason) > 20, f"withheld field {name!r} needs a real reason, got {reason!r}"


@pytest.mark.parametrize(("record", "model", "renames", "withheld"), PAIRS)
def test_from_record_populates_every_exposed_field(
    record: type,
    model: type[Any],
    renames: dict[str, str],
    withheld: dict[str, str],
) -> None:
    """A field the model declares but ``from_record`` never sets is dead.

    Field presence on the model is not the same as the mapping being wired: an
    exposed field left at its default returns ``None`` forever, which reads to a
    client exactly like absent data. Checked by reading the source of the
    ``from_record`` body, because a value-level check would need a fully
    populated record for every model.
    """
    import inspect

    source = inspect.getsource(model.from_record.__func__)
    # Fields the response supplies from somewhere other than the record.
    externally_supplied = {"screenshot_url"}
    for field in sorted(_response_fields(model) - externally_supplied):
        assert f"{field}=" in source, (
            f"{model.__name__}.{field} is declared but never assigned in "
            "from_record; it would silently stay at its default"
        )
