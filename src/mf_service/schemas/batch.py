"""Schemas for the ``/batches`` endpoints — the request/response contracts.

The wire format for a :class:`~mf_service.domain.Batch` is defined once in
:class:`BatchResponse`, mapped from the entity by :meth:`BatchResponse.from_domain`.
Creating and renaming a batch both take a JSON ``name`` with identical rules, so
the field is defined once in :func:`_name_field` and reused by both bodies.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from mf_service.domain import Batch, BatchStatus
from mf_service.storage import StoredFile


def _name_field() -> str:
    """The batch ``name`` field: trimmed, 1–255 chars, unique per user.

    A factory (rather than a shared instance) because a pydantic ``FieldInfo`` is
    bound to the model it is declared on; create and rename each get their own.
    """
    return Field(
        min_length=1,
        max_length=255,
        description="Human-readable batch name; unique per user.",
        examples=["Spring run 2026"],
    )


# Strict bodies: trim strings, and reject any unknown field (``extra="forbid"``)
# so a caller's typo — or an attempt to set a server-managed field — surfaces as
# a 422 rather than being silently dropped.
_STRICT_BODY = {"str_strip_whitespace": True, "extra": "forbid"}


# Create and update happen to share one field with identical rules today, but are
# kept as two classes on purpose: each is a distinct, separately-named schema in
# the OpenAPI document (``BatchCreateRequest`` / ``BatchUpdateRequest``), which is
# the contract clients generate code against. Collapsing them into one shared
# model would rename both to a single schema and couple the two endpoints' bodies,
# so a future field that applies to only one (say a create-only option) could no
# longer be added without re-splitting them. The shared parts (the field and the
# strict config) are already factored out above, so the remaining duplication is
# just the class shell.
class BatchCreateRequest(BaseModel):
    """Body of ``POST /batches``. The new batch's name (unique per user)."""

    model_config = _STRICT_BODY

    name: str = _name_field()


class BatchUpdateRequest(BaseModel):
    """Body of ``PATCH /batches/{id}``. Only the name may be updated."""

    model_config = _STRICT_BODY

    name: str = _name_field()


class BatchResponse(BaseModel):
    """A batch as returned by the API."""

    # Populate straight from a domain Batch's attributes (see from_domain), so a
    # new field flows through without a hand-written copy to keep in sync.
    model_config = {"from_attributes": True}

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
    created: datetime = Field(
        description="When the batch was created (UTC).",
        examples=["2026-01-15T09:30:00Z"],
    )
    updated: datetime = Field(
        description="When the batch's status last changed (UTC); equals "
        "'created' until the first status change.",
        examples=["2026-01-15T09:30:00Z"],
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
                "mzmine_annotations.csv": "https://storage.googleapis.com/...",
                "mzmine_metadata.csv": "https://storage.googleapis.com/...",
            }
        ],
    )


class BatchFileResponse(BaseModel):
    """One of a batch's stored files, as returned by the files listing."""

    # Populated from a storage StoredFile's attributes (see from_stored); the
    # field names match, so no hand-written copy to keep in sync.
    model_config = {"from_attributes": True}

    filename: str = Field(
        description="The file's name within the batch.",
        examples=["mzmine_annotations.csv"],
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
        examples=["2026-01-15T09:30:05Z"],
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
