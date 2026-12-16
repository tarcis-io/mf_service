"""Tests for the Batch domain entity."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from mf_service.domain import Batch, BatchStatus

LATER = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def test_new_batch_has_generated_id_and_timestamps() -> None:
    batch = Batch(user_id="u1", name="b1")
    # id is a valid UUID4 string.
    parsed = uuid.UUID(batch.id)
    assert parsed.version == 4
    # created/updated are timezone-aware UTC and equal at birth.
    assert batch.created.tzinfo is UTC
    assert batch.updated.tzinfo is UTC
    assert batch.updated == batch.created


def test_new_batch_defaults_to_creating_with_no_error() -> None:
    batch = Batch(user_id="u1", name="b1")
    assert batch.status is BatchStatus.CREATING
    assert batch.error_message is None


def test_ids_are_unique_across_instances() -> None:
    ids = {Batch(user_id="u1", name=f"b{i}").id for i in range(100)}
    assert len(ids) == 100


def test_status_values_in_lifecycle_order() -> None:
    assert [s.value for s in BatchStatus] == [
        "creating",
        "created",
        "processing",
        "processed",
        "error",
    ]


def test_batch_is_immutable() -> None:
    # The entity is a frozen dataclass: every field is read-only, so a batch
    # handed out from a store can't be mutated back into it. A state change must
    # go through with_status / rename, which return a new instance.
    import dataclasses

    batch = Batch(user_id="u1", name="b1")
    for field_name in ("name", "status", "updated", "error_message", "id"):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(batch, field_name, "x")


def test_with_status_returns_a_moved_copy_leaving_original_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch = Batch(user_id="u1", name="b1")
    created_at = batch.created
    original_updated = batch.updated
    # Pin the clock so the bump is observable (back-to-back now() calls are
    # otherwise usually equal to the microsecond).
    monkeypatch.setattr("mf_service.domain.batch._now", lambda: LATER)
    moved = batch.with_status(BatchStatus.CREATED)
    # A new instance is returned; the original is left as it was.
    assert moved is not batch
    assert batch.status is BatchStatus.CREATING
    assert batch.updated == original_updated
    # The moved copy carries the new status and a freshly stamped `updated`.
    assert moved.status is BatchStatus.CREATED
    assert moved.created == created_at  # creation time never moves
    assert moved.updated == LATER
    assert moved.updated != original_updated


def test_with_status_error_stores_message() -> None:
    moved = Batch(user_id="u1", name="b1").with_status(
        BatchStatus.ERROR, error_message="boom"
    )
    assert moved.status is BatchStatus.ERROR
    assert moved.error_message == "boom"


def test_with_status_clears_error_message_on_non_error() -> None:
    errored = Batch(user_id="u1", name="b1").with_status(
        BatchStatus.ERROR, error_message="boom"
    )
    # Moving away from error clears the message, even if one is passed.
    healthy = errored.with_status(BatchStatus.PROCESSED, error_message="ignored")
    assert healthy.error_message is None


def test_with_status_allows_any_transition() -> None:
    # No lifecycle enforcement: a "backwards" or skipping move is permitted.
    batch = Batch(user_id="u1", name="b1")
    moved = batch.with_status(BatchStatus.PROCESSED).with_status(
        BatchStatus.CREATING
    )
    assert moved.status is BatchStatus.CREATING


def test_rename_returns_a_renamed_copy_preserving_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A rename is not a status change, so `updated` is preserved (unlike
    # with_status), and the original is left untouched (immutability).
    monkeypatch.setattr("mf_service.domain.batch._now", lambda: LATER)
    moved = Batch(user_id="u1", name="b1").with_status(BatchStatus.CREATED)
    renamed = moved.rename("new")
    assert renamed is not moved
    assert renamed.name == "new"
    assert moved.name == "b1"  # original untouched
    # Everything else carries over, and `updated` is NOT re-stamped.
    assert renamed.updated == moved.updated == LATER
    assert renamed.id == moved.id
    assert renamed.created == moved.created
    assert renamed.status is moved.status


def test_reconstitute_preserves_all_fields_including_updated() -> None:
    # Rebuilding from stored fields restores `updated` as given, rather than
    # resetting it to `created` the way the constructor's __post_init__ would.
    batch = Batch.reconstitute(
        user_id="u1",
        name="b1",
        id="fixed-id",
        created=datetime(2026, 1, 1, tzinfo=UTC),
        updated=LATER,
        status=BatchStatus.PROCESSED,
        error_message="boom",
    )
    assert batch.id == "fixed-id"
    assert batch.user_id == "u1"
    assert batch.name == "b1"
    assert batch.created == datetime(2026, 1, 1, tzinfo=UTC)
    assert batch.updated == LATER  # not reset to created
    assert batch.status is BatchStatus.PROCESSED
    assert batch.error_message == "boom"


def test_reconstitute_is_independent_of_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # reconstitute is the one way to rebuild a batch with a distinct `updated`
    # (what the store does on every read). The rebuilt instance is independent:
    # it shares no state with the batch it was derived from.
    monkeypatch.setattr("mf_service.domain.batch._now", lambda: LATER)
    original = Batch(user_id="u1", name="b1").with_status(BatchStatus.CREATED)
    rebuilt = Batch.reconstitute(
        user_id=original.user_id,
        name=original.name,
        id=original.id,
        created=original.created,
        updated=original.updated,
        status=original.status,
        error_message=original.error_message,
    )
    # Every field matches, including the distinct `updated` (not reset to created).
    assert rebuilt == original
    assert rebuilt.updated == LATER
    assert rebuilt.updated != rebuilt.created
    # Independent objects: a further transition on one yields a new batch and
    # leaves the other untouched.
    moved = rebuilt.with_status(BatchStatus.PROCESSED)
    assert moved is not rebuilt
    assert rebuilt.status is BatchStatus.CREATED
    assert original.status is BatchStatus.CREATED
