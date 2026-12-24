"""The ``/batches`` routes — CRUD over :class:`~mf_service.domain.Batch`.

Every route is scoped to the calling user (the ``X-User-Id`` header, via
:data:`~mf_service.core.deps.UserIdDep`): a user only ever sees or affects their
own batches, and another user's batch id reads as *not found*. The file routes
resolve the batch by ``(user_id, batch_id)`` before touching storage, so a
missing or other-user batch is a ``404`` and never reaches the object store.

Creating a batch uses a signed-URL upload flow (client ``PUT``s each file
straight to object storage, then confirms via ``POST /batches/{id}/complete``) so
the bytes never pass through this service; the per-route docstrings below and the
README cover the steps.

The routes stay thin. Persistence and the per-user name-uniqueness invariant
live in the :class:`~mf_service.repository.BatchRepository`; the routes only
translate domain errors into HTTP status codes — a duplicate name into
``409 Conflict`` and a missing batch or file into ``404 Not Found`` — in one
place via the handlers registered at the bottom of this module (wired up by the
app factory).
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Awaitable, Callable
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response

from mf_service.core.deps import BatchRepositoryDep, BatchStorageDep, UserIdDep
from mf_service.domain import REQUIRED_BATCH_FILES, Batch, BatchStatus
from mf_service.repository import DEFAULT_LIST_LIMIT, BatchNotConfirmableError
from mf_service.schemas import (
    BatchCreatedResponse,
    BatchCreateRequest,
    BatchFileResponse,
    BatchResponse,
    BatchUpdateRequest,
)
from mf_service.storage import ObjectNotFoundError

router = APIRouter(prefix="/batches", tags=["batches"])

# Public surface: the router plus the exception handlers the app factory
# registers (defined at the bottom of this module).
__all__ = [
    "router",
    "batch_not_found_handler",
    "duplicate_name_handler",
    "object_not_found_handler",
    "batch_not_processable_handler",
    "batch_not_confirmable_handler",
]

# Pagination bounds for GET /batches. The default page size is the repository's
# DEFAULT_LIST_LIMIT (one source of truth); an explicit ?limit= is clamped to
# _MAX_LIST_LIMIT so a caller can't ask for an unbounded page.
_MAX_LIST_LIMIT = 500


def _content_disposition(filename: str) -> str:
    """Build a safe ``attachment`` ``Content-Disposition`` for a download.

    ``filename`` is caller-controlled (a URL path segment), so interpolating it
    raw would be unsafe — a ``"`` breaks out of the quoted form and a control
    character could corrupt the header. Per RFC 6266 we emit a plain ``filename``
    (ASCII, quotes/backslashes/control chars stripped) as a legacy fallback plus
    an RFC 5987 ``filename*`` carrying the full UTF-8 name percent-encoded.

    A fully non-ASCII name (e.g. all-CJK) strips to the empty string, which would
    emit ``filename=""``; fall back to ``"download"`` so the legacy header always
    names something. Modern clients prefer ``filename*`` and keep the real name.
    """
    ascii_fallback = (
        "".join(ch for ch in filename if ch.isprintable() and ch not in '"\\')
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    encoded = quote(filename, safe="")
    return (
        f'attachment; filename="{ascii_fallback or "download"}"; '
        f"filename*=UTF-8''{encoded}"
    )


@router.post(
    "",
    response_model=BatchCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a batch",
    responses={
        status.HTTP_409_CONFLICT: {"description": "Name already in use"},
    },
)
def create_batch(
    body: BatchCreateRequest,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> BatchCreatedResponse:
    """Create a batch and return it with signed upload URLs for its files.

    A JSON ``{"name": ...}`` body, optionally with the abundance ``statistic``,
    ``measure`` and grouping ``fields`` (how the abundances tab(s) are computed;
    omitting ``fields`` lets the engine choose the grouping column(s)). The owning
    user comes from the ``X-User-Id`` header, and the id, timestamps, and initial
    ``creating`` status are server-assigned. Returns ``409`` if the name is already
    taken for this user.

    The response carries the batch (status ``creating``) and one short-lived
    signed URL per file in :data:`~mf_service.domain.REQUIRED_BATCH_FILES`. The
    client uploads each file directly to object storage via its URL (a ``PUT``),
    then calls ``POST /batches/{id}/complete`` to move the batch to ``created``.
    """
    created = repo.create(
        Batch(
            user_id=user_id,
            name=body.name,
            statistic=body.statistic,
            measure=body.measure,
            fields=tuple(body.fields) if body.fields is not None else None,
        )
    )
    upload_urls = storage.signed_upload_urls(created.id, REQUIRED_BATCH_FILES)
    return BatchCreatedResponse(
        batch=BatchResponse.from_domain(created), upload_urls=upload_urls
    )


@router.post(
    "/{batch_id}/complete",
    response_model=BatchResponse,
    summary="Confirm a batch's uploads and mark it created",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
        status.HTTP_409_CONFLICT: {
            "description": "Files still missing, or the batch is not 'creating'"
        },
    },
)
def complete_batch(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> BatchResponse:
    """Confirm a batch's uploads are done and move it to ``created``.

    Call this once every file returned by ``POST /batches`` has been uploaded to
    its signed URL. The route resolves the batch by ``(user_id, batch_id)`` —
    ``404`` if missing or another user's — then checks that every file in
    :data:`~mf_service.domain.REQUIRED_BATCH_FILES` is present in storage,
    returning ``409`` with the missing names if any are absent (so a premature or
    partial upload can't be marked ready). On success the batch moves to
    ``created`` via the repository; confirming one that is not ``creating`` (e.g.
    already confirmed) is a ``409``.
    """
    batch = repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)

    # Check status before listing files: a batch that is not `creating` (e.g.
    # already completed) can't be confirmed whatever its files, so report that
    # directly — otherwise one that is also missing a file would get a misleading
    # "uploads incomplete". confirm_upload re-checks this atomically below; raising
    # the same domain error here just gives a correctly-attributed message first.
    if batch.status is not BatchStatus.CREATING:
        raise BatchNotConfirmableError(batch_id)

    stored = {f.filename for f in storage.list_files(batch_id)}
    missing = [name for name in REQUIRED_BATCH_FILES if name not in stored]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Batch uploads incomplete; missing: {', '.join(missing)}.",
        )

    # The checks above give a clean 404/409 on the common path but are not the
    # authority: a concurrent delete or second /complete can land before the flip.
    # confirm_upload re-checks existence, ownership, and the `creating` status
    # inside its own atomic step, so such a race still resolves to a 404/409 rather
    # than a corrupt write or double-confirm.
    return BatchResponse.from_domain(repo.confirm_upload(user_id, batch_id))


@router.get(
    "",
    response_model=list[BatchResponse],
    summary="List the caller's batches",
)
def list_batches(
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=_MAX_LIST_LIMIT,
            description="Maximum batches to return (newest first).",
        ),
    ] = DEFAULT_LIST_LIMIT,
    offset: Annotated[
        int,
        Query(ge=0, description="Number of newest batches to skip (for paging)."),
    ] = 0,
) -> list[BatchResponse]:
    """Return a page of the calling user's batches, newest first.

    Paginated: ``limit`` (default :data:`DEFAULT_LIST_LIMIT`) caps the page and
    ``offset`` skips that many of the newest, so a client pages with ``offset``
    ``0``, ``limit``, ``2*limit``, …
    """
    return [
        BatchResponse.from_domain(b)
        for b in repo.list_for_user(user_id, limit=limit, offset=offset)
    ]


@router.get(
    "/{batch_id}",
    response_model=BatchResponse,
    summary="Get a batch",
    responses={status.HTTP_404_NOT_FOUND: {"description": "No such batch"}},
)
def get_batch(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
) -> BatchResponse:
    """Return one of the caller's batches by id (``404`` if it does not exist)."""
    batch = repo.get(user_id, batch_id)
    return BatchResponse.from_domain(batch)


@router.get(
    "/{batch_id}/files",
    response_model=list[BatchFileResponse],
    summary="List a batch's files",
    responses={status.HTTP_404_NOT_FOUND: {"description": "No such batch"}},
)
def list_batch_files(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> list[BatchFileResponse]:
    """List the files stored for one of the caller's batches.

    Lists the objects under ``<batch_id>/`` (see the module docstring for the
    ownership check). A batch whose upload has not finished, or failed, may list
    fewer than the full set.
    """
    repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)
    return [
        BatchFileResponse.from_stored(f) for f in storage.list_files(batch_id)
    ]


# Declared before ``/files/{filename}`` so the literal ``/files/archive`` path
# wins over the catch-all filename parameter (routes match in declaration order).
# Consequence: a stored object named exactly ``archive`` (no extension) can never
# be fetched via the single-file route — this path always resolves to the zip. No
# current file hits it (every REQUIRED_BATCH_FILES name and the ``massflowai.xlsx``
# output has an extension); revisit if a future output could be named ``archive``.
@router.get(
    "/{batch_id}/files/archive",
    response_class=Response,
    summary="Download all of a batch's files as a zip",
    responses={
        status.HTTP_200_OK: {
            "content": {"application/zip": {}},
            "description": "A zip archive of the batch's stored files.",
        },
        status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
    },
)
def download_batch_archive(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> Response:
    """Download all of one of the caller's batch files as a single zip.

    Zips whatever is stored under ``<batch_id>/`` (each entry named by its bare
    filename; see the module docstring for the ownership check). The download is
    named after the batch (``<name>.zip``). A batch whose upload has not
    finished, or failed, yields fewer entries — an empty batch yields a valid
    empty zip. A file deleted between the listing and being read is skipped, so a
    concurrent delete can't fail the whole archive.

    The archive is built in memory, so the whole set of files is held at once;
    fine at the current handful of files, but the spot to revisit (streamed zip,
    or signed URLs) if the set grows large.
    """
    # Also the ownership/existence check (raises -> 404); the batch's name is
    # used for the download filename below.
    batch = repo.get(user_id, batch_id)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for stored in storage.list_files(batch_id):
            try:
                data = storage.download(batch_id, stored.filename)
            except ObjectNotFoundError:
                # Raced with a delete between the listing and this read. The
                # archive is "whatever is present", so skip the vanished entry
                # rather than failing the whole download with a misleading 404.
                continue
            archive.writestr(stored.filename, data)
    return Response(
        content=buffer.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": _content_disposition(f"{batch.name}.zip")
        },
    )


@router.get(
    "/{batch_id}/files/{filename}",
    response_class=Response,
    summary="Download one of a batch's files",
    responses={
        status.HTTP_200_OK: {
            "content": {"application/octet-stream": {}},
            "description": "The file's bytes.",
        },
        status.HTTP_404_NOT_FOUND: {"description": "No such batch or file"},
    },
)
def download_batch_file(
    batch_id: str,
    filename: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> Response:
    """Download one file from one of the caller's batches.

    Returns the object at ``<batch_id>/<filename>`` (see the module docstring for
    the ownership check); a missing file is also a ``404``. ``filename`` is a
    single path segment (it cannot contain ``/``), so it cannot escape the
    batch's folder.
    """
    repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)
    data = storage.download(batch_id, filename)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@router.patch(
    "/{batch_id}",
    response_model=BatchResponse,
    summary="Rename a batch",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
        status.HTTP_409_CONFLICT: {"description": "Name already in use"},
    },
)
def update_batch(
    batch_id: str,
    body: BatchUpdateRequest,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
) -> BatchResponse:
    """Rename a batch.

    Only the name is mutable; all other fields are server-managed. Fails with
    ``404`` if it does not exist or ``409`` if the new name is already taken by
    another of the user's batches.
    """
    batch = repo.rename(user_id, batch_id, body.name)
    return BatchResponse.from_domain(batch)


