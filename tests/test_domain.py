"""Tests for the Batch domain entity."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from mf_service.domain import (
    DEFAULT_MEASURE,
    DEFAULT_STATISTIC,
    Batch,
    BatchStatus,
)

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


def test_new_batch_defaults_abundance_config() -> None:
    # Omitting the config yields the documented defaults (and no explicit grouping
    # fields), so every existing caller that builds a Batch with just user_id/name
    # keeps the prior behaviour.
    batch = Batch(user_id="u1", name="b1")
    assert batch.statistic == DEFAULT_STATISTIC
    assert batch.measure == DEFAULT_MEASURE
    assert batch.fields is None


def test_abundance_config_survives_status_change_and_rename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The config is caller-supplied and must travel with the batch through every
    # state change — otherwise the values chosen at creation would be lost by the
    # time the processing pipeline reads them.
    monkeypatch.setattr("mf_service.domain.batch._now", lambda: LATER)
    batch = Batch(
        user_id="u1",
        name="b1",
        statistic="sum",
        measure="height",
        fields=("ATTRIBUTE_Specie",),
    )
    for derived in (batch.with_status(BatchStatus.CREATED), batch.rename("new")):
        assert derived.statistic == "sum"
        assert derived.measure == "height"
        assert derived.fields == ("ATTRIBUTE_Specie",)


def test_reconstitute_defaults_abundance_config_when_absent() -> None:
    # reconstitute defaults the config, so a batch persisted before these fields
    # existed (whose stored document carries no such keys) rebuilds on the
    # documented defaults rather than raising. The Firestore repo relies on this.
    rebuilt = Batch.reconstitute(
        user_id="u1",
        name="b1",
        id="fixed-id",
        created=datetime(2026, 1, 1, tzinfo=UTC),
        updated=LATER,
        status=BatchStatus.CREATED,
    )
    assert rebuilt.statistic == DEFAULT_STATISTIC
    assert rebuilt.measure == DEFAULT_MEASURE
    assert rebuilt.fields is None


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


# --- reflective field-parity guards (pair with Batch._evolve) ----------------
#
# with_status and rename rebuild the batch through Batch._evolve, which copies
# every field off the entity and overlays only what changes. These iterate
# dataclasses.fields(Batch) rather than naming fields, so a field added to the
# entity later that _evolve fails to carry (or that a hand-written copy would
# drop) fails here — turning silent data loss into a red test.


def _non_default_batch() -> Batch:
    """A batch with every caller-set field at a non-default value."""
    return Batch(
        user_id="u1",
        name="b1",
        statistic="sum",
        measure="height",
        fields=("ATTRIBUTE_Specie",),
    )


def test_with_status_carries_every_field_except_status_and_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    monkeypatch.setattr("mf_service.domain.batch._now", lambda: LATER)
    original = _non_default_batch()
    moved = original.with_status(BatchStatus.PROCESSED)

    # Only status and updated change on a non-error move (error_message was
    # already None here); every other field — including one added later — carries.
    changed = {"status", "updated"}
    for f in dataclasses.fields(Batch):
        if f.name in changed:
            continue
        assert getattr(moved, f.name) == getattr(original, f.name), f.name
    assert moved.status is BatchStatus.PROCESSED
    assert moved.updated == LATER


def test_rename_carries_every_field_except_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    monkeypatch.setattr("mf_service.domain.batch._now", lambda: LATER)
    # Give it a distinct status/updated first, so "everything but name" is a real
    # assertion rather than comparing two freshly-born batches.
    original = _non_default_batch().with_status(BatchStatus.CREATED)
    renamed = original.rename("renamed")

    for f in dataclasses.fields(Batch):
        if f.name == "name":
            continue
        assert getattr(renamed, f.name) == getattr(original, f.name), f.name
    assert renamed.name == "renamed"
