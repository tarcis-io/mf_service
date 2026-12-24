"""Tests for the processing pipeline.

The tasks import their engine pieces lazily: ``ANNOTATION_COLUMNS`` from the
``mf_engine.processors`` package and ``AnnotationInput`` /
``AnnotationProcessor`` from ``mf_engine.processors.annotation``, plus
``AbundanceInput`` / ``AbundanceProcessor`` from
``mf_engine.processors.abundance``. The shared ``fake_engine`` fixture (in
``conftest.py``) installs minimal stand-ins for all of them — fake processors
that echo fixed tables, defined in :mod:`_fakes` and shared with the ``/process``
route tests. The produced ``massflowai.xlsx`` is read back with ``openpyxl`` (a
real dependency) to assert its tabs.
"""

from __future__ import annotations

import io
from typing import Any

import pytest
from openpyxl import load_workbook

from _fakes import (
    ANNOTATION_COLUMNS as _ANN_COLUMNS,
)
from _fakes import (
    SAMPLE_TYPES as _FAKE_SAMPLE_TYPES,
)
from _fakes import (
    FakeAbundanceProcessor,
    FakeAnnotationProcessor,
    seed_inputs,
)
from mf_service.processing import (
    ANNOTATIONS_SHEET,
    RESULTS_OUTPUT,
    AbundanceTask,
    AnnotationTask,
    Sheet,
    run_pipeline,
)
from mf_service.processing.pipeline import (
    _abundance_sheet_title,
    _read_table,
    _write_workbook,
)
from mf_service.storage import InMemoryBatchStorage

_seed_inputs = seed_inputs

# With the seeded metadata (which carries ATTRIBUTE_Sample_Type) and the default
# fields=None, the abundance task emits one tab, titled "abundances - <field>" for
# that auto-selected grouping column. The "abundances - " prefix eats into Excel's
# 31-char limit, so the 21-char "ATTRIBUTE_Sample_Type" is truncated to
# "ATTRIBUTE_Sample_T" (the title lands at exactly 31 characters).
_DEFAULT_ABUNDANCE_TAB = "abundances - ATTRIBUTE_Sample_T"


def _run(storage: InMemoryBatchStorage, batch_id: str = "b1") -> dict[str, bytes]:
    return run_pipeline(
        batch_id,
        storage,
        FakeAnnotationProcessor(),
        FakeAbundanceProcessor(),
    )


def _sheet_rows(data: bytes, title: str) -> list[list[Any]]:
    """Return the rows (list of cell lists) of one worksheet in ``data``."""
    workbook = load_workbook(io.BytesIO(data))
    return [list(row) for row in workbook[title].iter_rows(values_only=True)]


# --- _abundance_sheet_title (unit) -------------------------------------------
#
# Driven directly to pin the per-field sheet-title rules the seeded pipeline runs
# (distinct, short field names) never reach. Every title is prefixed
# "abundances - <field>"; the rules cover sanitising Excel-forbidden characters,
# truncating to the 31-char limit (the prefix counts), the empty-field fallback,
# and de-duplicating collisions (including trimming to keep the suffix within 31).


def test_abundance_sheet_title_sanitises_and_truncates() -> None:
    used: set[str] = set()
    # Each title is prefixed "abundances - "; Excel-forbidden characters
    # (: \ / ? * [ ]) in the field are replaced with underscores.
    assert _abundance_sheet_title("a/b:c*d", used) == "abundances - a_b_c_d"
    # An over-long name is truncated to Excel's 31-character limit, prefix included.
    long_name = "ATTRIBUTE_" + "x" * 40
    title = _abundance_sheet_title(long_name, used)
    assert len(title) == 31
    assert title == ("abundances - " + long_name)[:31]


def test_abundance_sheet_title_falls_back_when_empty() -> None:
    # A field that sanitises/strips to nothing falls back to the bare "abundances"
    # — never a dangling "abundances - " — rather than an empty title Excel rejects.
    assert _abundance_sheet_title("   ", set()) == "abundances"


