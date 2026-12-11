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
    def __init__(
        self,
        feature_table: list[dict[str, Any]],
        metadata: list[dict[str, Any]],
    ) -> None:
        self.feature_table = feature_table
        self.metadata = metadata


class FakeAbundanceProcessor:
    """Echoes a fixed abundance table and records the input it received."""

    def __init__(self) -> None:
        self.received: FakeAbundanceInput | None = None

    def process(
        self, abundance_input: FakeAbundanceInput
    ) -> FakeAbundanceResult:
        self.received = abundance_input
        return FakeAbundanceResult(ABUNDANCES, SAMPLE_TYPES)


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
    """Upload the input files the two tasks read for ``batch_id``.

    The library is a TSV (read with a tab delimiter) and the metadata is the
    filename→sample-type table; the contents are shaped so a test can assert the
    parsed records if it wants to (the route tests ignore them and only check the
    pipeline ran).
    """
    storage.upload(
        batch_id,
        "mzmine_annotations.csv",
        b"feature_id\n1",
        content_type="text/csv",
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
