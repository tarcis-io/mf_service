"""Schema for the ``/health`` endpoint."""

from __future__ import annotations

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """Liveness payload returned by ``GET /health``."""

    status: str = Field(
        default="ok",
        description="Liveness indicator; always 'ok' when the service is up.",
        examples=["ok"],
    )


__all__ = ["HealthResponse"]
