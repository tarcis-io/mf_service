"""Tests for the mf_engine version seam."""

from __future__ import annotations

import mf_engine

from mf_service.core.engine import engine_version


def test_engine_version_matches_mf_engine() -> None:
    # The seam returns mf_engine's own __version__ — the engine's single source
    # of truth — rather than anything the service defines itself.
    assert engine_version() == mf_engine.__version__


def test_engine_version_is_cached() -> None:
    # Cached (lru_cache) so the engine version is resolved once per process and
    # reused, matching the processor builders in the same seam.
    engine_version.cache_clear()
    try:
        first = engine_version()
        assert engine_version() == first
        assert engine_version.cache_info().hits >= 1
    finally:
        engine_version.cache_clear()
