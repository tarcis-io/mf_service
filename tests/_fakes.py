"""Shared fakes for the mf_engine processing layer.

Both the pipeline tests (``test_processing.py``) and the ``/process`` route tests
(``test_process.py``) run the *real* pipeline against *fake* engine processors,
so neither needs the real ``mf_engine``. The fake processors, the input/result
shapes they use, the fixed tables they emit, the ``sys.modules`` installation of
fake ``mf_engine.processors`` modules, and the input-seeding helper live here so
the two suites share one definition instead of each keeping its own copy.

The fake processors record the input they received (``.received``) so a test can
assert what the task fed them; tests that don't care simply ignore it. The fixed
annotation row carries an extra key the sheet writer must drop, and the abundance
row carries a zero (a real value, written as ``0`` not blank), so the canonical
data exercises those edges for whichever suite uses it.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mf_service.storage import InMemoryBatchStorage

# --- the fixed tables the fake processors emit -------------------------------

#: Columns the fake annotation processor declares (the sheet header). The row
#: below carries an extra key beyond these, which the sheet writer must drop.
ANNOTATION_COLUMNS = ("Feature ID", "compound", "score")
ANNOTATIONS: list[dict[str, Any]] = [
    {"Feature ID": "1", "compound": "caffeine", "score": "0.9", "extra": "x"},
]

#: Abundance output: data-driven sample-type columns (no fixed constant) plus one
#: row per feature. The zero is a real value, written as 0 rather than left blank.
SAMPLE_TYPES = ["blank", "sample"]
ABUNDANCES: list[dict[str, Any]] = [
    {"Feature ID": "1", "blank": 0.0, "sample": 200.0},
]


# --- fake processor input/result shapes --------------------------------------


class FakeResult:
    def __init__(self, annotations: list[dict[str, Any]]) -> None:
        self.annotations = annotations


class FakeAnnotationInput:
    def __init__(
        self,
        annotations: list[dict[str, Any]],
        feature_table: list[dict[str, Any]],
        library: list[dict[str, Any]],
    ) -> None:
        self.annotations = annotations
        self.feature_table = feature_table
        self.library = library


class FakeAnnotationProcessor:
    """Echoes a fixed annotation table and records the input it received."""

    def __init__(self) -> None:
        self.received: FakeAnnotationInput | None = None

    def process(self, annotation_input: FakeAnnotationInput) -> FakeResult:
        self.received = annotation_input
        return FakeResult(ANNOTATIONS)


class BoomAnnotationProcessor:
    """An annotation processor that fails, to drive the pipeline's error path."""

    def process(self, annotation_input: FakeAnnotationInput) -> FakeResult:
        raise RuntimeError("engine exploded")


class FakeAbundanceResult:
    def __init__(
        self, abundances: list[dict[str, Any]], sample_types: list[str]
    ) -> None:
        self.abundances = abundances
        self.sample_types = sample_types


class FakeAbundanceInput:
    # Mirrors the real AbundanceInput signature: feature_table + metadata plus the
    # aggregation knobs the service now sets per-batch (statistic/measure), with the
    # engine's documented defaults so a test can assert what was forwarded.
    # sample_type_field is kept for signature parity but is unused by process_fields
    # (which groups by its `fields` argument instead).
    def __init__(
        self,
        feature_table: list[dict[str, Any]],
        metadata: list[dict[str, Any]],
        statistic: str = "mean",
        measure: str = "area",
        sample_type_field: str = "ATTRIBUTE_Sample_Type",
    ) -> None:
        self.feature_table = feature_table
        self.metadata = metadata
        self.statistic = statistic
        self.measure = measure
        self.sample_type_field = sample_type_field


def candidate_fields(metadata: list[dict[str, Any]]) -> list[str]:
    """Fake of mf_engine's ``candidate_fields``: the groupable metadata columns.

    Mirrors the documented rule — drop the filename column, any unnamed column, and
    any all-blank one — preserving column order.
    """
    if not metadata:
        return []
    out: list[str] = []
    for column in metadata[0]:
        if not column or column.lower() == "filename":
            continue
        if all(not (row.get(column) or "") for row in metadata):
            continue
        out.append(column)
    return out


