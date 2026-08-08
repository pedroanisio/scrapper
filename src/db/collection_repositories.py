"""Collection persistence: definitions, pins, and exclusions.

Adapters live here; the domain owns the membership rule. This module never
re-decides what belongs to a collection — it loads candidate rows and asks
:meth:`src.domain.collection.Collection.includes`, so the SQL and the domain
cannot disagree.

Rule matching is deliberately resolved in Python rather than translated to SQL.
``UrlScope`` supports exact, domain (suffix-aware, via ``urlsplit``), and
regex-pattern kinds; expressing those three in SQL would mean a second matcher
whose ``LIKE``/``~`` semantics drift from the Python one the moment a scope kind
changes. The same value object already resolves HXL extractor scopes, so a
collection scoped to ``example.com`` matches exactly what an extractor scoped
to ``example.com`` matches.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.domain.collection import Collection, MembershipKind
from src.domain.scoping import ScopeKind, UrlScope

__all__ = [
    "CollectionMemberRow",
    "DuplicateCollectionName",
    "PostgresCollectionRepository",
    "build_collection_repository",
    "collection_schema_exists",
    "ensure_collection_schema",
]


class DuplicateCollectionName(ValueError):
    """Raised when a collection name is already in use."""


@dataclass(frozen=True)
class CollectionMemberRow:
    """One capture resolved as belonging to a collection."""

    scrap_id: int
    url: str
    pinned: bool
    timestamp: datetime | str | None = None


def _scope_of(kind: str | None, value: str | None) -> UrlScope | None:
    if not kind or value is None:
        return None
    return UrlScope(ScopeKind(kind), value)


class PostgresCollectionRepository:
    """Collection persistence over an existing psycopg connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    # -- schema ---------------------------------------------------------------

    def create_schema(self) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS collections (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT,
                    scope_kind TEXT,
                    scope_value TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            # One row per hand edit. `excluded` distinguishes a pin from a veto,
            # so a single table carries both axes and a capture cannot be
            # simultaneously pinned and excluded.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS collection_members (
                    id SERIAL PRIMARY KEY,
                    collection_id INTEGER NOT NULL
                        REFERENCES collections(id) ON DELETE CASCADE,
                    scrap_id INTEGER NOT NULL
                        REFERENCES scraps(id) ON DELETE CASCADE,
                    excluded BOOLEAN NOT NULL DEFAULT FALSE,
                    added_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(collection_id, scrap_id)
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_collection_members_scrap "
                "ON collection_members(scrap_id)"
            )

    # -- definitions ----------------------------------------------------------

    def add(
        self, *, name: str, description: str | None = None, scope: UrlScope | None = None
    ) -> Collection:
        """Validate through the domain, then persist."""
        now = datetime.now(UTC)
        # Construct first: an invalid name must never reach storage.
        collection = Collection.create(name=name, description=description, scope=scope, now=now)
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM collections WHERE name = %s", (collection.name,))
            if cursor.fetchone() is not None:
                raise DuplicateCollectionName(collection.name)
            cursor.execute(
                """
                INSERT INTO collections
                    (name, description, scope_kind, scope_value, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    collection.name,
                    collection.description,
                    scope.kind.value if scope else None,
                    scope.value if scope else None,
                    now,
                    now,
                ),
            )
            row = cursor.fetchone()
        assert row is not None  # RETURNING id always yields a row
        return Collection(
            id=int(row[0]),
            name=collection.name,
            description=collection.description,
            scope=scope,
            created_at=now,
            updated_at=now,
        )

    def get(self, collection_id: int) -> Collection | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, name, description, scope_kind, scope_value, created_at, updated_at "
                "FROM collections WHERE id = %s",
                (collection_id,),
            )
            row = cursor.fetchone()
        return None if row is None else self._to_collection(row)

    def get_by_name(self, name: str) -> Collection | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, name, description, scope_kind, scope_value, created_at, updated_at "
                "FROM collections WHERE name = %s",
                (name,),
            )
            row = cursor.fetchone()
        return None if row is None else self._to_collection(row)

    def list_all(self) -> list[Collection]:
        """Every collection, ordered by name so listings diff cleanly."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, name, description, scope_kind, scope_value, created_at, updated_at "
                "FROM collections ORDER BY name"
            )
            rows = cursor.fetchall()
        return [self._to_collection(row) for row in rows]

    def rename(self, collection_id: int, name: str) -> Collection | None:
        current = self.get(collection_id)
        if current is None:
            return None
        renamed = current.rename(name, now=datetime.now(UTC))
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM collections WHERE name = %s AND id <> %s",
                (renamed.name, collection_id),
            )
            if cursor.fetchone() is not None:
                raise DuplicateCollectionName(renamed.name)
            cursor.execute(
                "UPDATE collections SET name = %s, updated_at = %s WHERE id = %s",
                (renamed.name, renamed.updated_at, collection_id),
            )
        return renamed

    def delete(self, collection_id: int) -> bool:
        with self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM collections WHERE id = %s", (collection_id,))
            return bool(cursor.rowcount > 0)

    # -- membership edits -----------------------------------------------------

    def add_member(self, collection_id: int, scrap_id: int) -> None:
        """Pin a capture. Idempotent, and clears any prior exclusion."""
        self._upsert_edit(collection_id, scrap_id, excluded=False)

    def exclude_member(self, collection_id: int, scrap_id: int) -> None:
        """Veto a capture, whether a rule or a pin admitted it."""
        self._upsert_edit(collection_id, scrap_id, excluded=True)

    def _upsert_edit(self, collection_id: int, scrap_id: int, *, excluded: bool) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO collection_members (collection_id, scrap_id, excluded, added_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (collection_id, scrap_id)
                DO UPDATE SET excluded = EXCLUDED.excluded
                """,
                (collection_id, scrap_id, excluded, datetime.now(UTC)),
            )

    def remove_member(self, collection_id: int, scrap_id: int) -> bool:
        """Drop a hand edit entirely, returning the capture to rule control."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM collection_members WHERE collection_id = %s AND scrap_id = %s",
                (collection_id, scrap_id),
            )
            return bool(cursor.rowcount > 0)

    def reinstate_member(self, collection_id: int, scrap_id: int) -> bool:
        """Clear an exclusion so the rule may admit the capture again."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM collection_members "
                "WHERE collection_id = %s AND scrap_id = %s AND excluded",
                (collection_id, scrap_id),
            )
            return bool(cursor.rowcount > 0)

    # -- resolution -----------------------------------------------------------

    def list_members(self, collection_id: int) -> list[CollectionMemberRow]:
        """Resolve the effective set: ``(rule ∪ pins) - exclusions``.

        Candidates are narrowed in SQL — every hand-edited capture, plus every
        scrap when a rule exists — and the decision itself is delegated to the
        domain so this never becomes a second implementation of the rule.
        """
        collection = self.get(collection_id)
        if collection is None:
            return []
        edits = self._edits(collection_id)
        with self.connection.cursor() as cursor:
            if collection.scope is None:
                # Manual: only hand-picked captures are candidates. A NULL scope
                # must never degrade into "match every scrap".
                if not edits:
                    return []
                cursor.execute(
                    "SELECT id, url, timestamp FROM scraps WHERE id = ANY(%s) ORDER BY id",
                    (list(edits),),
                )
            else:
                # Narrow in SQL where it is cheap and provably conservative, so
                # the corpus is not fully scanned per listing. EXACT and DOMAIN
                # admit only URLs containing the scope value, so this prefilter
                # can never drop a URL the domain would have accepted; the
                # domain still makes the final call on every surviving row.
                # PATTERN is a Python regex with no safe SQL equivalent, so it
                # falls back to a full scan rather than risk a mismatch.
                # Pins are unioned in explicitly: a pinned capture may sit
                # outside the scope, so narrowing on the scope alone would drop
                # it. The prefilter bounds the rule side only.
                prefilter, params = self._prefilter(collection.scope)
                if not prefilter:
                    # No safe SQL narrowing for this scope kind (PATTERN), so
                    # every scrap is a candidate. Crucially this is NOT the same
                    # as "no rule": restricting to edited rows here would drop
                    # every capture the regex admits.
                    cursor.execute("SELECT id, url, timestamp FROM scraps ORDER BY id")
                elif edits:
                    cursor.execute(
                        f"SELECT id, url, timestamp FROM scraps{prefilter} "
                        "OR id = ANY(%s) ORDER BY id",
                        (*params, list(edits)),
                    )
                else:
                    cursor.execute(
                        f"SELECT id, url, timestamp FROM scraps{prefilter} ORDER BY id", params
                    )
            rows = cursor.fetchall()

        members: list[CollectionMemberRow] = []
        for scrap_id, url, timestamp in rows:
            excluded = edits.get(scrap_id) is True
            pinned = edits.get(scrap_id) is False
            if collection.includes(url=url, pinned=pinned, excluded=excluded):
                members.append(
                    CollectionMemberRow(
                        scrap_id=int(scrap_id), url=url, pinned=pinned, timestamp=timestamp
                    )
                )
        return members

    def count_members(self, collection_id: int) -> int:
        """Size of the effective set, resolved by the same rule as the listing."""
        return len(self.list_members(collection_id))

    def membership_kind(self, collection_id: int) -> MembershipKind | None:
        collection = self.get(collection_id)
        if collection is None:
            return None
        return collection.membership_kind_with_edits(
            has_manual_edits=bool(self._edits(collection_id))
        )

    @staticmethod
    def _prefilter(scope: UrlScope) -> tuple[str, tuple[Any, ...]]:
        """Build a conservative SQL narrowing for a scope, or none.

        Conservative means: it may admit rows the domain will reject, but never
        rejects one the domain would admit. That asymmetry is what keeps this an
        optimization rather than a competing implementation of the rule.
        """
        if scope.kind is ScopeKind.EXACT:
            return " WHERE url = %s", (scope.value,)
        if scope.kind is ScopeKind.DOMAIN:
            # Any URL whose hostname is or ends with the domain necessarily
            # contains it as a substring; the domain check rejects the rest
            # (e.g. a path that merely mentions the name).
            return " WHERE url LIKE %s", (f"%{scope.value}%",)
        return "", ()

    def _edits(self, collection_id: int) -> dict[int, bool]:
        """Map scrap_id -> excluded, for every hand edit on this collection."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT scrap_id, excluded FROM collection_members WHERE collection_id = %s",
                (collection_id,),
            )
            return {int(scrap_id): bool(excluded) for scrap_id, excluded in cursor.fetchall()}

    @staticmethod
    def _to_collection(row: Any) -> Collection:
        return Collection(
            id=int(row[0]),
            name=row[1],
            description=row[2],
            scope=_scope_of(row[3], row[4]),
            created_at=row[5],
            updated_at=row[6],
        )


def build_collection_repository(database: Any) -> PostgresCollectionRepository:
    """Return the collection repository for the adapter's connection."""
    return PostgresCollectionRepository(database.connection)


def ensure_collection_schema(database: Any) -> None:
    """Create the collection tables for the adapter's connection (idempotent)."""
    build_collection_repository(database).create_schema()


def collection_schema_exists(database: Any) -> bool:
    """Report whether collection tables exist, without creating them."""
    with database.connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('collections')")
        row = cursor.fetchone()
    return row is not None and row[0] is not None