def test_abundance_sheet_title_deduplicates_against_used() -> None:
    # A title already taken (another field that normalises to the same prefixed
    # title) gets a numeric suffix; each chosen title is recorded so the next
    # collision bumps again.
    used = {"abundances - ATTRIBUTE_Genus"}
    assert (
        _abundance_sheet_title("ATTRIBUTE_Genus", used)
        == "abundances - ATTRIBUTE_Genus_2"
    )
    assert (
        _abundance_sheet_title("ATTRIBUTE_Genus", used)
        == "abundances - ATTRIBUTE_Genus_3"
    )


def test_abundance_sheet_title_dedup_keeps_within_limit() -> None:
    # When the prefixed title is already at the 31-char limit, the suffix displaces
    # trailing characters so the de-duplicated title still fits. An 18-char field
    # fills the budget the "abundances - " prefix leaves, landing at exactly 31.
    taken = "abundances - " + "x" * 18
    assert len(taken) == 31
    title = _abundance_sheet_title("x" * 18, {taken})
    assert len(title) == 31
    assert title.endswith("_2")


def test_abundance_sheet_title_strips_edge_apostrophes() -> None:
    # Excel rejects a sheet name that ends with an apostrophe (openpyxl doesn't
    # enforce that, so the file would only fail on open). The field is stripped of
    # edge apostrophes before prefixing — a leading one is cosmetic now the title
    # starts with "abundances", but a trailing one would otherwise end the whole
    # title. A field left empty after stripping falls back.
    assert _abundance_sheet_title("'quoted'", set()) == "abundances - quoted"
    assert _abundance_sheet_title("ends'", set()) == "abundances - ends"
    assert _abundance_sheet_title("'starts", set()) == "abundances - starts"
    assert _abundance_sheet_title("'", set()) == "abundances"  # nothing left


def test_abundance_sheet_title_strips_apostrophe_exposed_by_truncation() -> None:
    # Truncating the field to the room the prefix leaves can land right after an
    # internal apostrophe, exposing it at the title's end; it must still be stripped
    # so the title is Excel-valid. 17 x's + "'tail" cuts to 17 x's + "'", then the
    # apostrophe is stripped back to 17 x's.
    title = _abundance_sheet_title("x" * 17 + "'tail", set())
    assert title == "abundances - " + "x" * 17
    assert not title.endswith("'")


def test_abundance_sheet_title_prefix_makes_reserved_history_safe() -> None:
    # "History" is reserved by Excel only as a *whole* sheet name. The
    # "abundances - " prefix means an abundance tab can never be named exactly
    # "History", so the field is used verbatim — no nudging needed (the old helper
    # appended an underscore; the prefix makes that unnecessary).
    assert _abundance_sheet_title("History", set()) == "abundances - History"
    assert _abundance_sheet_title("history", set()) == "abundances - history"
    assert (
        _abundance_sheet_title("History Of Samples", set())
        == "abundances - History Of Samples"
    )


def test_run_pipeline_produces_single_results_workbook(fake_engine: None) -> None:
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    outputs = _run(storage)

    # The pipeline returns exactly one file: the results workbook (it does not
    # upload it).
    assert set(outputs) == {RESULTS_OUTPUT}
    assert RESULTS_OUTPUT.endswith(".xlsx")


def test_results_workbook_has_annotations_and_abundance_tabs(
    fake_engine: None,
) -> None:
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    data = _run(storage)[RESULTS_OUTPUT]

    workbook = load_workbook(io.BytesIO(data))
    # Annotations first, then one abundance tab per grouping field — here the
    # single auto-selected column, since the seeded metadata has it.
    assert workbook.sheetnames == [ANNOTATIONS_SHEET, _DEFAULT_ABUNDANCE_TAB]


def test_annotations_tab_uses_annotation_columns_and_drops_extras(
    fake_engine: None,
) -> None:
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    rows = _sheet_rows(_run(storage)[RESULTS_OUTPUT], ANNOTATIONS_SHEET)

    # Header is exactly ANNOTATION_COLUMNS (the record's extra key is dropped).
    assert rows[0] == list(_ANN_COLUMNS)
    assert rows[1] == ["1", "caffeine", "0.9"]


