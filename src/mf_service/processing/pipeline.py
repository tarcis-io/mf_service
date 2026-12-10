"""The batch processing pipeline — engine work that turns inputs into outputs.

A batch that has reached ``created`` (all input files uploaded) is processed by
a **pipeline**: an ordered sequence of :class:`PipelineTask` steps sharing a
mutable :class:`PipelineContext`. Each task runs one :mod:`mf_engine` processor
over the batch's input tables and contributes a :class:`Sheet` to the context;
:func:`run_pipeline` collects every sheet into a single workbook,
:data:`RESULTS_OUTPUT`. Today two tasks run — :class:`AnnotationTask` (*what*
each feature is) and :class:`AbundanceTask` (*how much* of it there is per sample
type) — and both key on ``Feature ID``, so their sheets line up row-for-row.
More tasks slot into :data:`DEFAULT_PIPELINE` without touching the route or the
background job: each just appends another sheet.

The pipeline is storage-driven: it reads a batch's input files through the
:class:`~mf_service.storage.BatchStorage`, runs the I/O-free engine over the
parsed records, and records sheets back onto the context. ``mf_engine`` and
``openpyxl`` are imported lazily so importing this module stays cheap.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from mf_service.storage import BatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_engine.processors.abundance import AbundanceProcessor
    from mf_engine.processors.annotation import AnnotationProcessor

#: The processing output: one workbook with a sheet per task. Written under
#: ``<batch id>/<name>`` so it lists and downloads through the same endpoints as
#: the inputs.
RESULTS_OUTPUT = "results.xlsx"

#: Worksheet titles, in the order their tabs appear in the workbook.
ANNOTATIONS_SHEET = "annotations"
ABUNDANCES_SHEET = "abundances"

# Input files the tasks read. The feature table feeds both processors; the other
# files feed one each. (mzmine_full_feature_table.csv is uploaded but not an
# input to either processor today.)
_GNPS_ANNOTATIONS_FILE = "mzmine_annotations.csv"
_GNPS_FEATURE_TABLE_FILE = "gnps_feature_table_reformated.csv"
_GNPS_LIBRARY_FILE = "gnps_merged_results.tsv"
_MZMINE_METADATA_FILE = "mzmine_metadata.csv"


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


@dataclass
class Sheet:
    """One worksheet of the results workbook — a titled, column-ordered table.

    ``columns`` fixes the header and order so the sheet's schema is stable even
    when a record omits a key (written blank) or carries an extra one (ignored),
    mirroring ``csv.DictWriter(extrasaction="ignore")``.
    """

    title: str
    columns: list[str]
    rows: list[dict[str, Any]]


def _write_workbook(sheets: list[Sheet]) -> bytes:
    """Serialise ``sheets`` into one ``.xlsx`` workbook, one tab per sheet.

    Each sheet becomes a worksheet titled ``sheet.title`` with ``sheet.columns``
    as the header row; a cell missing from a record is left blank and an extra
    key is dropped, so each tab's columns are exactly ``sheet.columns``.
    ``openpyxl`` is imported here (not at module load) so importing the pipeline
    never requires it.
    """
    from openpyxl import Workbook

    workbook = Workbook()
    # A fresh Workbook starts with one empty sheet; remove it so only our tabs,
    # in order, remain (openpyxl offers no "start empty").
    workbook.remove(workbook.active)
    for sheet in sheets:
        worksheet = workbook.create_sheet(title=sheet.title)
        worksheet.append(sheet.columns)
        for record in sheet.rows:
            worksheet.append([record.get(column) for column in sheet.columns])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@dataclass
class PipelineContext:
    """State threaded through a pipeline run.

    ``batch_id`` scopes every storage access to the batch's folder.
    ``annotation_processor`` and ``abundance_processor`` are the engine
    processors the tasks run. ``sheets`` collects the worksheet each task
    produces, in run order; :func:`run_pipeline` writes them into one workbook
    once every task has finished, so a failure part-way writes nothing.
    """

    batch_id: str
    storage: BatchStorage
    annotation_processor: AnnotationProcessor
    abundance_processor: AbundanceProcessor
    sheets: list[Sheet] = field(default_factory=list)


class PipelineTask(Protocol):
    """One step of the processing pipeline."""

    def run(self, ctx: PipelineContext) -> None:
        """Do the step's work, reading from and recording onto ``ctx``."""


