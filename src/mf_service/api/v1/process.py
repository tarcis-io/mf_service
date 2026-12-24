"""The ``POST /process`` route — start processing a batch.

Processing is a **general** operation, not scoped to a user: there is no
``X-User-Id`` here. The route selects a batch (a specific id, or the oldest batch
in the ``created`` status when none is given), flips it to ``processing``,
returns it immediately, and runs the engine pipeline
(:mod:`mf_service.processing`) in a background job that moves the batch to
``processed`` when the pipeline finishes — or to ``error`` with the failure text
if any task raises. The produced ``massflowai.xlsx`` (annotations + abundances
tabs) is uploaded to the batch's storage folder.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, BackgroundTasks, Query, status

from mf_service.core.deps import (
    AbundanceProcessorDep,
    AnnotationProcessorDep,
    BatchRepositoryDep,
    BatchStorageDep,
    SettingsDep,
)
from mf_service.core.jobs import finish_batch_job
from mf_service.domain import DEFAULT_MEASURE, DEFAULT_STATISTIC, BatchStatus
from mf_service.processing import run_pipeline
from mf_service.repository import BatchNotFoundError, BatchRepository
from mf_service.schemas import BatchResponse, ProcessRequest
from mf_service.storage import BatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_engine.processors.abundance import AbundanceProcessor
    from mf_engine.processors.annotation import AnnotationProcessor

# A deliberate, stable logger name (not the module __name__): processing logs
# group under "mf_service.process" regardless of where the route lives, so the
# hierarchy an operator filters on survives the route moving (e.g. to api/v2).
logger = logging.getLogger("mf_service.process")

router = APIRouter(tags=["process"])

__all__ = ["router"]


# MIME type per produced-file extension. Today the pipeline emits one workbook
# (massflowai.xlsx); the other mappings keep the upload correct if a future task
# adds a CSV/TSV output.
_CONTENT_TYPES = {
    ".xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ),
    ".tsv": "text/tab-separated-values",
    ".csv": "text/csv",
}
_DEFAULT_CONTENT_TYPE = "application/octet-stream"


def _content_type_for(filename: str) -> str:
    """MIME type for a produced file from its extension.

    The extension is matched case-insensitively (so ``.XLSX`` maps like
    ``.xlsx``). Falls back to ``application/octet-stream`` for an unrecognised
    extension, so an output is always uploaded with *some* content type rather
    than none.
    """
    _, _, extension = filename.rpartition(".")
    return _CONTENT_TYPES.get(f".{extension.lower()}", _DEFAULT_CONTENT_TYPE)


def _run_pipeline_then_finish(
    repo: BatchRepository,
    storage: BatchStorage,
    annotation_processor: AnnotationProcessor,
    abundance_processor: AbundanceProcessor,
    batch_id: str,
    *,
    statistic: str = DEFAULT_STATISTIC,
    measure: str = DEFAULT_MEASURE,
    fields: tuple[str, ...] | None = None,
) -> None:
    """Background job: run the pipeline, upload outputs, then finish the batch.

    Runs every pipeline task over the batch, uploads whatever files they produced
    (today one ``massflowai.xlsx`` with an annotations tab and one abundances tab
    per grouping field) to ``<batch id>/<name>``, and moves the batch to
    ``processed``. Any failure moves it to ``error`` with the exception text
    instead. Both outcomes stamp ``updated``. Finalisation (and the
    batch-deleted-mid-run case) is handled by
    :func:`~mf_service.core.jobs.finish_batch_job`.

    ``statistic``, ``measure`` and ``fields`` are the batch's abundance config,
    forwarded to the pipeline; they default to the module defaults (and ``None``
    for engine-chosen grouping) so a direct caller need not pass them, while
    :func:`process_batch` passes the claimed batch's own values.
    """

    def _process() -> None:
        logger.info("batch %s: running processing pipeline", batch_id)
        outputs = run_pipeline(
            batch_id,
            storage,
            annotation_processor,
            abundance_processor,
            statistic=statistic,
            measure=measure,
            fields=fields,
        )
        for name, data in outputs.items():
            storage.upload(
                batch_id, name, data, content_type=_content_type_for(name)
            )

    finish_batch_job(
        repo,
        storage,
        batch_id,
        success_status=BatchStatus.PROCESSED,
        work=_process,
    )


@router.post(
    "/process",
    response_model=BatchResponse,
    summary="Start processing a batch",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "No such batch, or no batch waiting to process"
        },
        status.HTTP_409_CONFLICT: {
            "description": "The batch is not in the 'created' status"
        },
    },
)
def process_batch(
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
    annotation_processor: AnnotationProcessorDep,
    abundance_processor: AbundanceProcessorDep,
    background: BackgroundTasks,
    body: ProcessRequest | None = None,
) -> BatchResponse:
    """Start processing a batch and return it (status ``processing``).

    With a ``batch_id`` in the body, processes that batch — ``404`` if it does
    not exist, ``409`` if it is not in the ``created`` status. With no body (or
    no ``batch_id``), processes the oldest ``created`` batch — ``404`` if none is
    waiting. Not scoped to a user: any batch is eligible.

    The batch is flipped to ``processing`` and returned at once; the engine
    pipeline runs in a background job that then moves it to ``processed`` (or
    ``error`` on failure).
    """
    batch_id = body.batch_id if body is not None else None
    if batch_id is not None:
        batch = repo.claim_for_processing(batch_id)
    else:
        claimed = repo.claim_oldest_created()
        if claimed is None:
            raise BatchNotFoundError("no batch waiting to process")
        batch = claimed

    background.add_task(
        _run_pipeline_then_finish,
        repo,
        storage,
        annotation_processor,
        abundance_processor,
        batch.id,
        statistic=batch.statistic,
        measure=batch.measure,
        fields=batch.fields,
    )
    return BatchResponse.from_domain(batch)


@router.post(
    "/process/timeouts",
    response_model=list[BatchResponse],
    summary="Time out stuck in-progress batches",
    responses={
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "older_than_seconds must be a positive integer"
        },
    },
)
def timeout_stuck_batches(
    repo: BatchRepositoryDep,
    settings: SettingsDep,
    older_than_seconds: Annotated[
        int | None,
        Query(
            ge=1,
            description=(
                "Age in seconds past which an in-progress batch is considered "
                "stuck. Omit to use MF_SERVICE_PROCESSING_TIMEOUT_SECONDS."
            ),
        ),
    ] = None,
) -> list[BatchResponse]:
    """Move batches stuck mid-processing to ``error`` and return them.

    Sweeps every batch whose status is ``creating`` or ``processing`` and whose
    ``updated`` is older than the threshold — a batch whose background job died
    leaves it wedged in such a state — setting each to ``error`` with a timeout
    message. Not scoped to a user; it is a global maintenance operation (so no
    ``X-User-Id``), meant to be run on a schedule.

    The threshold is ``older_than_seconds`` when given (must be ``>= 1``),
    otherwise ``MF_SERVICE_PROCESSING_TIMEOUT_SECONDS`` (default one hour).
    Returns the batches it timed out (empty if none were stuck).
    """
    seconds = (
        older_than_seconds
        if older_than_seconds is not None
        else settings.processing_timeout_seconds
    )
    cutoff = datetime.now(UTC) - timedelta(seconds=seconds)
    timed_out = repo.fail_timed_out(
        cutoff,
        error_message=(
            f"Processing timed out: no status change in over {seconds} seconds."
        ),
    )
    if timed_out:
        logger.warning(
            "timeout sweep: moved %d stuck batch(es) to error: %s",
            len(timed_out),
            ", ".join(b.id for b in timed_out),
        )
    return [BatchResponse.from_domain(b) for b in timed_out]