@router.delete(
    "/{batch_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a batch",
    responses={status.HTTP_404_NOT_FOUND: {"description": "No such batch"}},
)
def delete_batch(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> None:
    """Delete one of the caller's batches and its stored files.

    Deletes the batch record (``404`` if it does not exist or is another user's),
    then removes the batch's whole storage folder (``<bucket>/<batch id>/``). The
    record is deleted first, so a 404 never touches storage; the folder delete is
    a no-op when the batch had no uploaded files.
    """
    repo.delete(user_id, batch_id)
    storage.delete_batch(batch_id)


# Error-to-HTTP mapping, registered by the app factory so the routes can raise
# the repository's domain errors and get consistent responses in one place.


def _error_handler(
    status_code: int, detail_prefix: str
) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    """Build a handler whose body is ``{"detail": "<prefix>: <exc>"}``."""

    async def _handler(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={"detail": f"{detail_prefix}: {exc}"},
        )

    return _handler


batch_not_found_handler = _error_handler(
    status.HTTP_404_NOT_FOUND, "Batch not found"
)
duplicate_name_handler = _error_handler(
    status.HTTP_409_CONFLICT, "Batch name already in use"
)
object_not_found_handler = _error_handler(
    status.HTTP_404_NOT_FOUND, "File not found"
)
batch_not_processable_handler = _error_handler(
    status.HTTP_409_CONFLICT, "Batch is not processable"
)
batch_not_confirmable_handler = _error_handler(
    status.HTTP_409_CONFLICT, "Batch upload is not confirmable"
)