class AnnotationTask:
    """Run the annotation processor over a batch's inputs into an annotations sheet.

    Reads the three input tables the processor needs from storage, runs the
    I/O-free ``AnnotationProcessor``, and appends the annotation table as the
    :data:`ANNOTATIONS_SHEET` sheet (:func:`run_pipeline` writes it).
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
        result = ctx.annotation_processor.process(annotation_input)
        ctx.sheets.append(
            Sheet(
                title=ANNOTATIONS_SHEET,
                columns=list(ANNOTATION_COLUMNS),
                rows=result.annotations,
            )
        )


class AbundanceTask:
    """Run the abundance processor over a batch's inputs into an abundances sheet.

    Reads the feature table and the sample metadata, runs the I/O-free
    ``AbundanceProcessor`` (which collapses the per-sample intensity columns into
    one value per sample type), and appends the result as the
    :data:`ABUNDANCES_SHEET` sheet. The processor keys on ``Feature ID`` with the
    same rule as the annotation task, so the two sheets line up one-to-one. Its
    output columns are data-driven (``Feature ID`` plus the sample types present),
    so the header comes from :attr:`AbundanceResult.sample_types` rather than a
    fixed constant.
    """

    def run(self, ctx: PipelineContext) -> None:
        from mf_engine.processors.abundance import AbundanceInput

        abundance_input = AbundanceInput(
            feature_table=_read_table(
                ctx.storage.download(ctx.batch_id, _GNPS_FEATURE_TABLE_FILE),
                name=_GNPS_FEATURE_TABLE_FILE,
            ),
            metadata=_read_table(
                ctx.storage.download(ctx.batch_id, _MZMINE_METADATA_FILE),
                name=_MZMINE_METADATA_FILE,
            ),
        )
        result = ctx.abundance_processor.process(abundance_input)
        ctx.sheets.append(
            Sheet(
                title=ABUNDANCES_SHEET,
                columns=["Feature ID", *result.sample_types],
                rows=result.abundances,
            )
        )


#: The pipeline, in run order (and sheet/tab order in the workbook). Appending a
#: task here adds a tab without changing the route or the background job.
DEFAULT_PIPELINE: tuple[PipelineTask, ...] = (AnnotationTask(), AbundanceTask())


def run_pipeline(
    batch_id: str,
    storage: BatchStorage,
    annotation_processor: AnnotationProcessor,
    abundance_processor: AbundanceProcessor,
    *,
    pipeline: tuple[PipelineTask, ...] = DEFAULT_PIPELINE,
) -> dict[str, bytes]:
    """Run every task over ``batch_id`` and return the files produced.

    Tasks run in order against one shared context, each appending a sheet; the
    collected sheets are written into one workbook (:data:`RESULTS_OUTPUT`) and
    returned as ``{name: bytes}`` (not uploaded here) so the caller controls when
    it is written — nothing is produced if a task raises part-way through.
    """
    ctx = PipelineContext(
        batch_id=batch_id,
        storage=storage,
        annotation_processor=annotation_processor,
        abundance_processor=abundance_processor,
    )
    for task in pipeline:
        task.run(ctx)
    return {RESULTS_OUTPUT: _write_workbook(ctx.sheets)}


__all__ = [
    "RESULTS_OUTPUT",
    "ANNOTATIONS_SHEET",
    "ABUNDANCES_SHEET",
    "Sheet",
    "PipelineContext",
    "PipelineTask",
    "AnnotationTask",
    "AbundanceTask",
    "DEFAULT_PIPELINE",
    "run_pipeline",
]
