"""Request and response models for collection management.

Kept separate from ``src/api/schemas.py`` by the same convention the crawl,
scheduler, and extractor surfaces follow.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from src.db.collection_repositories import CollectionMemberRow
from src.domain.collection import Collection, MembershipKind

ScopeKindLiteral = Literal["exact", "domain", "pattern"]


class CollectionCreateRequest(BaseModel):
    """Create a collection, optionally with a membership rule.

    Omit both scope fields for a purely curated collection. Supplying one
    without the other is rejected: a half-specified rule would silently become
    a manual collection the caller believes is rule-based.
    """

    name: str = Field(min_length=1)
    description: str | None = None
    scope_kind: ScopeKindLiteral | None = None
    scope_value: str | None = None


class CollectionRenameRequest(BaseModel):
    """Rename a collection."""

    name: str = Field(min_length=1)


class CollectionMemberRequest(BaseModel):
    """Reference one stored capture by its content id."""

    scrap_id: int = Field(gt=0)


class CollectionResponse(BaseModel):
    """A collection's definition and how it resolves membership.

    ``membership_kind`` is computed from the definition plus its hand edits, so
    a rule-based collection reports ``hybrid`` once it carries any pin or
    exclusion. It is never stored, and so cannot drift.
    """

    collection_id: int = Field(gt=0)
    name: str
    description: str | None
    scope_kind: ScopeKindLiteral | None
    scope_value: str | None
    membership_kind: str
    created_at: str
    updated_at: str

    @classmethod
    def from_collection(cls, collection: Collection, kind: MembershipKind) -> CollectionResponse:
        assert collection.id is not None  # persisted collections always carry an id
        return cls(
            collection_id=collection.id,
            name=collection.name,
            description=collection.description,
            scope_kind=collection.scope.kind.value if collection.scope else None,
            scope_value=collection.scope.value if collection.scope else None,
            membership_kind=kind.value,
            created_at=str(collection.created_at),
            updated_at=str(collection.updated_at),
        )


class CollectionDetailResponse(CollectionResponse):
    """A collection plus the size of its effective member set."""

    member_count: int = Field(ge=0)

    @classmethod
    def from_collection_with_count(
        cls, collection: Collection, kind: MembershipKind, member_count: int
    ) -> CollectionDetailResponse:
        assert collection.id is not None
        return cls(
            collection_id=collection.id,
            name=collection.name,
            description=collection.description,
            scope_kind=collection.scope.kind.value if collection.scope else None,
            scope_value=collection.scope.value if collection.scope else None,
            membership_kind=kind.value,
            created_at=str(collection.created_at),
            updated_at=str(collection.updated_at),
            member_count=member_count,
        )


class CollectionListResponse(BaseModel):
    """Every collection, ordered by name."""

    collections: list[CollectionResponse]
    total: int = Field(ge=0)


class CollectionMemberResponse(BaseModel):
    """One capture resolved as belonging to a collection.

    ``pinned`` distinguishes a hand-picked member from one the rule admitted,
    which is what lets an operator tell curation from automation.
    """

    scrap_id: int = Field(gt=0)
    url: str
    pinned: bool
    captured_at: str | None = None

    @classmethod
    def from_row(cls, row: CollectionMemberRow) -> CollectionMemberResponse:
        return cls(
            scrap_id=row.scrap_id,
            url=row.url,
            pinned=row.pinned,
            captured_at=None if row.timestamp is None else str(row.timestamp),
        )


class CollectionMemberListResponse(BaseModel):
    """The effective member set: ``(rule matches ∪ pins) - exclusions``."""

    collection_id: int = Field(gt=0)
    members: list[CollectionMemberResponse]
    total: int = Field(ge=0)
