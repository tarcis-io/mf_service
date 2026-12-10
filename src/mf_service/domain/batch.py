"""The storage-agnostic ``Batch`` entity and its lifecycle status.

:class:`Batch` is the service's own vocabulary for a unit of processing work; it
does not depend on FastAPI, pydantic, or any storage backend, so it has a single
definition the transport and persistence layers both map to.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

#: The exact set of files a batch upload must contain, in a stable order. The
#: create endpoint requires one upload part per name; the engine consumes them
#: downstream. Kept here so the route and its tests share one definition.
REQUIRED_BATCH_FILES: tuple[str, ...] = (
    "mzmine_annotations.csv",
    "mzmine_full_feature_table.csv",
    "mzmine_metadata.csv",
    "gnps_feature_table_reformated.csv",
    "gnps_merged_results.tsv",
)


class BatchStatus(StrEnum):
    """Lifecycle state of a batch.

    A :class:`~enum.StrEnum` so values serialise as plain strings ("creating",
    ...) over HTTP and into storage, while staying type-safe in Python.

    The intended flow is ``creating -> created`` then
    ``created -> processing -> processed``, with ``error`` as the shared failure
    state carrying ``error_message``. :attr:`CREATING` is the initial state a
    freshly created batch is born in.
    """

    CREATING = "creating"
    CREATED = "created"
    PROCESSING = "processing"
    PROCESSED = "processed"
    ERROR = "error"


def _new_id() -> str:
    """Return a fresh batch id (a UUID4 string)."""
    return str(uuid.uuid4())


def _now() -> datetime:
    """Return the current time as a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


@dataclass
class Batch:
    """A processing batch owned by a user.

    ``id``, ``created``, and ``updated`` are assigned at construction so a
    freshly built ``Batch`` is already complete; ``id`` is a generated UUID4 and
    ``created``/``updated`` are equal at birth. ``status`` starts at
    :attr:`BatchStatus.CREATING` and advances through the lifecycle (see
    :class:`BatchStatus`). ``error_message`` is populated only when ``status`` is
    :attr:`BatchStatus.ERROR`.

    ``updated`` tracks the time of the last **status change**: call
    :meth:`set_status` to move the batch, so the timestamp and the status can
    never diverge. To rebuild a persisted batch (preserving its stored
    ``updated``) use :meth:`reconstitute`, and :meth:`copy` for an independent
    snapshot — both keep the ``updated`` handling in one place.
    """

    user_id: str
    name: str
    id: str = field(default_factory=_new_id)
    created: datetime = field(default_factory=_now)
    status: BatchStatus = BatchStatus.CREATING
    error_message: str | None = None
    # Not a constructor argument: a fresh batch is born with updated == created
    # (set in __post_init__); thereafter it moves only via set_status. The one
    # exception — restoring a stored value when rebuilding a persisted batch —
    # goes through reconstitute(), so no caller touches `updated` by hand.
    updated: datetime = field(init=False)

    def __post_init__(self) -> None:
        self.updated = self.created

    @classmethod
    def reconstitute(
        cls,
        *,
        user_id: str,
        name: str,
        id: str,
        created: datetime,
        updated: datetime,
        status: BatchStatus,
        error_message: str | None = None,
    ) -> Batch:
        """Rebuild a batch from stored fields, preserving ``updated``.

        The single blessed way to reconstruct a persisted batch (from storage,
        or as a copy). Because ``updated`` is ``init=False`` — the constructor
        can't set it and ``__post_init__`` would reset it to ``created`` — it is
        restored here, in one place, instead of by every caller that reads a
        batch back.
        """
        batch = cls(
            user_id=user_id,
            name=name,
            id=id,
            created=created,
            status=status,
            error_message=error_message,
        )
        batch.updated = updated
        return batch

    def copy(self) -> Batch:
        """Return an independent copy, ``updated`` included.

        Callers that hand out a batch from a store return a copy, so a caller
        mutating it never leaks back into the store (matching how a real backend
        deserialises a fresh object each read).
        """
        return Batch.reconstitute(
            user_id=self.user_id,
            name=self.name,
            id=self.id,
            created=self.created,
            updated=self.updated,
            status=self.status,
            error_message=self.error_message,
        )

    def set_status(
        self, status: BatchStatus, *, error_message: str | None = None
    ) -> None:
        """Move the batch to ``status`` and stamp :attr:`updated` with now.

        ``error_message`` stays coupled to the error state: it is stored only
        when moving to :attr:`BatchStatus.ERROR` and cleared on any other
        status, so a stale failure message can never linger on a healthy batch.
        Any transition is permitted — the lifecycle order is a convention, not
        an enforced constraint.
        """
        self.status = status
        self.error_message = (
            error_message if status is BatchStatus.ERROR else None
        )
        self.updated = _now()


__all__ = ["Batch", "BatchStatus", "REQUIRED_BATCH_FILES"]