def test_abundance_tab_header_is_feature_id_plus_sample_types(
    fake_engine: None,
) -> None:
    # The abundance columns are data-driven: "Feature ID" followed by the sample
    # types the processor reported (not a fixed constant).
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    rows = _sheet_rows(_run(storage)[RESULTS_OUTPUT], _DEFAULT_ABUNDANCE_TAB)

    assert rows[0] == ["Feature ID", *_FAKE_SAMPLE_TYPES]
    # A zero abundance is a real value and is written as 0, not left blank.
    assert rows[1] == ["1", 0.0, 200.0]


def test_abundance_task_reads_feature_table_and_metadata(fake_engine: None) -> None:
    # The abundance task feeds the processor the feature table and the sample
    # metadata (parsed to records), not the annotation inputs.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    processor = FakeAbundanceProcessor()

    run_pipeline("b1", storage, FakeAnnotationProcessor(), processor)

    assert processor.received is not None
    assert processor.received.feature_table == [{"feature_id": "1"}]
    assert processor.received.metadata == [
        {"filename": "a.mzML", "ATTRIBUTE_Sample_Type": "sample"}
    ]


def test_abundance_task_defaults_statistic_measure_and_fields(
    fake_engine: None,
) -> None:
    # With nothing passed to run_pipeline, the abundance step gets the documented
    # defaults: statistic "mean", measure "area", and fields=None (engine chooses
    # the grouping column(s)).
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    processor = FakeAbundanceProcessor()

    run_pipeline("b1", storage, FakeAnnotationProcessor(), processor)

    assert processor.received is not None
    assert processor.received.statistic == "mean"
    assert processor.received.measure == "area"
    assert processor.received_fields is None


def test_abundance_task_forwards_statistic_measure_and_fields(
    fake_engine: None,
) -> None:
    # The per-batch config reaches the engine: non-default values passed to
    # run_pipeline are what the abundance processor receives, and the run produces
    # one abundance tab per requested field (in order). This is the thread the
    # /process route relies on to honour each batch's own config.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    processor = FakeAbundanceProcessor()

    data = run_pipeline(
        "b1",
        storage,
        FakeAnnotationProcessor(),
        processor,
        statistic="sum",
        measure="height",
        fields=("ATTRIBUTE_Genus", "ATTRIBUTE_Specie"),
    )[RESULTS_OUTPUT]

    assert processor.received is not None
    assert processor.received.statistic == "sum"
    assert processor.received.measure == "height"
    assert processor.received_fields == ["ATTRIBUTE_Genus", "ATTRIBUTE_Specie"]
    # One tab per field, in the order requested, after the annotations tab — each
    # titled "abundances - <field>".
    workbook = load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == [
        ANNOTATIONS_SHEET,
        "abundances - ATTRIBUTE_Genus",
        "abundances - ATTRIBUTE_Specie",
    ]


def test_pipeline_dedupes_colliding_abundance_tab_titles(fake_engine: None) -> None:
    # Two *distinct* grouping fields whose titles collide after normalisation
    # (they share the first 18 chars — the room the "abundances - " prefix leaves
    # within Excel's 31-char limit) must still get distinct tabs: the second is
    # suffixed. Exercises the dedup through the whole pipeline, not just the
    # _abundance_sheet_title unit.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    data = run_pipeline(
        "b1",
        storage,
        FakeAnnotationProcessor(),
        FakeAbundanceProcessor(),
        fields=("X" * 18 + "aaa", "X" * 18 + "bbb"),
    )[RESULTS_OUTPUT]

    first = "abundances - " + "X" * 18  # 31 chars: both fields truncate to this
    second = "abundances - " + "X" * 16 + "_2"  # deduped, still 31 chars
    workbook = load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == [ANNOTATIONS_SHEET, first, second]


