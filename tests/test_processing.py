"""Tests for the processing pipeline.

The tasks import their engine pieces lazily: ``ANNOTATION_COLUMNS`` from the
``mf_engine.processors`` package and ``AnnotationInput`` /
``AnnotationProcessor`` from ``mf_engine.processors.annotation``, plus
``AbundanceInput`` / ``AbundanceProcessor`` from
``mf_engine.processors.abundance``. The ``fake_engine`` fixture installs minimal
stand-ins for all of them (fake processors that echo fixed tables), so the
pipeline runs end to end without the real engine. The produced ``results.xlsx``
is read back with ``openpyxl`` (a real dependency) to assert its tabs.
"""

from __future__ import annotations

import io
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest
from openpyxl import load_workbook

from mf_service.processing import (
    ABUNDANCES_SHEET,
    ANNOTATIONS_SHEET,
    RESULTS_OUTPUT,
    AbundanceTask,
    AnnotationTask,
    run_pipeline,
)
from mf_service.storage import InMemoryBatchStorage

# The fake annotation processor's fixed output: the columns it declares and the
# row it returns (with an extra key the sheet writer must drop).
_ANN_COLUMNS = ("Feature ID", "compound", "score")
_FAKE_ANNOTATIONS = [
    {"Feature ID": "1", "compound": "caffeine", "score": "0.9", "extra": "x"},
]

# The fake abundance processor's fixed output: data-driven sample-type columns
# (no fixed constant) plus one row per feature.
_FAKE_SAMPLE_TYPES = ["blank", "sample"]
_FAKE_ABUNDANCES = [
    {"Feature ID": "1", "blank": 0.0, "sample": 200.0},
]


class _FakeResult:
    def __init__(self, annotations: list[dict[str, Any]]) -> None:
        self.annotations = annotations


class _FakeAnnotationInput:
    def __init__(
        self,
        annotations: list[dict[str, Any]],
        feature_table: list[dict[str, Any]],
        library: list[dict[str, Any]],
    ) -> None:
        self.annotations = annotations
        self.feature_table = feature_table
        self.library = library


class _FakeAnnotationProcessor:
    """Echoes a fixed annotation table and records the input it received."""

    def __init__(self) -> None:
        self.received: _FakeAnnotationInput | None = None

    def process(self, annotation_input: _FakeAnnotationInput) -> _FakeResult:
        self.received = annotation_input
        return _FakeResult(_FAKE_ANNOTATIONS)


class _FakeAbundanceResult:
    def __init__(
        self, abundances: list[dict[str, Any]], sample_types: list[str]
    ) -> None:
        self.abundances = abundances
        self.sample_types = sample_types


class _FakeAbundanceInput:
    def __init__(
        self,
        feature_table: list[dict[str, Any]],
        metadata: list[dict[str, Any]],
    ) -> None:
        self.feature_table = feature_table
        self.metadata = metadata


class _FakeAbundanceProcessor:
    """Echoes a fixed abundance table and records the input it received."""

    def __init__(self) -> None:
        self.received: _FakeAbundanceInput | None = None

    def process(self, abundance_input: _FakeAbundanceInput) -> _FakeAbundanceResult:
        self.received = abundance_input
        return _FakeAbundanceResult(_FAKE_ABUNDANCES, _FAKE_SAMPLE_TYPES)


@pytest.fixture
def fake_engine() -> Iterator[None]:
    """Install fake ``mf_engine.processors`` modules for the test.

    Mirrors the real engine's layout: ``ANNOTATION_COLUMNS`` on the
    ``mf_engine.processors`` package, with ``AnnotationInput`` /
    ``AnnotationProcessor`` in the ``annotation`` submodule and ``AbundanceInput``
    / ``AbundanceProcessor`` in the ``abundance`` submodule.
    """
    annotation = types.ModuleType("mf_engine.processors.annotation")
    annotation.AnnotationInput = _FakeAnnotationInput  # type: ignore[attr-defined]
    annotation.AnnotationProcessor = (  # type: ignore[attr-defined]
        _FakeAnnotationProcessor
    )
    abundance = types.ModuleType("mf_engine.processors.abundance")
    abundance.AbundanceInput = _FakeAbundanceInput  # type: ignore[attr-defined]
    abundance.AbundanceProcessor = (  # type: ignore[attr-defined]
        _FakeAbundanceProcessor
    )
    names = (
        "mf_engine",
        "mf_engine.processors",
        "mf_engine.processors.annotation",
        "mf_engine.processors.abundance",
    )
    saved = {name: sys.modules.get(name) for name in names}
    mf_engine = sys.modules.get("mf_engine") or types.ModuleType("mf_engine")
    processors = sys.modules.get("mf_engine.processors") or types.ModuleType(
        "mf_engine.processors"
    )
    processors.ANNOTATION_COLUMNS = _ANN_COLUMNS  # type: ignore[attr-defined]
    processors.annotation = annotation  # type: ignore[attr-defined]
    processors.abundance = abundance  # type: ignore[attr-defined]
    sys.modules["mf_engine"] = mf_engine
    sys.modules["mf_engine.processors"] = processors
    sys.modules["mf_engine.processors.annotation"] = annotation
    sys.modules["mf_engine.processors.abundance"] = abundance
    try:
        yield
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _seed_inputs(storage: InMemoryBatchStorage, batch_id: str) -> None:
    """Upload the input files the two tasks read."""
    storage.upload(
        batch_id, "mzmine_annotations.csv", b"feature_id\n1", content_type="text/csv"
    )
    storage.upload(
        batch_id,
        "gnps_feature_table_reformated.csv",
        b"feature_id\n1",
        content_type="text/csv",
    )
    storage.upload(
        batch_id,
        "gnps_merged_results.tsv",
        b"feature_id\tx\n1\ty",  # TSV, read with a tab delimiter
        content_type="text/tab-separated-values",
    )
    storage.upload(
        batch_id,
        "mzmine_metadata.csv",
        b"filename,ATTRIBUTE_Sample_Type\na.mzML,sample",
        content_type="text/csv",
    )


def _run(storage: InMemoryBatchStorage, batch_id: str = "b1") -> dict[str, bytes]:
    return run_pipeline(
        batch_id,
        storage,
        _FakeAnnotationProcessor(),
        _FakeAbundanceProcessor(),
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
    processor = _FakeAbundanceProcessor()

    run_pipeline("b1", storage, _FakeAnnotationProcessor(), processor)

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
    processor = _FakeAnnotationProcessor()
    run_pipeline("b1", storage, processor, _FakeAbundanceProcessor())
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
        annotation_processor=_FakeAnnotationProcessor(),
        abundance_processor=_FakeAbundanceProcessor(),
    )
    AnnotationTask().run(ctx)
    assert [s.title for s in ctx.sheets] == [ANNOTATIONS_SHEET]
    AbundanceTask().run(ctx)
    assert [s.title for s in ctx.sheets] == [ANNOTATIONS_SHEET, ABUNDANCES_SHEET]
