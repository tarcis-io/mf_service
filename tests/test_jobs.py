"""Tests for the shared background-job finaliser.

``finish_batch_job`` is exercised directly against the in-memory repository and
storage (no engine needed): it runs a ``work`` callable, then moves the batch to
a terminal status — tolerating the batch being deleted mid-job by swallowing the
not-found error and dropping any files the job wrote. The last two tests cover its
resilience: a terminal-status write that fails for a reason *other* than deletion
is logged and left for the timeout sweep (not re-raised), and a failure while
dropping orphaned files is likewise swallowed — the job runs after the response,
so it must never crash the worker over a backend blip.
"""

from __future__ import annotations

import pytest

from mf_service.core.jobs import finish_batch_job
from mf_service.domain import Batch, BatchStatus
from mf_service.repository import InMemoryBatchRepository
from mf_service.storage import InMemoryBatchStorage


def _created_batch(repo: InMemoryBatchRepository, name: str = "b1") -> Batch:
    """Persist a batch (born 'creating') and return it."""
    return repo.create(Batch(user_id="u1", name=name))


def test_success_moves_batch_to_success_status() -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)

    ran: list[str] = []
    finish_batch_job(
        repo,
        storage,
        batch.id,
        success_status=BatchStatus.PROCESSED,
        work=lambda: ran.append("did work"),
    )

    assert ran == ["did work"]  # the work callable ran
    assert repo.get("u1", batch.id).status is BatchStatus.PROCESSED


def test_work_failure_moves_batch_to_error_with_message() -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)

    def boom() -> None:
        raise RuntimeError("work exploded")

    finish_batch_job(
        repo,
        storage,
        batch.id,
        success_status=BatchStatus.PROCESSED,
        work=boom,
    )

    stored = repo.get("u1", batch.id)
    assert stored.status is BatchStatus.ERROR
    assert stored.error_message == "work exploded"


def test_success_on_deleted_batch_cleans_up_orphaned_files() -> None:
    # The batch is gone before the terminal write (deleted mid-job), but the job
    # already wrote files: the final status write is a no-op and the orphaned
    # files are dropped so nothing is left pointing at a batch that no longer
    # exists.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()

    def write_output() -> None:
        storage.upload("ghost", "annotations.csv", b"data", content_type="text/csv")

    finish_batch_job(
        repo,
        storage,
        "ghost",  # never persisted
        success_status=BatchStatus.PROCESSED,
        work=write_output,
    )

    # No batch to mark, and the file the job wrote has been cleaned up.
    assert storage.files_for("ghost") == {}


def test_failure_on_deleted_batch_is_a_noop() -> None:
    # Work fails AND the batch is gone, so the error write also finds nothing:
    # the finaliser must swallow it (and the cleanup of a batch with no files is
    # itself a no-op).
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()

    def boom() -> None:
        raise RuntimeError("work exploded")

    # Must not raise even though neither the batch nor any files exist.
    finish_batch_job(
        repo,
        storage,
        "ghost",
        success_status=BatchStatus.PROCESSED,
        work=boom,
    )
    assert storage.files_for("ghost") == {}


class _WriteFailsRepository(InMemoryBatchRepository):
    """A repository whose status write fails with a non-not-found backend error."""

    def update_status(self, *args: object, **kwargs: object) -> Batch:
        raise RuntimeError("firestore unavailable")


class _DeleteFailsStorage(InMemoryBatchStorage):
    """A storage whose batch-folder delete fails (a transient object-store error)."""

    def delete_batch(self, batch_id: str) -> None:
        raise RuntimeError("bucket unavailable")


def test_terminal_write_backend_failure_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The status write fails for a reason other than the batch being deleted
    # (e.g. the backend is transiently down). The finaliser must NOT crash the
    # background task; it logs the failure (distinct from a genuine timeout) and
    # leaves the batch for the POST /process/timeouts sweep.
    repo, storage = _WriteFailsRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)

    with caplog.at_level("ERROR", logger="mf_service.jobs"):
        finish_batch_job(
            repo,
            storage,
            batch.id,
            success_status=BatchStatus.PROCESSED,
            work=lambda: None,
        )  # must not raise

    assert "could not write terminal status" in caplog.text
    assert batch.id in caplog.text


def test_orphan_cleanup_failure_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The batch was deleted mid-job (status write raises BatchNotFoundError), so
    # the finaliser tries to drop the orphaned files — but that delete ALSO fails.
    # The cleanup is best-effort, so the error is logged and swallowed rather than
    # propagating out of the background task.
    repo, storage = InMemoryBatchRepository(), _DeleteFailsStorage()

    with caplog.at_level("ERROR", logger="mf_service.jobs"):
        finish_batch_job(
            repo,
            storage,
            "ghost",  # never persisted → update_status raises BatchNotFoundError
            success_status=BatchStatus.PROCESSED,
            work=lambda: None,
        )  # must not raise

    assert "failed to drop orphaned files" in caplog.text
