"""The batch processing pipeline — engine work that turns inputs into outputs.

A batch that has reached ``created`` (all input files uploaded) is processed by
a **pipeline**: an ordered sequence of :class:`PipelineTask` steps sharing a
mutable :class:`PipelineContext`. Each task runs one :mod:`mf_engine` processor
over the batch's input tables and contributes a :class:`Sheet` to the context;
:func:`run_pipeline` collects every sheet into a single workbook,
:data:`RESULTS_OUTPUT`. Today two tasks run — :class:`AnnotationTask` (*what*
each feature is) and :class:`AbundanceTask` (*how much* of it there is per sample
group) — keyed on ``Feature ID`` so their sheets line up row-for-row. A task
contributes one or more sheets (annotation one; abundance one per grouping
field). More tasks slot into :data:`DEFAULT_PIPELINE` without touching the route
or the background job.

The pipeline is storage-driven: it reads a batch's input files through the
:class:`~mf_service.storage.BatchStorage`, runs the I/O-free engine over the
parsed records, and records sheets back onto the context. ``mf_engine`` and
``openpyxl`` are imported lazily so importing this module stays cheap.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from mf_service.domain import DEFAULT_MEASURE, DEFAULT_STATISTIC
from mf_service.storage import BatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_engine.processors.abundance import AbundanceProcessor
    from mf_engine.processors.annotation import AnnotationProcessor

#: The processing output: one workbook with a sheet per task. Written under
#: ``<batch id>/<name>`` so it lists and downloads through the same endpoints as
#: the inputs.
RESULTS_OUTPUT = "massflowai.xlsx"

#: The annotations worksheet title. The abundance task instead titles each of its
#: tabs ``"abundances - <field>"`` for the grouping field it used (see
#: :func:`_abundance_sheet_title`), since it can emit several — one per field.
ANNOTATIONS_SHEET = "annotations"

# The input files the pipeline reads, each bound to a constant the tasks and their
# tests share. The two tasks read *different* feature tables: the annotation task
# reads the reformatted GNPS table (it carries the ion-identity-network fields),
# while the abundance task reads the full MZmine export (needed for any measure
# beyond `area` — height/mz/rt/detection_rate/…). So no feature table is shared
# between the tasks; each of the five required files is read by exactly one task.
# Names follow the batch-wide convention: a file exported by an upstream tool keeps
# its mzmine_/gnps_ prefix, while an input the user supplies (annotations,
# metadata) has a plain name.
_ANNOTATIONS_FILE = "annotations.csv"
_GNPS_FEATURE_TABLE_FILE = "gnps_feature_table_reformated.csv"
_GNPS_LIBRARY_FILE = "gnps_merged_results.tsv"
_MZMINE_FEATURE_TABLE_FILE = "mzmine_full_feature_table.csv"
_METADATA_FILE = "metadata.csv"

# Excel's worksheet-name rules that a metadata column used as a grouping field can
# still break once prefixed, so _abundance_sheet_title normalises before titling a
# tab: at most 31 chars (the "abundances - " prefix counts toward the limit) and
# none of the forbidden characters. openpyxl enforces only those two. Excel's own
# edge-apostrophe and reserved-name ("History") rules — applied when the file is
# opened — are neutralised by the prefix itself: a title that begins with
# "abundances - " can neither start with an apostrophe nor equal "History", so only
# a trailing apostrophe (carried in from the field) is left to strip.
_SHEET_TITLE_MAX = 31
_SHEET_TITLE_FORBIDDEN = re.compile(r"[:\\/?*\[\]]")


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
    processors the tasks run. ``statistic``, ``measure`` and ``fields`` are the
    batch's chosen abundance config, read by :class:`AbundanceTask` (per-batch
    rather than module constants); ``fields=None`` lets the engine choose the
    grouping column(s). ``sheets`` collects the worksheets each task produces, in
    run order; :func:`run_pipeline` writes them into one workbook once every task
    has finished, so a failure part-way writes nothing.

    Tasks read their input tables through :meth:`read_table`, which downloads and
    parses each file at most once per run (see ``_tables``). No input is shared
    between the two tasks today, but the cache still guards against a task reading
    the same file twice.
    """

    batch_id: str
    storage: BatchStorage
    annotation_processor: AnnotationProcessor
    abundance_processor: AbundanceProcessor
    # The batch's abundance config, carried per-run (per-batch). Defaulted so a
    # direct constructor call need not pass them; run_pipeline always sets them.
    statistic: str = DEFAULT_STATISTIC
    measure: str = DEFAULT_MEASURE
    fields: tuple[str, ...] | None = None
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


#: The prefix every abundance worksheet title carries: a tab is titled
#: ``"abundances - <field>"`` for its grouping field, not the bare field name, so
#: each reads at a glance as an abundances table and can never collide with the
#: ``annotations`` tab. The prefix counts toward Excel's 31-character limit, so the
#: normalised field gets the ``_SHEET_TITLE_MAX - len(prefix)`` characters left.
_ABUNDANCE_TITLE_PREFIX = "abundances - "


