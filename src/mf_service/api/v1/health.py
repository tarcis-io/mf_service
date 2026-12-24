"""The ``/health`` route — a cheap liveness probe.

Returns ``200`` with a fixed body as long as the process is serving. It
deliberately touches no backend (Firestore, Cloud Storage, or the engine), so it
reports whether *this* instance is up and routing requests — not whether its
dependencies are reachable. That is what a Cloud Run / load-balancer liveness
check wants: a transient backend blip should not cause healthy instances to be
recycled.
"""

from __future__ import annotations

from fastapi import APIRouter

from mf_service.schemas import HealthResponse

router = APIRouter(tags=["health"])

# Only the router is public (the app factory includes it); matches the other
# v1 route modules, which each declare __all__ = ["router"].
__all__ = ["router"]


# async (unlike the backend/engine routes): this does no blocking work, so it
# serves straight from the event loop without a threadpool hop — cheap for a
# probe that may be polled often.
@router.get("/health", response_model=HealthResponse, summary="Liveness check")
async def get_health() -> HealthResponse:
    """Report that the service is up (a backend-free liveness probe)."""
    return HealthResponse()
