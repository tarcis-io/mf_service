"""The mf_engine seam — the one place the service reaches into the engine.

Exposes the engine version and the processors the processing pipeline runs (the
annotation and abundance processors). ``mf_engine`` is imported inside the
functions (never at module load), so importing the app does not pull in the
engine or its heavier dependencies until a feature actually needs them.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_engine.processors.abundance import AbundanceProcessor
    from mf_engine.processors.annotation import AnnotationProcessor


@lru_cache
def engine_version() -> str:
    """Return ``mf_engine.__version__``, the engine's reported version.

    Cached (like the processor builders below): the engine version is fixed for
    the life of the process, so it is read once on the first ``GET /version`` and
    reused thereafter rather than re-resolved on every request.
    """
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


@lru_cache
def get_abundance_processor() -> AbundanceProcessor:  # pragma: no cover - real engine
    """Return the process-wide ``AbundanceProcessor``, built once (it's stateless).

    As with :func:`get_annotation_processor`, tests override this via
    ``app.dependency_overrides``, so its body (the real engine build) isn't
    exercised in-suite — hence the ``no cover`` pragma.
    """
    from mf_engine.processors.abundance import AbundanceProcessor

    return AbundanceProcessor()


__all__ = [
    "engine_version",
    "get_annotation_processor",
    "get_abundance_processor",
]