def test_run_pipeline_reads_library_as_tsv(fake_engine: None) -> None:
    # The library input is tab-separated; confirm the annotation task parsed it
    # with a tab delimiter (one record with the expected columns), not as CSV.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    processor = FakeAnnotationProcessor()
    run_pipeline("b1", storage, processor, FakeAbundanceProcessor())
    assert processor.received is not None
    assert processor.received.library == [{"feature_id": "1", "x": "y"}]


# --- per-run table cache (PipelineContext.read_table) ------------------------


class _CountingStorage(InMemoryBatchStorage):
    """Records every download so a test can assert the per-run parse cache."""

    def __init__(self) -> None:
        super().__init__()
        self.downloads: list[str] = []

    def download(self, batch_id: str, filename: str) -> bytes:
        self.downloads.append(filename)
        return super().download(batch_id, filename)


def test_each_input_is_downloaded_once_per_run(fake_engine: None) -> None:
    # The pipeline reads all five inputs, each by exactly one task — no input is
    # shared between the tasks now that abundance reads the full MZmine table — so
    # each is downloaded exactly once: nothing fetched twice, nothing dropped.
    storage = _CountingStorage()
    _seed_inputs(storage, "b1")

    run_pipeline(
        "b1", storage, FakeAnnotationProcessor(), FakeAbundanceProcessor()
    )

    assert sorted(storage.downloads) == [
        "annotations.csv",
        "gnps_feature_table_reformated.csv",
        "gnps_merged_results.tsv",
        "metadata.csv",
        "mzmine_full_feature_table.csv",
    ]


def test_read_table_caches_repeated_reads_within_a_run(fake_engine: None) -> None:
    # The context caches a parsed table by (filename, delimiter), so reading the
    # same input twice in one run fetches and parses it once — the optimisation
    # read_table documents, which guards a future task that re-reads a file.
    from mf_service.processing import PipelineContext

    storage = _CountingStorage()
    _seed_inputs(storage, "b1")
    ctx = PipelineContext(
        batch_id="b1",
        storage=storage,
        annotation_processor=FakeAnnotationProcessor(),
        abundance_processor=FakeAbundanceProcessor(),
    )

    first = ctx.read_table("metadata.csv")
    second = ctx.read_table("metadata.csv")

    assert first == second
    assert storage.downloads.count("metadata.csv") == 1


def test_run_pipeline_rejects_non_utf8_input(fake_engine: None) -> None:
    # A non-UTF-8 input file fails with a clear ValueError naming the file,
    # rather than a raw UnicodeDecodeError. 0xFF is not valid UTF-8.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    storage.upload("b1", "annotations.csv", b"\xff\xfe bad bytes")

    with pytest.raises(ValueError, match="annotations.csv"):
        _run(storage)


def test_run_pipeline_tolerates_utf8_bom(fake_engine: None) -> None:
    # A leading UTF-8 BOM (common from spreadsheet exports) is stripped, not
    # treated as part of the first column name.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    storage.upload("b1", "annotations.csv", b"\xef\xbb\xbffeature_id\n1")

    _run(storage)  # must not raise


def test_run_pipeline_rejects_duplicate_headers(fake_engine: None) -> None:
    # A duplicate column header would make csv.DictReader silently keep only the
    # last column of that name (dropping the earlier one's values). The reader
    # rejects it with a clear ValueError naming the file and the repeated column,
    # rather than producing wrong data.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    storage.upload(
        "b1", "annotations.csv", b"feature_id,score,feature_id\n1,0.9,2"
    )

    with pytest.raises(ValueError, match="annotations.csv") as exc:
        _run(storage)
    # The message names the offending column so the caller knows what to fix.
    assert "feature_id" in str(exc.value)
    assert "duplicate" in str(exc.value).lower()


# --- empty tabs (_write_workbook) --------------------------------------------
#
# A task whose processor produced no rows must write a *completely* empty tab —
# not even the header row — so an empty result reads at a glance as "no data"
# rather than a lone header that looks like a table whose body went missing.


