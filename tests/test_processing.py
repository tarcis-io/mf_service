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
    ABUNDANCES_SHEET,
    ANNOTATIONS_SHEET,
    RESULTS_OUTPUT,
    AbundanceTask,
    AnnotationTask,
    Sheet,
    run_pipeline,
)
from mf_service.processing.pipeline import _read_table, _write_workbook
from mf_service.storage import InMemoryBatchStorage

_seed_inputs = seed_inputs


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


def test_run_pipeline_produces_single_results_workbook(fake_engine: None) -> None:
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    outputs = _run(storage)

    # The pipeline returns exactly one file: the results workbook (it does not
    # upload it).
    assert set(outputs) == {RESULTS_OUTPUT}
    assert RESULTS_OUTPUT.endswith(".xlsx")


def test_results_workbook_has_annotations_and_abundances_tabs(
    fake_engine: None,
) -> None:
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    data = _run(storage)[RESULTS_OUTPUT]

    workbook = load_workbook(io.BytesIO(data))
    # Both tabs, in pipeline (run) order: annotations first, then abundances.
    assert workbook.sheetnames == [ANNOTATIONS_SHEET, ABUNDANCES_SHEET]


def test_annotations_tab_uses_annotation_columns_and_drops_extras(
    fake_engine: None,
) -> None:
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    rows = _sheet_rows(_run(storage)[RESULTS_OUTPUT], ANNOTATIONS_SHEET)

    # Header is exactly ANNOTATION_COLUMNS (the record's extra key is dropped).
    assert rows[0] == list(_ANN_COLUMNS)
    assert rows[1] == ["1", "caffeine", "0.9"]


def test_abundances_tab_header_is_feature_id_plus_sample_types(
    fake_engine: None,
) -> None:
    # The abundance columns are data-driven: "Feature ID" followed by the sample
    # types the processor reported (not a fixed constant).
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    rows = _sheet_rows(_run(storage)[RESULTS_OUTPUT], ABUNDANCES_SHEET)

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


def test_shared_input_is_downloaded_once_per_run(fake_engine: None) -> None:
    # The annotation and abundance tasks both read the feature table. The
    # context caches a parsed table by (filename, delimiter), so that shared
    # input is fetched and parsed exactly once across the whole run — the
    # optimisation read_table documents — not once per task.
    storage = _CountingStorage()
    _seed_inputs(storage, "b1")

    run_pipeline(
        "b1", storage, FakeAnnotationProcessor(), FakeAbundanceProcessor()
    )

    # Read by both tasks, yet downloaded once.
    assert storage.downloads.count("gnps_feature_table_reformated.csv") == 1
    # Every other input is read by a single task, so once each too — i.e. the
    # cache de-duplicates the shared read without dropping any distinct one.
    assert sorted(storage.downloads) == [
        "annotations.csv",
        "gnps_feature_table_reformated.csv",
        "gnps_merged_results.tsv",
        "metadata.csv",
    ]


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
        [Sheet(title=ABUNDANCES_SHEET, columns=["Feature ID"], rows=[])]
    )

    workbook = load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == [ABUNDANCES_SHEET]
    worksheet = workbook[ABUNDANCES_SHEET]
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
            Sheet(title=ABUNDANCES_SHEET, columns=["Feature ID"], rows=[]),
        ]
    )

    assert _sheet_rows(data, ANNOTATIONS_SHEET) == [
        ["Feature ID", "compound"],
        ["1", "caffeine"],
    ]
    assert _sheet_rows(data, ABUNDANCES_SHEET) == []


def test_pipeline_empty_abundances_result_writes_empty_tab(
    fake_engine: None,
) -> None:
    # End to end: when the abundance processor reports no rows, the abundances tab
    # in the produced workbook is completely empty (not a lone "Feature ID"
    # header) — the scenario an empty processing result must produce.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")

    class _EmptyAbundanceProcessor(FakeAbundanceProcessor):
        def process(self, abundance_input: Any) -> Any:
            result = super().process(abundance_input)
            result.abundances = []
            return result

    data = run_pipeline(
        "b1",
        storage,
        FakeAnnotationProcessor(),
        _EmptyAbundanceProcessor(),
    )[RESULTS_OUTPUT]

    # The tab is still present, but holds nothing — no header row.
    workbook = load_workbook(io.BytesIO(data))
    assert ABUNDANCES_SHEET in workbook.sheetnames
    assert _sheet_rows(data, ABUNDANCES_SHEET) == []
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
    assert [s.title for s in ctx.sheets] == [ANNOTATIONS_SHEET, ABUNDANCES_SHEET]
