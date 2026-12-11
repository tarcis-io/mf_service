"""Shared finalisation for batch background jobs.

A background job has the shape: do some work that writes files to storage, then
move the batch to a terminal status. :func:`finish_batch_job` captures that shape
in one place — the processing pipeline is the one job today, but it stays shared
so a future job can't drift from it — and handles the one case the routes can't:
the batch being deleted while the job runs. The response is sent before the job
runs, so a ``DELETE`` can land in between; its delete removes the record (and the
files that existed then) before the job's final status write, so that write would
raise and any files the job writes afterwards would be left orphaned. The
finaliser swallows the error and drops those files.
"""

from __future__ import annotations

from collections.abc import Callable

from mf_service.domain import BatchStatus
from mf_service.repository import BatchNotFoundError, BatchRepository
from mf_service.storage import BatchStorage


def finish_batch_job(
    repo: BatchRepository,
    storage: BatchStorage,
    batch_id: str,
    *,
    success_status: BatchStatus,
    work: Callable[[], None],
) -> None:
    """Run ``work`` then move the batch to its terminal status.

    On success the batch moves to ``success_status``; if ``work`` raises, it
    moves to :attr:`~mf_service.domain.BatchStatus.ERROR` with the exception
    text. Either status write stamps ``updated``. If the batch was deleted while
    the job ran, the write is a no-op and any files the job wrote are removed so
    nothing is orphaned (see :func:`_set_status_or_clean`).
    """
    try:
        work()
    except Exception as exc:  # noqa: BLE001 - any job failure → error state
        _set_status_or_clean(
            repo, storage, batch_id, BatchStatus.ERROR, error_message=str(exc)
        )
    else:
        _set_status_or_clean(repo, storage, batch_id, success_status)


def _set_status_or_clean(
    repo: BatchRepository,
    storage: BatchStorage,
    batch_id: str,
    status: BatchStatus,
    *,
    error_message: str | None = None,
) -> None:
    """Move the batch to ``status``, or clean up if it was deleted mid-job.

    When the status write raises
    :class:`~mf_service.repository.BatchNotFoundError` the batch was deleted
    while the job ran, so the files this job wrote are orphaned; drop them via
    :meth:`~mf_service.storage.BatchStorage.delete_batch` (itself a no-op if none
    were written).
    """
    try:
        repo.update_status(batch_id, status, error_message=error_message)
    except BatchNotFoundError:
        storage.delete_batch(batch_id)


__all__ = ["finish_batch_job"]
