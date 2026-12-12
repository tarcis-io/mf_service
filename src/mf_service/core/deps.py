"""Shared FastAPI dependencies — the seam between routes and their backends.

Routes obtain the calling user's id and the batch repository through providers
declared here (via ``Depends``) rather than constructing them inline. This keeps
construction in one place and gives a single spot to decide a dependency's
lifetime. The ``*Dep`` ``Annotated`` aliases let routes write ``user_id:
UserIdDep`` instead of repeating the ``Depends`` wiring.

Because every backend is reached through one of these providers, tests swap in
the in-memory implementations (and fake clients) via
``app.dependency_overrides[provider]`` — so the whole route surface is exercised
with no live Firestore, bucket, or engine. That override seam is why the
providers and client builders below are each their own function.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Header, HTTPException, status

from mf_service.core.config import Settings, get_settings
from mf_service.core.engine import (
    get_abundance_processor,
    get_annotation_processor,
)
from mf_service.repository import BatchRepository, FirestoreBatchRepository
from mf_service.storage import BatchStorage, GCSBatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime GCP / engine imports
    from google.cloud.firestore import Client as FirestoreClient
    from google.cloud.storage import Client as StorageClient
    from mf_engine.processors.abundance import AbundanceProcessor
    from mf_engine.processors.annotation import AnnotationProcessor


# Settings are a process singleton (see core.config). This alias lets routes
# write ``settings: SettingsDep`` and keeps the dependency wiring here in deps,
# rather than each route repeating ``Annotated[Settings, Depends(get_settings)]``.
SettingsDep = Annotated[Settings, Depends(get_settings)]


def get_user_id(x_user_id: Annotated[str, Header()]) -> str:
    """Return the calling user's id (trimmed) from the ``X-User-Id`` header.

    The service is called by another service that identifies the end user via
    this header, and every batch operation is scoped by this value — so one
    user's batches stay invisible to another. A blank or whitespace-only value
    is rejected with 422 (a missing header is FastAPI's own 422), so a blank id
    can never become a shared namespace that owns batches.
    """
    user_id = x_user_id.strip()
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="X-User-Id header must not be blank.",
        )
    return user_id


UserIdDep = Annotated[str, Depends(get_user_id)]


@lru_cache
def _build_firestore_client(
    project: str | None, database: str
) -> FirestoreClient:  # pragma: no cover - constructs a live client (needs GCP)
    """Build (once per project+database) the Firestore client.

    Its own function so it is both lazily imported (importing this module never
    pulls in the Firestore library) and the patch point tests swap (see the
    module docstring). ``project`` left ``None`` auto-detects from Application
    Default Credentials.
    """
    from google.cloud import firestore

    if project:
        return firestore.Client(project=project, database=database)
    return firestore.Client(database=database)


def get_batch_repository(
    settings: Annotated[Settings, Depends(get_settings)],
) -> BatchRepository:
    """Return the :class:`~mf_service.repository.BatchRepository`.

    Builds the Firestore-backed repository from settings (database and
    collection name, project auto-detected unless configured).
    """
    client = _build_firestore_client(
        settings.firestore_project, settings.firestore_database
    )
    return FirestoreBatchRepository(
        client, collection=settings.batches_collection
    )


BatchRepositoryDep = Annotated[BatchRepository, Depends(get_batch_repository)]


@lru_cache
def _build_storage_client(
    project: str | None,
) -> StorageClient:  # pragma: no cover - constructs a live client (needs GCP)
    """Build (once per project) the Cloud Storage client.

    As with :func:`_build_firestore_client`: its own function to stay lazily
    imported and patchable. ``project`` left ``None`` auto-detects from
    Application Default Credentials (the same GCP project as Firestore).
    """
    from google.cloud import storage

    if project:
        return storage.Client(project=project)
    return storage.Client()


def get_batch_storage(
    settings: Annotated[Settings, Depends(get_settings)],
) -> BatchStorage:
    """Return the :class:`~mf_service.storage.BatchStorage`.

    Builds the GCS-backed storage from settings (bucket name, project
    auto-detected unless configured).
    """
    client = _build_storage_client(settings.firestore_project)
    return GCSBatchStorage(client, bucket=settings.storage_bucket)


BatchStorageDep = Annotated[BatchStorage, Depends(get_batch_storage)]


# The engine processors are built by the engine seam (core.engine); the aliases
# let the /process route write `annotation_processor: AnnotationProcessorDep` and
# `abundance_processor: AbundanceProcessorDep`.
AnnotationProcessorDep = Annotated[
    "AnnotationProcessor", Depends(get_annotation_processor)
]
AbundanceProcessorDep = Annotated[
    "AbundanceProcessor", Depends(get_abundance_processor)
]


__all__ = [
    "SettingsDep",
    "get_user_id",
    "UserIdDep",
    "get_batch_repository",
    "BatchRepositoryDep",
    "get_batch_storage",
    "BatchStorageDep",
    "AnnotationProcessorDep",
    "AbundanceProcessorDep",
]
