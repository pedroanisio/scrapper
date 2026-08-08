"""REST surface for collection management.

Thin adapter over the collection repository and the shared use cases: handlers
validate the optional membership rule, apply hand edits, and translate domain
errors to HTTP statuses. Membership itself is resolved by the domain, never
re-decided here.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status
from fastapi.concurrency import run_in_threadpool

from src.api.collection_schemas import (
    CollectionCreateRequest,
    CollectionDetailResponse,
    CollectionListResponse,
    CollectionMemberListResponse,
    CollectionMemberRequest,
    CollectionMemberResponse,
    CollectionRenameRequest,
    CollectionResponse,
)
from src.api.routes import DatabaseDependency
from src.application.collection import (
    CollectionNotFound,
    add_capture_to_collection,
    exclude_capture_from_collection,
    remove_capture_from_collection,
    resolve_collection_request,
)
from src.db.collection_repositories import (
    DuplicateCollectionName,
    PostgresCollectionRepository,
    build_collection_repository,
    ensure_collection_schema,
)
from src.domain.collection import InvalidCollection

router = APIRouter()

CollectionId = Annotated[int, Path(gt=0)]
ScrapId = Annotated[int, Path(gt=0)]


def get_collection_repository(database: DatabaseDependency) -> PostgresCollectionRepository:
    """Build a repository sharing the request-scoped adapter connection.

    Schema creation is lazy, as with crawls and schedules: a deployment gains
    the tables by using the endpoints, with no separate migration step to
    forget.
    """
    ensure_collection_schema(database)
    return build_collection_repository(database)


RepositoryDependency = Annotated[PostgresCollectionRepository, Depends(get_collection_repository)]


def _detail(
    repository: PostgresCollectionRepository, collection_id: int
) -> CollectionDetailResponse:
    collection = repository.get(collection_id)
    if collection is None:
        raise HTTPException(status_code=404, detail=f"collection {collection_id} not found")
    kind = repository.membership_kind(collection_id)
    assert kind is not None  # the collection exists, so its kind resolves
    return CollectionDetailResponse.from_collection_with_count(
        collection, kind, repository.count_members(collection_id)
    )


@router.post(
    "/collections",
    response_model=CollectionResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["collections"],
)
async def create_collection(
    request: CollectionCreateRequest, repository: RepositoryDependency
) -> CollectionResponse:
    """Create a collection, curated or rule-defined."""
    try:
        scope = resolve_collection_request(
            scope_kind=request.scope_kind, scope_value=request.scope_value
        )
        collection = await run_in_threadpool(
            repository.add,
            name=request.name,
            description=request.description,
            scope=scope,
        )
    except DuplicateCollectionName as exc:
        raise HTTPException(status_code=409, detail=f"collection name already in use: {exc}") from (
            exc
        )
    except (InvalidCollection, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    assert collection.id is not None
    kind = repository.membership_kind(collection.id)
    assert kind is not None
    return CollectionResponse.from_collection(collection, kind)


@router.get("/collections", response_model=CollectionListResponse, tags=["collections"])
async def list_collections(repository: RepositoryDependency) -> CollectionListResponse:
    """Every collection, ordered by name."""
    collections = await run_in_threadpool(repository.list_all)
    items = []
    for collection in collections:
        assert collection.id is not None
        kind = repository.membership_kind(collection.id)
        assert kind is not None
        items.append(CollectionResponse.from_collection(collection, kind))
    return CollectionListResponse(collections=items, total=len(items))


@router.get(
    "/collections/{collection_id}",
    response_model=CollectionDetailResponse,
    tags=["collections"],
)
async def get_collection(
    collection_id: CollectionId, repository: RepositoryDependency
) -> CollectionDetailResponse:
    """One collection, with the size of its effective member set."""
    return await run_in_threadpool(_detail, repository, collection_id)


@router.patch(
    "/collections/{collection_id}", response_model=CollectionResponse, tags=["collections"]
)
async def rename_collection(
    collection_id: CollectionId,
    request: CollectionRenameRequest,
    repository: RepositoryDependency,
) -> CollectionResponse:
    """Rename a collection, leaving its rule and edits untouched."""
    try:
        renamed = await run_in_threadpool(repository.rename, collection_id, request.name)
    except DuplicateCollectionName as exc:
        raise HTTPException(status_code=409, detail=f"collection name already in use: {exc}") from (
            exc
        )
    except InvalidCollection as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if renamed is None:
        raise HTTPException(status_code=404, detail=f"collection {collection_id} not found")
    kind = repository.membership_kind(collection_id)
    assert kind is not None
    return CollectionResponse.from_collection(renamed, kind)


@router.delete(
    "/collections/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["collections"],
)
async def delete_collection(collection_id: CollectionId, repository: RepositoryDependency) -> None:
    """Delete a collection; its membership edits cascade away."""
    deleted = await run_in_threadpool(repository.delete, collection_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"collection {collection_id} not found")


@router.get(
    "/collections/{collection_id}/members",
    response_model=CollectionMemberListResponse,
    tags=["collections"],
)
async def list_collection_members(
    collection_id: CollectionId, repository: RepositoryDependency
) -> CollectionMemberListResponse:
    """The effective member set, marking which captures were hand-picked."""
    if repository.get(collection_id) is None:
        raise HTTPException(status_code=404, detail=f"collection {collection_id} not found")
    rows = await run_in_threadpool(repository.list_members, collection_id)
    members = [CollectionMemberResponse.from_row(row) for row in rows]
    return CollectionMemberListResponse(
        collection_id=collection_id, members=members, total=len(members)
    )


@router.post(
    "/collections/{collection_id}/members",
    status_code=status.HTTP_201_CREATED,
    response_model=CollectionMemberListResponse,
    tags=["collections"],
)
async def pin_collection_member(
    collection_id: CollectionId,
    request: CollectionMemberRequest,
    database: DatabaseDependency,
    repository: RepositoryDependency,
) -> CollectionMemberListResponse:
    """Pin a capture, clearing any prior exclusion. Idempotent."""
    try:
        await run_in_threadpool(
            add_capture_to_collection,
            collection_id,
            request.scrap_id,
            store=repository,
            captures=database,
        )
    except CollectionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await list_collection_members(collection_id, repository)


@router.post(
    "/collections/{collection_id}/exclusions",
    status_code=status.HTTP_201_CREATED,
    response_model=CollectionMemberListResponse,
    tags=["collections"],
)
async def exclude_collection_member(
    collection_id: CollectionId,
    request: CollectionMemberRequest,
    database: DatabaseDependency,
    repository: RepositoryDependency,
) -> CollectionMemberListResponse:
    """Veto a capture. Exclusion overrides both a rule match and a pin."""
    try:
        await run_in_threadpool(
            exclude_capture_from_collection,
            collection_id,
            request.scrap_id,
            store=repository,
            captures=database,
        )
    except CollectionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await list_collection_members(collection_id, repository)


@router.delete(
    "/collections/{collection_id}/members/{scrap_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["collections"],
)
async def clear_collection_edit(
    collection_id: CollectionId, scrap_id: ScrapId, repository: RepositoryDependency
) -> None:
    """Drop a hand edit, returning the capture to rule control."""
    try:
        cleared = await run_in_threadpool(
            remove_capture_from_collection, collection_id, scrap_id, store=repository
        )
    except CollectionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not cleared:
        raise HTTPException(
            status_code=404,
            detail=f"collection {collection_id} has no membership edit for capture {scrap_id}",
        )
