"""Batch processing — the engine pipeline run by ``POST /process``.

Defines the processing pipeline (an ordered sequence of tasks over a shared
context) and the tasks that run :mod:`mf_engine`'s annotation and abundance
processors, each contributing a sheet to the :data:`RESULTS_OUTPUT` workbook.
The route and its background job depend on :func:`run_pipeline` and
:data:`DEFAULT_PIPELINE`, so new tasks extend processing without touching the
HTTP layer.
"""

from __future__ import annotations

from mf_service.processing.pipeline import (
    ABUNDANCES_SHEET,
    ANNOTATIONS_SHEET,
    DEFAULT_PIPELINE,
    RESULTS_OUTPUT,
    AbundanceTask,
    AnnotationTask,
    PipelineContext,
    PipelineTask,
    Sheet,
    run_pipeline,
)

__all__ = [
    "RESULTS_OUTPUT",
    "ANNOTATIONS_SHEET",
    "ABUNDANCES_SHEET",
    "Sheet",
    "DEFAULT_PIPELINE",
    "AnnotationTask",
    "AbundanceTask",
    "PipelineContext",
    "PipelineTask",
    "run_pipeline",
]
