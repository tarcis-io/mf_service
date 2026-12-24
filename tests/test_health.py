"""Tests for the /health endpoint."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_health_returns_ok(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_health_needs_no_backend_or_user_header(client: TestClient) -> None:
    # The `client` fixture wires up no repository/storage overrides, so a 200 here
    # confirms the probe builds no Firestore/GCS client and needs no X-User-Id —
    # a cheap liveness check a transient backend blip can't fail.
    assert client.get("/health").status_code == 200


def test_health_route_is_async() -> None:
    # /health does no blocking work, so unlike the backend/engine routes it
    # is async and serves straight from the event loop (no threadpool hop).
    import inspect

    from mf_service.api.v1.health import get_health

    assert inspect.iscoroutinefunction(get_health)
