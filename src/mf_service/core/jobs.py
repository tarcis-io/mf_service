"""Shared finalisation for batch background jobs.

A background job has the shape: do some work that writes files to storage, then
move the batch to a terminal status. :func:`finish_batch_job` captures that shape
in one place — the processing pipeline is the one job today, but it stays shared
so a future job can't drift from it.

The job runs *after* the response is sent, so there is no caller left to return an
error to, and a ``DELETE`` can land between the response and the job's final
status write — removing the record (and the files that existed then) so that
write raises and any files the job wrote afterwards are orphaned. The finaliser
handles this: it swallows the not-found error, drops the orphaned files, and
records every outcome (success, job failure, mid-run delete, backend write
failure) through the module logger. The ``POST /process/timeouts`` sweep is the
backstop for a batch left wedged by a terminal-status write that could not
complete, so the finaliser never crashes the background task over one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from mf_service.domain import BatchStatus
from mf_service.repository import BatchNotFoundError, BatchRepository
from mf_service.storage import BatchStorage

# A deliberate, stable logger name (not the module __name__): background-job logs
# group under "mf_service.jobs" regardless of where the code lives, so the
# hierarchy an operator filters on is decoupled from the package layout.
logger = logging.getLogger("mf_service.jobs")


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
        logger.warning(
            "batch %s: job failed, moving to error: %s", batch_id, exc
        )
        _set_status_or_clean(
            repo, storage, batch_id, BatchStatus.ERROR, error_message=str(exc)
        )
    else:
        logger.info(
            "batch %s: job finished, moving to %s", batch_id, success_status.value
        )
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

    Handles the two ways the terminal write can fail (see the module docstring
    for the mid-run-delete race):

    - :class:`~mf_service.repository.BatchNotFoundError` — the batch was deleted,
      so this job's files are orphaned; drop them (see
      :func:`_drop_orphaned_files`).
    - any *other* failure (e.g. the backend is transiently down) — leave the
      batch in its pre-terminal status for the ``POST /process/timeouts`` sweep,
      logged distinctly (so it reads as "write failed", not a genuine timeout)
      rather than crashing the background task.
    """
    try:
        repo.update_status(batch_id, status, error_message=error_message)
    except BatchNotFoundError:
        logger.info(
            "batch %s: deleted mid-job; dropping any orphaned files", batch_id
        )
        _drop_orphaned_files(storage, batch_id)
    except Exception:  # backend write failed; sweep is the backstop
        logger.exception(
            "batch %s: could not write terminal status %s; leaving it for the "
            "timeout sweep",
            batch_id,
            status.value,
        )


def _drop_orphaned_files(storage: BatchStorage, batch_id: str) -> None:
    """Best-effort removal of files left under a batch that was deleted mid-job.

    :meth:`~mf_service.storage.BatchStorage.delete_batch` is itself a no-op when
    the job wrote nothing. A failure here (e.g. a transient object-store error)
    must not propagate out of the background task — the worst case is a few
    orphaned objects — so it is logged and swallowed.
    """
    try:
        storage.delete_batch(batch_id)
    except Exception:  # cleanup is best-effort; never crash the job
        logger.exception(
            "batch %s: failed to drop orphaned files after mid-job delete",
            batch_id,
        )


__all__ = ["finish_batch_job"]