def test_write_workbook_with_no_sheets_raises_clearly() -> None:
    # A workbook needs at least one worksheet. Zero sheets is a programming error
    # (an empty pipeline), and must fail with a clear message rather than
    # openpyxl's opaque "At least one sheet must be visible" on save.
    with pytest.raises(ValueError, match="no sheets"):
        _write_workbook([])


def test_run_pipeline_with_empty_pipeline_raises() -> None:
    # Guards the same edge end to end: an empty pipeline produces no sheets, so
    # run_pipeline surfaces the clear error. No engine or inputs are needed —
    # with no tasks, nothing is read and no processor is touched.
    with pytest.raises(ValueError, match="no sheets"):
        run_pipeline(
            "b1",
            InMemoryBatchStorage(),
            FakeAnnotationProcessor(),
            FakeAbundanceProcessor(),
            pipeline=(),
        )


def test_empty_sheet_writes_a_completely_empty_tab() -> None:
    # No rows → the tab exists (so the schema's tabs are all present) but holds
    # nothing at all: no header, A1 is blank.
    data = _write_workbook(
        [Sheet(title="abundances", columns=["Feature ID"], rows=[])]
    )

    workbook = load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == ["abundances"]
    worksheet = workbook["abundances"]
    assert list(worksheet.iter_rows(values_only=True)) == []
    assert worksheet["A1"].value is None


def test_populated_sheet_still_writes_header_then_rows() -> None:
    # The empty-tab rule must not touch sheets that do have rows: the header row
    # comes first, then one row per record.
    data = _write_workbook(
        [
            Sheet(
                title=ANNOTATIONS_SHEET,
                columns=["Feature ID", "compound"],
                rows=[{"Feature ID": "1", "compound": "caffeine"}],
            )
        ]
    )

    assert _sheet_rows(data, ANNOTATIONS_SHEET) == [
        ["Feature ID", "compound"],
        ["1", "caffeine"],
    ]


def test_empty_and_populated_tabs_coexist_in_one_workbook() -> None:
    # Mixed workbook: an empty tab stays completely empty while a populated tab in
    # the same book keeps its header and rows — one task finding nothing does not
    # disturb another's output.
    data = _write_workbook(
        [
            Sheet(
                title=ANNOTATIONS_SHEET,
                columns=["Feature ID", "compound"],
                rows=[{"Feature ID": "1", "compound": "caffeine"}],
            ),
            Sheet(title="abundances", columns=["Feature ID"], rows=[]),
        ]
    )

    assert _sheet_rows(data, ANNOTATIONS_SHEET) == [
        ["Feature ID", "compound"],
        ["1", "caffeine"],
    ]
    assert _sheet_rows(data, "abundances") == []


def test_pipeline_empty_abundance_result_writes_empty_tab(
    fake_engine: None,
) -> None:
    # End to end: when the abundance processor reports no rows for a field, that
    # field's tab in the produced workbook is completely empty (not a lone
    # "Feature ID" header) — the scenario an empty processing result must produce.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    class _EmptyAbundanceProcessor(FakeAbundanceProcessor):
        def process_fields(
            self, abundance_input: Any, fields: Any
        ) -> dict[str, Any]:
            results = super().process_fields(abundance_input, fields)
            for result in results.values():
                result.abundances = []
            return results

    data = run_pipeline(
        "b1",
        storage,
        FakeAnnotationProcessor(),
        _EmptyAbundanceProcessor(),
    )[RESULTS_OUTPUT]

    # The tab is still present, but holds nothing — no header row.
    workbook = load_workbook(io.BytesIO(data))
    assert _DEFAULT_ABUNDANCE_TAB in workbook.sheetnames
    assert _sheet_rows(data, _DEFAULT_ABUNDANCE_TAB) == []
    # The other task's tab is unaffected.
    assert _sheet_rows(data, ANNOTATIONS_SHEET)[0] == list(_ANN_COLUMNS)


