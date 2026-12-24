"""Firestore-backed :class:`~mf_service.repository.BatchRepository`.

One document per batch, keyed by the batch UUID, in a single collection. The
README's "Persistence" section covers the design (the uniqueness-race trade-off,
and the three composite indexes the queries here depend on);
``google-cloud-firestore`` is imported lazily so importing this module never
requires the library.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from mf_service.domain import (
    DEFAULT_MEASURE,
    DEFAULT_STATISTIC,
    Batch,
    BatchStatus,
)
from mf_service.repository.batch import (
    DEFAULT_LIST_LIMIT,
    IN_PROGRESS_STATUSES,
    BatchNotConfirmableError,
    BatchNotFoundError,
    BatchNotProcessableError,
    DuplicateBatchNameError,
)

if TYPE_CHECKING:  # type-checker only; no runtime Firestore import
    from google.cloud.firestore import (
        Client,
        CollectionReference,
        DocumentSnapshot,
        Transaction,
    )


def _to_document(batch: Batch) -> dict[str, Any]:
    """Serialise a :class:`Batch` to a Firestore document dict."""
    return {
        "id": batch.id,
        "user_id": batch.user_id,
        "name": batch.name,
        "statistic": batch.statistic,
        "measure": batch.measure,
        # Stored as a list (Firestore has no tuple); None stays None ("engine
        # chooses"). Read back as a tuple to keep the entity immutable.
        "fields": list(batch.fields) if batch.fields is not None else None,
        "created": batch.created,
        "updated": batch.updated,
        "status": batch.status.value,
        "error_message": batch.error_message,
    }


def _as_utc(value: datetime) -> datetime:
    """Normalise a Firestore timestamp to timezone-aware UTC."""
    if value.tzinfo is None:  # defensive: treat a naive value as UTC
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _from_document(data: dict[str, Any] | None) -> Batch:
    """Rebuild a :class:`Batch` from a Firestore document dict.

    ``data`` is optional because ``snapshot.to_dict()`` is, but every call site
    confirms the document exists first; ``None`` means it vanished mid-operation,
    so we fail loudly. :meth:`~mf_service.domain.Batch.reconstitute` restores the
    stored ``updated`` (an ``init=False`` field) in one place.
    """
    if data is None:
        raise ValueError("document has no data")
    # `.get` with a default for the abundance-config keys: a document written
    # before they existed has none of them, and must still read back (on the
    # documented defaults) rather than raising a KeyError. `fields` is stored as a
    # list (or None) and restored to a tuple to keep the entity immutable.
    stored_fields = data.get("fields")
    return Batch.reconstitute(
        id=data["id"],
        user_id=data["user_id"],
        name=data["name"],
        statistic=data.get("statistic", DEFAULT_STATISTIC),
        measure=data.get("measure", DEFAULT_MEASURE),
        fields=tuple(stored_fields) if stored_fields is not None else None,
        created=_as_utc(data["created"]),
        updated=_as_utc(data["updated"]),
        status=BatchStatus(data["status"]),
        error_message=data.get("error_message"),
    )


def _status_fields(batch: Batch) -> dict[str, Any]:
    """The document fields a status change writes (status, message, updated)."""
    return {
        "status": batch.status.value,
        "error_message": batch.error_message,
        "updated": batch.updated,
    }


def _batch_from_snapshot(
    snapshot: DocumentSnapshot, batch_id: str, *, user_id: str | None = None
) -> Batch:
    """Rebuild a batch from a document snapshot, or raise ``BatchNotFoundError``.

    The single load-and-authorize step shared by the point read (:meth:`get`) and
    every read-then-write mutator: a snapshot that does not exist is a missing
    batch, and — when ``user_id`` is given — a batch owned by another user reads
    as *not found* too (never *forbidden*), so one user's ids stay invisible to
    another. The user-scoped operations pass ``user_id``; the server-side ones
    (``update_status``, ``claim_for_processing``) omit it, as they look a batch up
    globally by id.
    """
    if not snapshot.exists:
        raise BatchNotFoundError(batch_id)
    batch = _from_document(snapshot.to_dict())
    if user_id is not None and batch.user_id != user_id:
        raise BatchNotFoundError(batch_id)
    return batch


class FirestoreBatchRepository:
    """A :class:`~mf_service.repository.BatchRepository` stored in Firestore."""

    def __init__(self, client: Client, *, collection: str) -> None:
        self._client = client
        self._collection_name = collection
        # The module-level ``firestore.transactional`` decorator, resolved and
        # cached on first use so building a repository never imports Firestore.
        self._transactional_fn: Callable[..., Any] | None = None

    @property
    def _batches(self) -> CollectionReference:
        return self._client.collection(self._collection_name)

    def _transactional[T](
        self, fn: Callable[[Transaction], T]
    ) -> Callable[[Transaction], T]:
        """Wrap ``fn`` with Firestore's module-level transactional decorator."""
        if self._transactional_fn is None:
            from google.cloud import firestore

            self._transactional_fn = firestore.transactional
        return cast("Callable[[Transaction], T]", self._transactional_fn(fn))

    def _name_is_taken(
        self,
        txn: Transaction,
        user_id: str,
        name: str,
        *,
        exclude_id: str | None = None,
    ) -> bool:
        """Whether ``user_id`` already has a batch named ``name``.

        Runs inside the transaction (reads before writes) so the check and the
        subsequent write are part of one commit.
        """
        from google.cloud.firestore import FieldFilter

        query = self._batches.where(
            filter=FieldFilter("user_id", "==", user_id)
        ).where(filter=FieldFilter("name", "==", name))
        return any(
            doc.id != exclude_id for doc in query.stream(transaction=txn)
        )

    def create(self, batch: Batch) -> Batch:
        batch_ref = self._batches.document(batch.id)

        @self._transactional
        def _create(txn: Transaction) -> Batch:
            # No exclude_id: this batch's id is not persisted yet, so the name
            # check can't match the row we're about to write (unlike rename).
            if self._name_is_taken(txn, batch.user_id, batch.name):
                raise DuplicateBatchNameError(batch.name)
            txn.set(batch_ref, _to_document(batch))
            return batch

        return _create(self._client.transaction())

    def get(self, user_id: str, batch_id: str) -> Batch:
        # A single point-read needs no transaction (unlike the read-then-write
        # mutators below), so this reads the document directly.
        snapshot = self._batches.document(batch_id).get()
        return _batch_from_snapshot(snapshot, batch_id, user_id=user_id)

    def list_for_user(
        self, user_id: str, *, limit: int = DEFAULT_LIST_LIMIT, offset: int = 0
    ) -> list[Batch]:
        # Filter by owner and sort newest-first in Firestore, paged with
        # offset/limit. Needs a composite index on (user_id, created) — see the
        # README's Persistence section. offset bills skipped reads, so deep
        # paging costs more; acceptable for the batch volumes here.
        from google.cloud.firestore import FieldFilter, Query

        query = (
            self._batches.where(filter=FieldFilter("user_id", "==", user_id))
            .order_by("created", direction=Query.DESCENDING)
            .offset(offset)
            .limit(limit)
        )
        return [_from_document(doc.to_dict()) for doc in query.stream()]

    def rename(self, user_id: str, batch_id: str, name: str) -> Batch:
        batch_ref = self._batches.document(batch_id)

        @self._transactional
        def _rename(txn: Transaction) -> Batch:
            current = _batch_from_snapshot(
                batch_ref.get(transaction=txn), batch_id, user_id=user_id
            )
            if name == current.name:  # no-op rename
                return current
            if self._name_is_taken(txn, user_id, name, exclude_id=batch_id):
                raise DuplicateBatchNameError(name)
            txn.update(batch_ref, {"name": name})
            # Batch is immutable: rename() returns the renamed copy (updated is
            # preserved — a rename is not a status change).
            return current.rename(name)

        return _rename(self._client.transaction())

    def confirm_upload(self, user_id: str, batch_id: str) -> Batch:
        batch_ref = self._batches.document(batch_id)

        @self._transactional
        def _confirm(txn: Transaction) -> Batch:
            current = _batch_from_snapshot(
                batch_ref.get(transaction=txn), batch_id, user_id=user_id
            )
            if current.status is not BatchStatus.CREATING:
                raise BatchNotConfirmableError(batch_id)
            current = current.with_status(BatchStatus.CREATED)
            txn.update(batch_ref, _status_fields(current))
            return current

        return _confirm(self._client.transaction())

    def update_status(
        self,
        batch_id: str,
        status: BatchStatus,
        *,
        error_message: str | None = None,
    ) -> Batch:
        batch_ref = self._batches.document(batch_id)

        @self._transactional
        def _update(txn: Transaction) -> Batch:
            # No user_id: server-side.
            current = _batch_from_snapshot(
                batch_ref.get(transaction=txn), batch_id
            )
            # with_status owns the updated-stamp + error_message coupling, and
            # (batch being immutable) returns the moved copy.
            current = current.with_status(status, error_message=error_message)
            txn.update(batch_ref, _status_fields(current))
            return current

        return _update(self._client.transaction())

    def claim_for_processing(self, batch_id: str) -> Batch:
        batch_ref = self._batches.document(batch_id)

        @self._transactional
        def _claim(txn: Transaction) -> Batch:
            # No user_id: /process is global.
            current = _batch_from_snapshot(
                batch_ref.get(transaction=txn), batch_id
            )
            if current.status is not BatchStatus.CREATED:
                raise BatchNotProcessableError(batch_id)
            current = current.with_status(BatchStatus.PROCESSING)
            txn.update(batch_ref, _status_fields(current))
            return current

        return _claim(self._client.transaction())

    def claim_oldest_created(self) -> Batch | None:
        # Oldest batch in `created`, filtered + ordered in Firestore. Needs a
        # composite index on (status, created) — see the README's Persistence
        # section.
        from google.cloud.firestore import FieldFilter, Query

        query = (
            self._batches.where(
                filter=FieldFilter("status", "==", BatchStatus.CREATED.value)
            )
            .order_by("created", direction=Query.ASCENDING)
            .limit(1)
        )

        @self._transactional
        def _claim(txn: Transaction) -> Batch | None:
            # Read the oldest created batch inside the transaction (reads before
            # writes), so the flip commits atomically with the selection.
            docs = list(query.stream(transaction=txn))
            if not docs:
                return None
            current = _from_document(docs[0].to_dict()).with_status(
                BatchStatus.PROCESSING
            )
            txn.update(
                self._batches.document(current.id), _status_fields(current)
            )
            return current

        return _claim(self._client.transaction())

    def fail_timed_out(
        self, older_than: datetime, *, error_message: str
    ) -> list[Batch]:
        # Two phases, because a Firestore transaction caps the writes it may
        # commit (~500) and a post-outage backlog can exceed that: phase 1 reads
        # candidates with a plain query per in-progress status, phase 2 flips each
        # in its own small transaction (`_fail_one`). Only each flip needs to be
        # atomic, not the sweep as a whole. Each query (status == s AND
        # updated < cutoff) needs a composite index on (status, updated) — see the
        # README's Persistence section.
        from google.cloud.firestore import FieldFilter

        candidate_ids = [
            doc.id
            for status in IN_PROGRESS_STATUSES
            for doc in self._batches.where(
                filter=FieldFilter("status", "==", status.value)
            )
            .where(filter=FieldFilter("updated", "<", older_than))
            .stream()
        ]

        timed_out: list[Batch] = []
        for batch_id in candidate_ids:
            flipped = self._fail_one(batch_id, error_message=error_message)
            if flipped is not None:
                timed_out.append(flipped)
        return timed_out

    def _fail_one(self, batch_id: str, *, error_message: str) -> Batch | None:
        """Transactionally move one still-stuck batch to ``error``.

        Re-reads the batch inside the transaction and only flips it if it is
        still in an in-progress status, returning the updated batch. Returns
        ``None`` if the batch vanished, or already left the in-progress state,
        between the sweep's candidate query and this flip — so a job that
        finished in that window is never clobbered, and two overlapping sweeps
        never double-report the same batch.
        """
        batch_ref = self._batches.document(batch_id)

        @self._transactional
        def _fail(txn: Transaction) -> Batch | None:
            snapshot = batch_ref.get(transaction=txn)
            if not snapshot.exists:
                return None  # deleted since the candidate query
            current = _from_document(snapshot.to_dict())
            if current.status not in IN_PROGRESS_STATUSES:
                return None  # no longer stuck (finished, or already timed out)
            current = current.with_status(
                BatchStatus.ERROR, error_message=error_message
            )
            txn.update(batch_ref, _status_fields(current))
            return current

        return _fail(self._client.transaction())

    def delete(self, user_id: str, batch_id: str) -> None:
        batch_ref = self._batches.document(batch_id)

        @self._transactional
        def _delete(txn: Transaction) -> None:
            _batch_from_snapshot(
                batch_ref.get(transaction=txn), batch_id, user_id=user_id
            )
            txn.delete(batch_ref)

        _delete(self._client.transaction())


__all__ = ["FirestoreBatchRepository"]
