"""The mf_engine seam — the one place the service reaches into the engine.

Exposes the engine version and the annotation processor the processing pipeline
runs. ``mf_engine`` is imported inside the functions (never at module load), so
importing the app does not pull in the engine or its heavier dependencies until
a feature actually needs them.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_engine.processors.annotation import AnnotationProcessor


def engine_version() -> str:
    """Return ``mf_engine.__version__``, the engine's reported version."""
    # Imported inside the function so importing the app does not pull in the
    # engine until its version is actually requested.
    import mf_engine

    return mf_engine.__version__


@lru_cache
def get_annotation_processor() -> AnnotationProcessor:  # pragma: no cover - real engine
    """Return the process-wide ``AnnotationProcessor``, built once (it's stateless).

    Tests override this via ``app.dependency_overrides``, so its body (the real
    engine build) isn't exercised in-suite — hence the ``no cover`` pragma.
    """
    from mf_engine.processors.annotation import AnnotationProcessor

    return AnnotationProcessor()


__all__ = ["engine_version", "get_annotation_processor"]