# --- _read_table (unit) ------------------------------------------------------
#
# Driven directly (not through the pipeline) to pin the table parser's own
# behaviour and reach the edges the seeded pipeline inputs never produce — an
# empty file (no header row) and the two duplicate reports being deduplicated
# and sorted.


def test_read_table_parses_rows() -> None:
    rows = _read_table(b"a,b\n1,2\n3,4", name="t.csv")
    assert rows == [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]


def test_read_table_empty_file_is_empty_not_an_error() -> None:
    # An empty file has no header row (DictReader.fieldnames is None), so there is
    # nothing to collapse: it reads as no rows rather than tripping the
    # duplicate-header guard.
    assert _read_table(b"", name="t.csv") == []


def test_read_table_tab_delimited() -> None:
    rows = _read_table(b"a\tb\n1\t2", name="t.tsv", delimiter="\t")
    assert rows == [{"a": "1", "b": "2"}]


def test_read_table_reports_each_duplicated_header_once_sorted() -> None:
    # Several repeats of several columns collapse to one sorted mention per
    # offending name (not one per extra occurrence).
    with pytest.raises(ValueError, match="duplicate column headers") as exc:
        _read_table(b"z,a,z,a,a\n1,2,3,4,5", name="t.csv")
    assert "a, z" in str(exc.value)


def test_read_table_rejects_row_with_too_many_fields() -> None:
    # A row with more cells than the header would have DictReader bucket the
    # surplus under a None key and hand the engine a half-aligned record; it is
    # rejected instead, with a clear message naming the file and the line.
    with pytest.raises(ValueError, match="malformed row") as exc:
        _read_table(b"a,b\n1,2,3", name="t.csv")
    message = str(exc.value)
    assert "t.csv" in message
    assert "line 2" in message  # the offending data row, not the header


def test_read_table_rejects_row_with_too_few_fields() -> None:
    # A short row would have DictReader pad the missing column with None; it is
    # rejected the same way, so a truncated export can't pass silently.
    with pytest.raises(ValueError, match="malformed row"):
        _read_table(b"a,b\n1", name="t.csv")


def test_read_table_allows_legitimately_empty_cells() -> None:
    # An empty cell (trailing/opening delimiter) is a real value — "" — not a
    # missing field, so the ragged-row guard must NOT trip on it: the row still
    # has one value per column.
    rows = _read_table(b"a,b\n1,\n,2", name="t.csv")
    assert rows == [{"a": "1", "b": ""}, {"a": "", "b": "2"}]


def test_read_table_respects_quoted_fields_containing_the_delimiter() -> None:
    # A quoted field may legitimately contain the delimiter; csv treats "a,b" as
    # one value, so the row still lines up with the two-column header and the
    # ragged-row guard does not trip on the embedded comma.
    rows = _read_table(b'x,y\n"a,b",c', name="t.csv")
    assert rows == [{"x": "a,b", "y": "c"}]


def test_read_table_reports_the_line_of_a_later_malformed_row() -> None:
    # The reported line tracks the actual offending row, so a malformation deep
    # in a file points the caller at the right place (not always line 2).
    with pytest.raises(ValueError, match="line 4") as exc:
        _read_table(b"a,b\n1,2\n3,4\n5,6,7", name="t.csv")
    assert "malformed row" in str(exc.value)


def test_annotation_task_is_a_pipeline_task(fake_engine: None) -> None:
    # Each task reads/writes only through the context; a direct run over a seeded
    # context appends its sheet to it.
    from mf_service.processing import PipelineContext

    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    ctx = PipelineContext(
        batch_id="b1",
        storage=storage,
        annotation_processor=FakeAnnotationProcessor(),
        abundance_processor=FakeAbundanceProcessor(),
    )
    AnnotationTask().run(ctx)
    assert [s.title for s in ctx.sheets] == [ANNOTATIONS_SHEET]
    AbundanceTask().run(ctx)
    assert [s.title for s in ctx.sheets] == [
        ANNOTATIONS_SHEET,
        _DEFAULT_ABUNDANCE_TAB,
    ]
