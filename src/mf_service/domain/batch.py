"""The storage-agnostic ``Batch`` entity and its lifecycle status.

:class:`Batch` is the service's own vocabulary for a unit of processing work; it
does not depend on FastAPI, pydantic, or any storage backend, so it has a single
definition the transport and persistence layers both map to.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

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

#: Defaults for the abundance step's aggregation knobs, used when a batch does not
#: set its own. Each batch carries these as caller-supplied config (chosen at
#: creation), so one aggregated or grouped differently needs no code change.
#: Defined on the entity that owns the fields, so the create-request defaults, the
#: storage read-back fallbacks, and the pipeline defaults share one source.
#:
#: ``Batch.fields`` has no constant — its default is ``None`` ("let the engine
#: choose"; see :class:`Batch`). ``Final`` without an explicit type gives each the
#: inferred *literal* type (``Literal["mean"]`` / ``Literal["area"]``), so they
#: double as the schema's ``statistic`` default, typed as a ``Literal`` union a
#: plain ``str`` would not satisfy.
DEFAULT_STATISTIC: Final = "mean"
DEFAULT_MEASURE: Final = "area"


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

    ``statistic``, ``measure`` and ``fields`` are caller-supplied processing config
    (set at creation): how the abundance step aggregates each feature's per-sample
    values (``statistic`` — ``"mean"``, ``"sum"``, …), which per-sample metric it
    aggregates (``measure`` — ``"area"``, ``"height"``, …), and which
    ``metadata.csv`` column(s) it groups by (``fields`` — a tuple of column names,
    or ``None`` to let the engine choose: ``ATTRIBUTE_Sample_Type`` if present, else
    every candidate column). They default to :data:`DEFAULT_STATISTIC`,
    :data:`DEFAULT_MEASURE` and ``None``, and travel with the batch through every
    state change, so the processing pipeline reads them off the batch rather than
    pinning service-wide constants.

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
    # Caller-supplied abundance config (chosen at creation). All have defaults, so
    # they sit among the defaulted fields rather than beside `name`; see the class
    # docstring for what each controls. `fields` is a tuple (not a list) so the
    # frozen entity stays immutable and hashable.
    statistic: str = DEFAULT_STATISTIC
    measure: str = DEFAULT_MEASURE
    fields: tuple[str, ...] | None = None
    id: str = field(default_factory=_new_id)
    created: datetime = field(default_factory=_now)
    status: BatchStatus = BatchStatus.CREATING
    error_message: str | None = None
    # Not a constructor argument: __post_init__ sets it to ``created`` at birth and
    # reconstitute() restores the stored value when rebuilding — both via
    # object.__setattr__, since the frozen class rejects plain assignment.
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
        statistic: str = DEFAULT_STATISTIC,
        measure: str = DEFAULT_MEASURE,
        fields: tuple[str, ...] | None = None,
    ) -> Batch:
        """Rebuild a batch from stored fields, preserving ``updated``.

        The single blessed way to reconstruct a persisted batch (from storage, or
        as the basis for :meth:`with_status` / :meth:`rename`): it restores the
        stored ``updated`` in one place rather than in every caller that reads a
        batch back.

        ``statistic``, ``measure`` and ``fields`` default to the module defaults
        (and ``None``) so a batch persisted before these fields existed reads back
        on the documented defaults rather than failing.
        """
        batch = cls(
            user_id=user_id,
            name=name,
            statistic=statistic,
            measure=measure,
            fields=fields,
            id=id,
            created=created,
            status=status,
            error_message=error_message,
        )
        object.__setattr__(batch, "updated", updated)
        return batch

    def _evolve(self, **changes: Any) -> Batch:
        """Return a copy with ``changes`` applied to the current field values.

        The one place an existing batch is rebuilt into a modified copy:
        :meth:`with_status` and :meth:`rename` state only the fields they change
        and let every other field — including one added to the entity later —
        carry over automatically, instead of each re-listing the whole field set.
        Reads the current values straight off the dataclass fields, overlays
        ``changes``, and rebuilds through :meth:`reconstitute` (the blessed path,
        which restores the ``init=False`` ``updated``).

        ``dataclasses.replace`` can't serve here: it cannot set the ``init=False``
        ``updated`` and ``__post_init__`` would reset it to ``created``, breaking
        :meth:`rename`'s "``updated`` is preserved" contract.
        """
        current: dict[str, Any] = {
            f.name: getattr(self, f.name) for f in dataclass_fields(self)
        }
        return Batch.reconstitute(**{**current, **changes})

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
        return self._evolve(
            status=status,
            updated=_now(),
            error_message=(
                error_message if status is BatchStatus.ERROR else None
            ),
        )

    def rename(self, name: str) -> Batch:
        """Return a copy with ``name`` changed, leaving :attr:`updated` untouched.

        A rename is not a status change, so ``updated`` is preserved (unlike
        :meth:`with_status`); every other field carries over.
        """
        return self._evolve(name=name)


__all__ = [
    "Batch",
    "BatchStatus",
    "REQUIRED_BATCH_FILES",
    "DEFAULT_STATISTIC",
    "DEFAULT_MEASURE",
]
