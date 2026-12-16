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
RESULTS_OUTPUT = "massflowai.xlsx"

#: Worksheet titles, in the order their tabs appear in the workbook.
ANNOTATIONS_SHEET = "annotations"
ABUNDANCES_SHEET = "abundances"

# The input files the pipeline reads, each bound to a constant the two tasks and
# their tests share. Listed in the order the pipeline reads them: the annotation
# task reads the first three (annotations, feature table, library), then the
# abundance task reads the feature table again — shared, so the context fetches it
# once — and the sample metadata. Keep this order aligned with that read order.
#
# Only the feature table feeds both processors; the annotations, the library, and
# the metadata each feed one. Names follow the batch-wide convention: a file
# exported by gnps keeps its gnps_ prefix, while an input the user supplies
# (annotations, metadata) has a plain name. mzmine_full_feature_table.csv is a
# required upload but no processor reads it today, so it has no constant here.
_ANNOTATIONS_FILE = "annotations.csv"
_GNPS_FEATURE_TABLE_FILE = "gnps_feature_table_reformated.csv"
_GNPS_LIBRARY_FILE = "gnps_merged_results.tsv"
_METADATA_FILE = "metadata.csv"


def _read_table(
    data: bytes, *, name: str, delimiter: str = ","
) -> list[dict[str, Any]]:
    """Parse CSV/TSV bytes into records (one dict per row).

    Inputs are required to be UTF-8 (a leading BOM is tolerated). A file in
    another encoding raises a clear :class:`ValueError` naming it, rather than
    letting a raw ``UnicodeDecodeError`` surface — so the batch's error_message
    tells the caller which file to re-export and why. ``name`` is the file's name
    (used only for that message).

    A duplicate column header is likewise rejected with a clear, file-naming
    :class:`ValueError`. ``csv.DictReader`` would otherwise silently keep only
    the last column of a repeated name (collapsing ``id,…,id`` so the first
    ``id``'s values vanish), turning a malformed export into wrong data rather
    than an error — so the ambiguity is surfaced here in the same spirit as the
    encoding check.

    A **ragged** row — one whose field count does not match the header — is
    rejected the same way. ``csv.DictReader`` would otherwise pad a short row
    with ``None`` values and bucket the surplus cells of a long row under a
    ``None`` key, feeding a half-aligned record to the engine rather than
    failing; a legitimately empty cell is ``""`` (not ``None``), so this never
    trips on blank values.
    """
    try:
        text = data.decode("utf-8-sig")  # tolerate a BOM from exported tables
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"{name} is not valid UTF-8; re-export it as UTF-8."
        ) from exc
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    # fieldnames is None only for an empty file (no header row); an empty table
    # has no columns, so neither the duplicate-header nor the ragged-row guard
    # has anything to check.
    fieldnames = reader.fieldnames
    if fieldnames is not None:
        duplicates = sorted(
            {header for header in fieldnames if fieldnames.count(header) > 1}
        )
        if duplicates:
            raise ValueError(
                f"{name} has duplicate column headers: "
                f"{', '.join(duplicates)}. Re-export it with unique column names."
            )
    rows: list[dict[str, Any]] = []
    for row in reader:
        # DictReader flags a field-count mismatch in the row it builds: a long
        # row collects its surplus cells under a None key (restkey); a short one
        # leaves a None value (restval). Either means the row doesn't line up
        # with the header, so reject it — naming the file and line — rather than
        # passing a misaligned record downstream.
        if None in row or None in row.values():
            raise ValueError(
                f"{name} has a malformed row at line {reader.line_num}: its "
                f"column count does not match the {len(fieldnames or ())} header "
                f"columns. Re-export it so every row has one value per column."
            )
        rows.append(dict(row))
    return rows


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

    A sheet with rows becomes a worksheet titled ``sheet.title`` with
    ``sheet.columns`` as the header row; a cell missing from a record is left
    blank and an extra key is dropped, so each tab's columns are exactly
    ``sheet.columns``.

    A sheet with no rows is written as a completely empty tab — not even the
    header row. An empty result (the abundance processor finding nothing, say)
    should surface as an empty tab a reader can see at a glance has no data,
    rather than a lone header that looks like a one-row table whose body went
    missing.

    ``sheets`` must be non-empty: a workbook needs at least one worksheet, and an
    empty run is a programming error (an empty :data:`DEFAULT_PIPELINE`), so it
    is rejected with a clear :class:`ValueError` rather than openpyxl's opaque
    "At least one sheet must be visible" on save.

    ``openpyxl`` is imported here (not at module load) so importing the pipeline
    never requires it.
    """
    if not sheets:
        raise ValueError(
            "cannot write a workbook with no sheets; the pipeline produced none."
        )

    from openpyxl import Workbook

    workbook = Workbook()
    # A fresh Workbook starts with one empty sheet; remove it so only our tabs,
    # in order, remain (openpyxl offers no "start empty").
    workbook.remove(workbook.active)
    for sheet in sheets:
        worksheet = workbook.create_sheet(title=sheet.title)
        # No rows → a fully empty tab (skip the header too; see the docstring).
        if not sheet.rows:
            continue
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

    Tasks read their input tables through :meth:`read_table`, which downloads and
    parses each file at most once per run (see ``_tables``) — so an input used by
    more than one task (the feature table feeds both today) costs a single fetch
    and parse, not one per task.
    """

    batch_id: str
    storage: BatchStorage
    annotation_processor: AnnotationProcessor
    abundance_processor: AbundanceProcessor
    sheets: list[Sheet] = field(default_factory=list)
    # Per-run cache of parsed inputs, keyed by (filename, delimiter). A run's
    # inputs are immutable while it executes — the batch is already `processing`
    # and clients upload only during `creating` — so caching a file's parsed
    # records across tasks is safe. Excluded from repr: it can hold large tables.
    _tables: dict[tuple[str, str], list[dict[str, Any]]] = field(
        default_factory=dict, repr=False
    )

    def read_table(
        self, filename: str, *, delimiter: str = ","
    ) -> list[dict[str, Any]]:
        """Download and parse one input file, caching the result for the run.

        Returns the file's rows (one dict per row). The first call for a given
        ``(filename, delimiter)`` fetches the bytes from storage and parses them
        (see :func:`_read_table`); later calls — including from another task —
        return the same parsed records without re-downloading or re-parsing.
        """
        key = (filename, delimiter)
        if key not in self._tables:
            self._tables[key] = _read_table(
                self.storage.download(self.batch_id, filename),
                name=filename,
                delimiter=delimiter,
            )
        return self._tables[key]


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
            annotations=ctx.read_table(_ANNOTATIONS_FILE),
            feature_table=ctx.read_table(_GNPS_FEATURE_TABLE_FILE),
            library=ctx.read_table(_GNPS_LIBRARY_FILE, delimiter="\t"),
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
            feature_table=ctx.read_table(_GNPS_FEATURE_TABLE_FILE),
            metadata=ctx.read_table(_METADATA_FILE),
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