class FakeAbundanceProcessor:
    """Echoes a fixed abundance table per grouping field, recording its input.

    Records the ``AbundanceInput`` it received (``received``) and the ``fields``
    argument (``received_fields``) so a test can assert what the task forwarded.
    Mirrors the engine's ``process_fields``: it always returns
    ``{field: AbundanceResult}``, and ``fields=None`` auto-selects
    ``ATTRIBUTE_Sample_Type`` when present else every candidate column.
    """

    def __init__(self) -> None:
        self.received: FakeAbundanceInput | None = None
        self.received_fields: list[str] | None = None

    def process_fields(
        self,
        abundance_input: FakeAbundanceInput,
        fields: list[str] | None,
    ) -> dict[str, FakeAbundanceResult]:
        self.received = abundance_input
        self.received_fields = fields
        if fields is not None and len(fields) == 0:
            raise ValueError("fields must not be empty")
        if fields is None:
            columns = candidate_fields(abundance_input.metadata)
            effective = (
                ["ATTRIBUTE_Sample_Type"]
                if "ATTRIBUTE_Sample_Type" in columns
                else columns
            )
        else:
            effective = list(fields)
        # Fresh list copies per result so a test mutating one (e.g. emptying its
        # abundances) can't disturb another field's result.
        return {
            name: FakeAbundanceResult(list(ABUNDANCES), list(SAMPLE_TYPES))
            for name in effective
        }


# --- fake mf_engine.processors modules ---------------------------------------


@contextmanager
def fake_engine_installed() -> Iterator[None]:
    """Install fake ``mf_engine.processors`` modules for the duration of the block.

    Mirrors the real engine's layout so the pipeline's lazy imports resolve:
    ``ANNOTATION_COLUMNS`` on the ``mf_engine.processors`` package, with
    ``AnnotationInput`` / ``AnnotationProcessor`` in the ``annotation`` submodule
    and ``AbundanceInput`` / ``AbundanceProcessor`` in the ``abundance`` submodule.
    Any previously-imported modules under these names are restored on exit.
    """
    annotation = types.ModuleType("mf_engine.processors.annotation")
    annotation.AnnotationInput = FakeAnnotationInput  # type: ignore[attr-defined]
    annotation.AnnotationProcessor = (  # type: ignore[attr-defined]
        FakeAnnotationProcessor
    )
    abundance = types.ModuleType("mf_engine.processors.abundance")
    abundance.AbundanceInput = FakeAbundanceInput  # type: ignore[attr-defined]
    abundance.AbundanceProcessor = (  # type: ignore[attr-defined]
        FakeAbundanceProcessor
    )
    abundance.candidate_fields = candidate_fields  # type: ignore[attr-defined]
    names = (
        "mf_engine",
        "mf_engine.processors",
        "mf_engine.processors.annotation",
        "mf_engine.processors.abundance",
    )
    saved = {name: sys.modules.get(name) for name in names}
    engine = sys.modules.get("mf_engine") or types.ModuleType("mf_engine")
    processors = sys.modules.get("mf_engine.processors") or types.ModuleType(
        "mf_engine.processors"
    )
    processors.ANNOTATION_COLUMNS = ANNOTATION_COLUMNS  # type: ignore[attr-defined]
    processors.annotation = annotation  # type: ignore[attr-defined]
    processors.abundance = abundance  # type: ignore[attr-defined]
    sys.modules["mf_engine"] = engine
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


# --- input seeding -----------------------------------------------------------


def seed_inputs(storage: InMemoryBatchStorage, batch_id: str) -> None:
    """Upload the input files the pipeline reads for ``batch_id``.

    All five required files: the annotation task reads the reformatted GNPS feature
    table, the GNPS library (a TSV, read with a tab delimiter) and the annotations;
    the abundance task reads the full MZmine feature table and the
    filename→sample-type metadata. The contents are shaped so a test can assert the
    parsed records if it wants to (the route tests ignore them and only check the
    pipeline ran).
    """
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
        "mzmine_full_feature_table.csv",  # the abundance task's feature table
        b"feature_id\n1",
        content_type="text/csv",
    )
    storage.upload(
        batch_id,
        "metadata.csv",
        b"filename,ATTRIBUTE_Sample_Type\na.mzML,sample",
        content_type="text/csv",
    )
    storage.upload(
        batch_id,
        "annotations.csv",
        b"feature_id\n1",
        content_type="text/csv",
    )
