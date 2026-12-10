"""The batch processing pipeline — engine work that turns inputs into outputs.

A batch that has reached ``created`` (all input files uploaded) is processed by
a **pipeline**: an ordered sequence of :class:`PipelineTask` steps sharing a
mutable :class:`PipelineContext`. Today there is one task
(:class:`AnnotationTask`), which runs :mod:`mf_engine`'s ``AnnotationProcessor``
over the batch's input files and records the annotation table as
:data:`ANNOTATIONS_OUTPUT`. More tasks slot into :data:`DEFAULT_PIPELINE`
without touching the route or the background job.

The pipeline is storage-driven: it reads a batch's input files through the
:class:`~mf_service.storage.BatchStorage`, runs the I/O-free engine over the
parsed records, and records outputs back onto the context. ``mf_engine`` is
imported lazily so importing this module stays cheap.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from mf_service.storage import BatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_engine.processors.annotation import AnnotationProcessor

#: The processing output, written under ``<batch id>/<name>`` so it lists and
#: downloads through the same endpoints as the inputs.
ANNOTATIONS_OUTPUT = "annotations.csv"

# Input files the annotation task reads, each feeding one AnnotationInput field.
# (The other two uploaded files are not inputs to this processor.)
_GNPS_ANNOTATIONS_FILE = "mzmine_annotations.csv"
_GNPS_FEATURE_TABLE_FILE = "gnps_feature_table_reformated.csv"
_GNPS_LIBRARY_FILE = "gnps_merged_results.tsv"


def _read_table(
    data: bytes, *, name: str, delimiter: str = ","
) -> list[dict[str, Any]]:
    """Parse CSV/TSV bytes into records (one dict per row).

    Inputs are required to be UTF-8 (a leading BOM is tolerated). A file in
    another encoding raises a clear :class:`ValueError` naming it, rather than
    letting a raw ``UnicodeDecodeError`` surface — so the batch's error_message
    tells the caller which file to re-export and why. ``name`` is the file's name
    (used only for that message).
    """
    try:
        text = data.decode("utf-8-sig")  # tolerate a BOM from exported tables
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"{name} is not valid UTF-8; re-export it as UTF-8."
        ) from exc
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return [dict(row) for row in reader]


def _write_csv(records: list[dict[str, Any]], columns: list[str]) -> bytes:
    """Serialise records to CSV bytes with a fixed column order.

    ``columns`` fixes the header and order so the output schema is stable even
    when a record omits a key (written blank) or carries an extra one (ignored).
    """
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(records)
    return buffer.getvalue().encode("utf-8")


@dataclass
class PipelineContext:
    """State threaded through a pipeline run.

    ``batch_id`` scopes every storage access to the batch's folder. ``processor``
    is the engine processor the annotation task needs. ``outputs`` collects the
    files a task produced (name -> bytes); the job uploads them once the pipeline
    finishes, so a failure part-way writes nothing.
    """

    batch_id: str
    storage: BatchStorage
    processor: AnnotationProcessor
    outputs: dict[str, bytes] = field(default_factory=dict)


class PipelineTask(Protocol):
    """One step of the processing pipeline."""

    def run(self, ctx: PipelineContext) -> None:
        """Do the step's work, reading from and recording onto ``ctx``."""


class AnnotationTask:
    """Run the annotation processor over a batch's inputs into an annotation table.

    Reads the three input tables the processor needs from storage, runs the
    I/O-free ``AnnotationProcessor``, and records the result as
    :data:`ANNOTATIONS_OUTPUT` on the context (the job uploads it).
    """

    def run(self, ctx: PipelineContext) -> None:
        # ANNOTATION_COLUMNS is re-exported at the package level; the processor
        # and its input live in the ``annotation`` submodule.
        from mf_engine.processors import ANNOTATION_COLUMNS
        from mf_engine.processors.annotation import AnnotationInput

        annotation_input = AnnotationInput(
            annotations=_read_table(
                ctx.storage.download(ctx.batch_id, _GNPS_ANNOTATIONS_FILE),
                name=_GNPS_ANNOTATIONS_FILE,
            ),
            feature_table=_read_table(
                ctx.storage.download(ctx.batch_id, _GNPS_FEATURE_TABLE_FILE),
                name=_GNPS_FEATURE_TABLE_FILE,
            ),
            library=_read_table(
                ctx.storage.download(ctx.batch_id, _GNPS_LIBRARY_FILE),
                name=_GNPS_LIBRARY_FILE,
                delimiter="\t",
            ),
        )
        result = ctx.processor.process(annotation_input)
        ctx.outputs[ANNOTATIONS_OUTPUT] = _write_csv(
            result.annotations, list(ANNOTATION_COLUMNS)
        )


#: The pipeline, in run order. Appending a task here extends processing without
#: changing the route or the background job.
DEFAULT_PIPELINE: tuple[PipelineTask, ...] = (AnnotationTask(),)


def run_pipeline(
    batch_id: str,
    storage: BatchStorage,
    processor: AnnotationProcessor,
    *,
    pipeline: tuple[PipelineTask, ...] = DEFAULT_PIPELINE,
) -> dict[str, bytes]:
    """Run every task over ``batch_id`` and return the files produced.

    Tasks run in order against one shared context; each may read inputs and
    record outputs. The collected outputs are returned (not uploaded here) so
    the caller controls when they are written — nothing is stored if a task
    raises part-way through.
    """
    ctx = PipelineContext(
        batch_id=batch_id, storage=storage, processor=processor
    )
    for task in pipeline:
        task.run(ctx)
    return ctx.outputs


__all__ = [
    "ANNOTATIONS_OUTPUT",
    "PipelineContext",
    "PipelineTask",
    "AnnotationTask",
    "DEFAULT_PIPELINE",
    "run_pipeline",
]
