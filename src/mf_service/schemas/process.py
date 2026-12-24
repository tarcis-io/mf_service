"""Schema for the ``/process`` endpoint — its optional request body."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Bound the id length so a pathological multi-KB value can't become a Firestore
# key lookup; a real id is a 36-char UUID4, well under this.
_MAX_BATCH_ID_LENGTH = 255


class ProcessRequest(BaseModel):
    """Body of ``POST /process``. All fields optional; the body itself may be
    omitted entirely to process the oldest ``created`` batch.
    """

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    batch_id: str | None = Field(
        default=None,
        max_length=_MAX_BATCH_ID_LENGTH,
        description=(
            "Id of the batch to process. Omit to process the oldest batch in "
            "the 'created' status."
        ),
        examples=["3f2504e0-4f89-41d3-9a0c-0305e82c3301"],
    )

    @field_validator("batch_id")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        """Fold a blank/whitespace-only ``batch_id`` to ``None``.

        ``str_strip_whitespace`` turns a value like ``"   "`` into ``""``, which
        would otherwise be taken as an explicit (non-existent) id and 404. Folding
        it to ``None`` routes it to the no-id behaviour — process the oldest
        ``created`` batch — so a blank string and an omitted field act alike.
        """
        return value or None


__all__ = ["ProcessRequest"]