def _abundance_sheet_title(field_name: str, used: set[str]) -> str:
    """An Excel-safe, unique ``"abundances - <field>"`` worksheet title.

    The grouping ``field_name`` is normalised to what Excel's sheet-name rules
    allow (see the constants above) before it is prefixed: forbidden characters
    become ``_``, surrounding whitespace and apostrophes are stripped, and it is
    trimmed to the room the ``"abundances - "`` prefix leaves within the 31-char
    limit — stripped once more after the cut, since truncation can expose a fresh
    trailing apostrophe. The cleaned field is prefixed to read
    ``"abundances - <field>"``; a field that normalises to nothing falls back to
    the bare ``"abundances"`` rather than a dangling ``"abundances - "``.

    The title is then de-duplicated against ``used`` — another field that
    normalises to the same title, which the shared 13-character prefix makes more
    likely — by appending a numeric suffix, trimmed to keep the whole title within
    the limit. The chosen title is added to ``used``.

    The prefix also neutralises two rules the bare field once needed: the title
    always begins with ``a``, so it can neither start with an apostrophe nor equal
    Excel's reserved ``"History"`` sheet name — hence only a *trailing* apostrophe
    is stripped, and the reserved name is not special-cased.
    """
    # Normalise the field into the room the prefix leaves within the 31-char limit.
    # (Local is `cleaned`, not `field`, so it doesn't shadow the dataclasses.field
    # import used by the module's dataclasses.)
    budget = _SHEET_TITLE_MAX - len(_ABUNDANCE_TITLE_PREFIX)
    cleaned = _SHEET_TITLE_FORBIDDEN.sub("_", field_name).strip()
    # Strip edge apostrophes/whitespace, truncate to the budget, then strip again:
    # the cut can expose an apostrophe that was internal, and the title (prefix +
    # cleaned field) must not end with one.
    cleaned = cleaned.strip("'").strip()[:budget].rstrip("'").rstrip()
    base = f"{_ABUNDANCE_TITLE_PREFIX}{cleaned}" if cleaned else "abundances"
    title = base
    suffix = 2
    while title in used:
        tag = f"_{suffix}"
        title = f"{base[: _SHEET_TITLE_MAX - len(tag)]}{tag}"
        suffix += 1
    used.add(title)
    return title


class AbundanceTask:
    """Run the abundance processor over a batch's inputs into abundance sheets.

    Reads the **full MZmine feature table** (needed for any measure beyond
    ``area``) and the sample metadata, then runs the I/O-free ``AbundanceProcessor``
    via :meth:`process_fields`, which collapses the per-sample intensity columns
    into one value per sample group **for each grouping field** and returns
    ``{field: AbundanceResult}``. Each result becomes its own sheet, titled
    ``"abundances - <field>"`` (see :func:`_abundance_sheet_title`). The processor
    keys on ``Feature ID``
    with the same rule as the annotation task, so every abundance sheet lines up
    one-to-one with the annotations sheet. Each sheet's columns are data-driven
    (``Feature ID`` plus the sample groups present), from
    :attr:`AbundanceResult.sample_types`.

    The ``statistic``, ``measure`` and grouping ``fields`` are **per-batch**: they
    come off the :class:`PipelineContext` (the batch's own config), not module
    constants, so a batch is aggregated and grouped however it was created without a
    code change. ``fields=None`` lets the engine choose the grouping column(s) (see
    :class:`~mf_service.domain.Batch`). The engine validates ``measure`` and the
    grouping column(s) and raises a clear error if a value can't be satisfied.
    """

    def run(self, ctx: PipelineContext) -> None:
        from mf_engine.processors.abundance import AbundanceInput

        abundance_input = AbundanceInput(
            feature_table=ctx.read_table(_MZMINE_FEATURE_TABLE_FILE),
            metadata=ctx.read_table(_METADATA_FILE),
            # Carried as plain strings (from the batch's stored/JSON config), but
            # the engine types statistic/measure as Literal unions and validates
            # the value at runtime — so cast past the stricter static type here.
            statistic=cast(Any, ctx.statistic),
            measure=cast(Any, ctx.measure),
        )
        # None → let the engine choose; otherwise a list of the batch's columns.
        fields = None if ctx.fields is None else list(ctx.fields)
        results = ctx.abundance_processor.process_fields(abundance_input, fields)
        # Seed the used-title set with the sheets already produced (the annotations
        # tab) so a field named like an existing tab can't collide with it.
        used = {sheet.title for sheet in ctx.sheets}
        for field_name, result in results.items():
            ctx.sheets.append(
                Sheet(
                    title=_abundance_sheet_title(field_name, used),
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
    statistic: str = DEFAULT_STATISTIC,
    measure: str = DEFAULT_MEASURE,
    fields: tuple[str, ...] | None = None,
    pipeline: tuple[PipelineTask, ...] = DEFAULT_PIPELINE,
) -> dict[str, bytes]:
    """Run every task over ``batch_id`` and return the files produced.

    Tasks run in order against one shared context, each appending one or more
    sheets; the collected sheets are written into one workbook
    (:data:`RESULTS_OUTPUT`) and returned as ``{name: bytes}`` (not uploaded here)
    so the caller controls when it is written — nothing is produced if a task raises
    part-way through.

    ``statistic``, ``measure`` and ``fields`` are the batch's abundance config (see
    :class:`AbundanceTask`); they default to
    :data:`~mf_service.domain.DEFAULT_STATISTIC`,
    :data:`~mf_service.domain.DEFAULT_MEASURE` and ``None`` (engine-chosen grouping)
    so a caller that doesn't set them (a test, say) gets the documented defaults,
    while the ``/process`` route passes the batch's own values.
    """
    ctx = PipelineContext(
        batch_id=batch_id,
        storage=storage,
        annotation_processor=annotation_processor,
        abundance_processor=abundance_processor,
        statistic=statistic,
        measure=measure,
        fields=fields,
    )
    for task in pipeline:
        task.run(ctx)
    return {RESULTS_OUTPUT: _write_workbook(ctx.sheets)}


__all__ = [
    "RESULTS_OUTPUT",
    "ANNOTATIONS_SHEET",
    "Sheet",
    "PipelineContext",
    "PipelineTask",
    "AnnotationTask",
    "AbundanceTask",
    "DEFAULT_PIPELINE",
    "run_pipeline",
]
