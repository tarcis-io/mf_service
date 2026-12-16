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
#:
#: Named by origin: a file exported by an upstream tool carries that tool's
#: prefix — ``mzmine_`` (the feature table) and ``gnps_`` (the reformatted
#: feature table and the merged library results) — while a file the user supplies
#: themselves has a plain name: ``metadata.csv`` (the sample metadata) and
#: ``annotations.csv``.
REQUIRED_BATCH_FILES: tuple[str, ...] = (
    "mzmine_full_feature_table.csv",
    "gnps_feature_table_reformated.csv",
    "gnps_merged_results.tsv",
    "metadata.csv",
    "annotations.csv",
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


@dataclass(frozen=True)
class Batch:
    """A processing batch owned by a user.

    ``id``, ``created``, and ``updated`` are assigned at construction so a
    freshly built ``Batch`` is already complete; ``id`` is a generated UUID4 and
    ``created``/``updated`` are equal at birth. ``status`` starts at
    :attr:`BatchStatus.CREATING` and advances through the lifecycle (see
    :class:`BatchStatus`). ``error_message`` is populated only when ``status`` is
    :attr:`BatchStatus.ERROR`.

    The entity is **immutable** (a frozen dataclass): every field is read-only,
    so a batch handed out from a store can never be mutated back into it. A state
    change returns a *new* ``Batch`` rather than editing one in place — move the
    status with :meth:`with_status` and change the name with :meth:`rename`. Both
    keep the ``updated`` handling in one place: :meth:`with_status` stamps it (a
    status change is what ``updated`` tracks), while :meth:`rename` preserves it
    (a rename is not a status change). To rebuild a persisted batch (preserving
    its stored ``updated``) use :meth:`reconstitute`.
    """

    user_id: str
    name: str
    id: str = field(default_factory=_new_id)
    created: datetime = field(default_factory=_now)
    status: BatchStatus = BatchStatus.CREATING
    error_message: str | None = None
    # Not a constructor argument: a fresh batch is born with updated == created
    # (set in __post_init__), and every later value is set by reconstitute() when
    # rebuilding a persisted batch — so no caller sets it by hand. Both use
    # object.__setattr__ because the class is frozen (plain assignment would raise
    # FrozenInstanceError).
    updated: datetime = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "updated", self.created)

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
        or as the basis for :meth:`with_status` / :meth:`rename`). Because
        ``updated`` is ``init=False`` — the constructor can't set it and
        ``__post_init__`` would reset it to ``created`` — it is restored here, in
        one place (via ``object.__setattr__``, as the class is frozen), instead
        of by every caller that reads a batch back.
        """
        batch = cls(
            user_id=user_id,
            name=name,
            id=id,
            created=created,
            status=status,
            error_message=error_message,
        )
        object.__setattr__(batch, "updated", updated)
        return batch

    def with_status(
        self, status: BatchStatus, *, error_message: str | None = None
    ) -> Batch:
        """Return a copy moved to ``status``, with :attr:`updated` stamped now.

        ``error_message`` stays coupled to the error state: it is kept only when
        moving to :attr:`BatchStatus.ERROR` and cleared on any other status, so a
        stale failure message can never linger on a healthy batch. Any transition
        is permitted — the lifecycle order is a convention, not an enforced
        constraint.
        """
        return Batch.reconstitute(
            user_id=self.user_id,
            name=self.name,
            id=self.id,
            created=self.created,
            updated=_now(),
            status=status,
            error_message=(
                error_message if status is BatchStatus.ERROR else None
            ),
        )

    def rename(self, name: str) -> Batch:
        """Return a copy with ``name`` changed, leaving :attr:`updated` untouched.

        A rename is not a status change, so ``updated`` is preserved (unlike
        :meth:`with_status`); every other field carries over.
        """
        return Batch.reconstitute(
            user_id=self.user_id,
            name=name,
            id=self.id,
            created=self.created,
            updated=self.updated,
            status=self.status,
            error_message=self.error_message,
        )


__all__ = ["Batch", "BatchStatus", "REQUIRED_BATCH_FILES"]
