"""Schemas for the ``/batches`` endpoints — the request/response contracts.

The wire format for a :class:`~mf_service.domain.Batch` is defined once in
:class:`BatchResponse`, mapped from the entity by :meth:`BatchResponse.from_domain`.
Creating and renaming a batch both take a JSON ``name`` with identical rules, so
the field is defined once in :data:`_NameField` and reused by both bodies.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from mf_service.domain import (
    DEFAULT_MEASURE,
    DEFAULT_STATISTIC,
    Batch,
    BatchStatus,
)
from mf_service.storage import StoredFile

#: The statistics the abundance step accepts. A Literal so an unknown value is a
#: 422 at the API boundary rather than surfacing only at processing time.
#: ``measure``, whose valid set is engine- and export-defined (and open-ended),
#: stays a free string the engine validates instead.
#:
#: This set is a **manual mirror** of the engine's statistics — the engine owns
#: the canonical list, so if it gains one (e.g. ``stddev``) this Literal must be
#: bumped to accept it, and until then the new value is a 422 here. A unit test
#: pins the set so any change is deliberate; if the coupling ever chafes, relax
#: this to a validated free string like ``measure``.
StatisticName = Literal["mean", "sum", "max", "min", "median", "count"]

#: One grouping column: trimmed and non-empty, so a blank entry in a ``fields``
#: list is a 422 rather than an empty grouping key the engine would reject.
_GroupingField = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]


# Length caps for the free-text fields, named per purpose: they happen to share a
# value but are independent limits (a batch name and an abundance measure are not
# the same kind of string), so they are not collapsed into one shared constant.
_MAX_NAME_LENGTH = 255
_MAX_MEASURE_LENGTH = 255

# Reusable field definitions for the request bodies, as ``Annotated`` aliases (the
# same pattern as :data:`_GroupingField`). One definition is applied wherever the
# field appears — e.g. ``name`` on both create and rename — and Pydantic rebuilds
# it per model, so there is no shared-``FieldInfo`` pitfall and no factory needed.
# Each alias carries its constraints/description/examples; an optional field's
# default is set at the use site on the model.

#: The batch ``name``: 1–:data:`_MAX_NAME_LENGTH` chars (trimmed by the model
#: config), unique per user. Required on both create and rename.
_NameField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=_MAX_NAME_LENGTH,
        description="Human-readable batch name; unique per user.",
        examples=["Spring run 2026"],
    ),
]

#: The optional abundance ``statistic``; defaults to
#: :data:`~mf_service.domain.DEFAULT_STATISTIC` at the use site.
_StatisticField = Annotated[
    StatisticName,
    Field(
        description=(
            "How replicate samples in a group are combined. Optional; "
            f"defaults to '{DEFAULT_STATISTIC}'."
        ),
        examples=["mean", "sum"],
    ),
]

#: The optional abundance ``measure``. A free string (not a Literal): the valid set
#: is engine- and export-defined and open-ended, so the engine validates the value
#: — an unusable one fails the batch with a clear message. ``min_length=1`` rejects
#: a blank up front. Defaults to :data:`~mf_service.domain.DEFAULT_MEASURE`.
_MeasureField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=_MAX_MEASURE_LENGTH,
        description=(
            "Which per-sample metric is aggregated (e.g. 'area', 'height', "
            "'detection_rate'); non-'area' measures need the full MZmine export. "
            f"Optional; defaults to '{DEFAULT_MEASURE}'."
        ),
        examples=["area", "height"],
    ),
]

#: The optional grouping ``fields``: ``metadata.csv`` column names — one abundances
#: tab per field — or ``None`` to let the engine choose the grouping column(s) (see
#: :class:`~mf_service.domain.Batch`). ``min_length=1`` rejects an explicit empty
#: list (which the engine treats as an error) with a 422; each entry is trimmed and
#: must be non-empty (see :data:`_GroupingField`).
_FieldsField = Annotated[
    list[_GroupingField] | None,
    Field(
        min_length=1,
        description=(
            "metadata.csv column(s) to group abundances by — one result tab per "
            "field. Omit to let the engine choose the grouping column(s)."
        ),
        examples=[["ATTRIBUTE_Specie", "ATTRIBUTE_Genus"]],
    ),
]


# Strict bodies: trim strings, and reject any unknown field (``extra="forbid"``)
# so a caller's typo — or an attempt to set a server-managed field — surfaces as
# a 422 rather than being silently dropped. A ConfigDict (not a bare dict) so it
# assigns cleanly to each model's `model_config`.
_STRICT_BODY = ConfigDict(str_strip_whitespace=True, extra="forbid")


# Create and update share one field today but are kept as two classes on purpose:
# each is a distinct, separately-named OpenAPI schema (the contract clients
# generate code against), and keeping them apart lets a future create- or
# update-only field be added without re-splitting a merged model. The shared
# parts (the field, the strict config) are already factored out above.
class BatchCreateRequest(BaseModel):
    """Body of ``POST /batches``: the new batch's name (unique per user), and
    optionally the abundance ``statistic``, ``measure`` and grouping ``fields``."""

    model_config = _STRICT_BODY

    name: _NameField
    statistic: _StatisticField = DEFAULT_STATISTIC
    measure: _MeasureField = DEFAULT_MEASURE
    fields: _FieldsField = None


class BatchUpdateRequest(BaseModel):
    """Body of ``PATCH /batches/{id}``. Only the name may be updated."""

    model_config = _STRICT_BODY

    name: _NameField


class BatchResponse(BaseModel):
    """A batch as returned by the API."""

    # Populate straight from a domain Batch's attributes (see from_domain), so a
    # new field flows through without a hand-written copy to keep in sync.
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(
        description="Server-assigned batch id (UUID4).",
        examples=["3f2504e0-4f89-41d3-9a0c-0305e82c3301"],
    )
    user_id: str = Field(
        description="Id of the user who owns the batch.",
        examples=["user-123"],
    )
    name: str = Field(
        description="Human-readable batch name; unique per user.",
        examples=["Spring run 2026"],
    )
    statistic: str = Field(
        description="How replicate samples in a group are combined.",
        examples=["mean"],
    )
    measure: str = Field(
        description="Which per-sample metric the abundance step aggregates.",
        examples=["area"],
    )
    fields: list[str] | None = Field(
        default=None,
        description=(
            "metadata.csv column(s) the abundances are grouped by, or null to "
            "let the engine choose."
        ),
        examples=[["ATTRIBUTE_Sample_Type"]],
    )
    created: datetime = Field(
        description="When the batch was created (UTC).",
        examples=["2026-01-15T09:30:00+00:00"],
    )
    updated: datetime = Field(
        description="When the batch's status last changed (UTC); equals "
        "'created' until the first status change.",
        examples=["2026-01-15T09:30:00+00:00"],
    )
    status: BatchStatus = Field(
        description="Lifecycle status of the batch.",
        examples=["creating"],
    )
    error_message: str | None = Field(
        default=None,
        description="Failure detail; set only when status is 'error'.",
        examples=["Processing failed: engine timed out"],
    )

    @classmethod
    def from_domain(cls, batch: Batch) -> BatchResponse:
        """Build the response model from a domain :class:`Batch`."""
        return cls.model_validate(batch)


class BatchCreatedResponse(BaseModel):
    """The ``201`` body of ``POST /batches``: the new batch plus upload URLs.

    ``batch`` is the batch in its initial ``creating`` status (same shape as
    every other batch response). ``upload_urls`` maps each required filename to a
    short-lived signed URL the caller ``PUT``s that file's bytes to, uploading
    directly to object storage. Once all are uploaded the caller confirms via
    ``POST /batches/{id}/complete``, which moves the batch to ``created``. The
    URLs are returned only here, at creation — they are not stored or re-fetchable.
    """

    batch: BatchResponse = Field(description="The created batch (status 'creating').")
    upload_urls: dict[str, str] = Field(
        description="Map of required filename → signed upload URL (PUT).",
        examples=[
            {
                "mzmine_full_feature_table.csv": "https://storage.googleapis.com/...",
                "metadata.csv": "https://storage.googleapis.com/...",
            }
        ],
    )


class BatchFileResponse(BaseModel):
    """One of a batch's stored files, as returned by the files listing."""

    # Populated from a storage StoredFile's attributes (see from_stored); the
    # field names match, so no hand-written copy to keep in sync.
    model_config = ConfigDict(from_attributes=True)

    filename: str = Field(
        description="The file's name within the batch.",
        examples=["annotations.csv"],
    )
    size: int = Field(
        description="Size of the file in bytes.",
        examples=[20480],
    )
    content_type: str = Field(
        description="The file's MIME type.",
        examples=["text/csv"],
    )
    updated: datetime | None = Field(
        default=None,
        description="When the file was last written (UTC), if known.",
        examples=["2026-01-15T09:30:05+00:00"],
    )

    @classmethod
    def from_stored(cls, stored: StoredFile) -> BatchFileResponse:
        """Build the response model from a storage :class:`StoredFile`."""
        return cls.model_validate(stored)


__all__ = [
    "BatchCreateRequest",
    "BatchUpdateRequest",
    "BatchResponse",
    "BatchCreatedResponse",
    "BatchFileResponse",
]
