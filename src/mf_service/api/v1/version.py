"""The ``/version`` route — service and engine identity.

Reports the service's name/description/version alongside the :mod:`mf_engine`
version it runs against. Both are read from their single sources of truth — the
injected :class:`~mf_service.core.config.Settings` (package metadata) and
:func:`~mf_service.core.engine.engine_version` — rather than restated here, so
the reported build can't drift from the deployed one.
"""

from __future__ import annotations

from fastapi import APIRouter

from mf_service.core.deps import SettingsDep
from mf_service.core.engine import engine_version
from mf_service.schemas import VersionResponse

router = APIRouter(tags=["version"])

# Only the router is public (the app factory includes it); matches the other
# v1 route modules, which each declare __all__ = ["router"].
__all__ = ["router"]


# Stays sync (not async like /health): engine_version() lazily imports mf_engine
# on its first call, a potentially heavy import that would block the event loop
# if awaited — so it belongs in FastAPI's threadpool.
@router.get("/version", response_model=VersionResponse, summary="Version info")
def get_version(settings: SettingsDep) -> VersionResponse:
    """Report the service identity and the mf_engine version in use."""
    return VersionResponse(
        name=settings.name,
        description=settings.description,
        version=settings.version,
        engine_version=engine_version(),
    )
