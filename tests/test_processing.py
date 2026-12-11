"""Tests for the processing pipeline.

The tasks import their engine pieces lazily: ``ANNOTATION_COLUMNS`` from the
``mf_engine.processors`` package and ``AnnotationInput`` /
``AnnotationProcessor`` from ``mf_engine.processors.annotation``, plus
``AbundanceInput`` / ``AbundanceProcessor`` from
``mf_engine.processors.abundance``. The shared ``fake_engine`` fixture (in
``conftest.py``) installs minimal stand-ins for all of them — fake processors
that echo fixed tables, defined in :mod:`_fakes` and shared with the ``/process``
route tests. The produced ``results.xlsx`` is read back with ``openpyxl`` (a real
dependency) to assert its tabs.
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
    run_pipeline,
)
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


def test_run_pipeline_rejects_non_utf8_input(fake_engine: None) -> None:
    # A non-UTF-8 input file fails with a clear ValueError naming the file,
    # rather than a raw UnicodeDecodeError. 0xFF is not valid UTF-8.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    storage.upload("b1", "mzmine_annotations.csv", b"\xff\xfe bad bytes")

    with pytest.raises(ValueError, match="mzmine_annotations.csv"):
        _run(storage)


def test_run_pipeline_tolerates_utf8_bom(fake_engine: None) -> None:
    # A leading UTF-8 BOM (common from spreadsheet exports) is stripped, not
    # treated as part of the first column name.
    storage = InMemoryBatchStorage()
    _seed_inputs(storage, "b1")
    storage.upload("b1", "mzmine_annotations.csv", b"\xef\xbb\xbffeature_id\n1")

    _run(storage)  # must not raise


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
