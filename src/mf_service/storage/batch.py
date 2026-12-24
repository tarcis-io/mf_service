"""The :class:`BatchStorage` contract and an in-memory implementation.

Batch files live under one folder per batch (``<batch id>/<filename>``) in an
object store. The contract/backend split is described in the package docstring
(:mod:`mf_service.storage`); the in-memory impl here backs the tests without any
cloud access.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable


class ObjectNotFoundError(Exception):
    """Raised when a batch file does not exist in storage."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    """Metadata for one stored batch file (storage-agnostic).

    ``filename`` is the bare name within the batch (not the full
    ``<batch id>/<filename>`` key). A frozen value object: it is built from a
    backend listing and only ever read, never mutated.
    """

    filename: str
    size: int
    content_type: str
    updated: datetime | None


@runtime_checkable
class BatchStorage(Protocol):
    """Object-store contract for a batch's uploaded files.

    Objects are addressed by ``(batch_id, filename)`` and stored under the
    batch's folder. :meth:`delete_batch` removes the whole folder.
    """

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        """Return a short-lived URL the caller ``PUT``s the file's bytes to.

        The create endpoint hands these back so the client uploads each input
        directly to the object store, rather than streaming bytes through the
        service. The URL authorises writing exactly ``<batch_id>/<filename>`` and
        expires after a short, fixed window; a client that wants the stored
        object to carry a content type sets the ``Content-Type`` header on the
        ``PUT``. The service never sees the bytes — it confirms the upload later
        via :meth:`list_files` (see the ``/batches/{id}/complete`` route).
        """

    def signed_upload_urls(
        self, batch_id: str, filenames: Iterable[str]
    ) -> dict[str, str]:
        """Return ``{filename: signed PUT URL}`` for several files at once.

        The create endpoint mints one URL per required file; this signs the whole
        set in one call so any signing credentials are resolved **once** rather
        than per file (see :class:`GCSBatchStorage`, where that resolution is a
        live round-trip). Each URL carries the same guarantees as
        :meth:`signed_upload_url`.
        """

    def upload(
        self,
        batch_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        """Store ``data`` as ``<batch_id>/<filename>`` (overwriting).

        Server-side writes only — today the processing pipeline's
        ``massflowai.xlsx``. Client uploads go straight to the object store
        through a :meth:`signed_upload_url`, not through here.
        """

    def list_files(self, batch_id: str) -> list[StoredFile]:
        """Return metadata for every file stored under ``<batch_id>/``.

        Each :class:`StoredFile` carries the bare filename. An empty list if the
        batch has no stored files (e.g. its upload has not finished or failed).

        Ordered lexicographically by ``filename`` — a stable, backend-independent
        order clients can rely on. The folder is just an object-store prefix, so
        it may hold more than this batch's required files (another service can
        write there too); a filename sort is deterministic however many files are
        present and whoever wrote them, where arrival/insertion order is not.
        """

    def download(self, batch_id: str, filename: str) -> bytes:
        """Return the bytes of ``<batch_id>/<filename>``.

        Raises :class:`ObjectNotFoundError` if no such file exists.
        """

    def delete_batch(self, batch_id: str) -> None:
        """Delete every object under ``<batch_id>/``.

        A no-op if the batch has no stored files, so it is safe to call for a
        batch whose upload never ran or already errored.
        """


@dataclass(frozen=True, slots=True)
class _StoredObject:
    """One object held by :class:`InMemoryBatchStorage` — bytes plus metadata.

    Bundles an object's bytes, content type, and write time in a single record,
    so the in-memory store is one dict keyed by ``(batch_id, filename)`` rather
    than three parallel dicts that each mutator would have to keep in step.
    """

    data: bytes
    content_type: str
    updated: datetime


class InMemoryBatchStorage:
    """A dict-backed :class:`BatchStorage` for tests and local runs.

    One :class:`_StoredObject` per file, keyed by ``(batch_id, filename)``,
    holding its bytes, content type, and write time. A lock guards the store so a
    server-side write and a delete don't race.
    """

    #: Prefix of the fake upload URLs. Not a real endpoint — the in-memory store
    #: has nowhere to PUT — but a stable, assertable shape for tests and local
    #: runs, and visibly distinct from a real GCS signed URL.
    _UPLOAD_URL_PREFIX = "memory://upload/"

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], _StoredObject] = {}
        self._lock = threading.Lock()

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        return f"{self._UPLOAD_URL_PREFIX}{batch_id}/{filename}"

    def signed_upload_urls(
        self, batch_id: str, filenames: Iterable[str]
    ) -> dict[str, str]:
        return {
            filename: self.signed_upload_url(batch_id, filename)
            for filename in filenames
        }

    def upload(
        self,
        batch_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        with self._lock:
            self._objects[(batch_id, filename)] = _StoredObject(
                data=data,
                content_type=content_type or "application/octet-stream",
                updated=datetime.now(UTC),
            )

    def list_files(self, batch_id: str) -> list[StoredFile]:
        with self._lock:
            files = [
                StoredFile(
                    filename=filename,
                    size=len(obj.data),
                    content_type=obj.content_type,
                    updated=obj.updated,
                )
                for (bid, filename), obj in self._objects.items()
                if bid == batch_id
            ]
        # Sort by filename so both backends share one stable order (GCS lists
        # lexicographically); see the BatchStorage.list_files contract.
        return sorted(files, key=lambda f: f.filename)

    def download(self, batch_id: str, filename: str) -> bytes:
        with self._lock:
            try:
                return self._objects[(batch_id, filename)].data
            except KeyError as exc:
                raise ObjectNotFoundError(f"{batch_id}/{filename}") from exc

    def delete_batch(self, batch_id: str) -> None:
        with self._lock:
            for key in [k for k in self._objects if k[0] == batch_id]:
                del self._objects[key]

    # --- test helpers (not part of the Protocol) ----------------------------

    def files_for(self, batch_id: str) -> dict[str, bytes]:
        """Return ``{filename: data}`` currently stored for ``batch_id``."""
        with self._lock:
            return {
                filename: obj.data
                for (bid, filename), obj in self._objects.items()
                if bid == batch_id
            }


__all__ = [
    "BatchStorage",
    "InMemoryBatchStorage",
    "StoredFile",
    "ObjectNotFoundError",
]
