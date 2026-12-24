"""Tests for Settings and the get_settings dependency."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mf_service.core.config import Settings, get_settings
from mf_service.core.identity import distribution_identity


def test_identity_defaults_to_package_metadata() -> None:
    name, description, version = distribution_identity()
    settings = Settings()
    assert settings.name == name
    assert settings.description == description
    assert settings.version == version


def test_explicit_identity_is_preserved() -> None:
    settings = Settings(name="custom", description="custom desc")
    assert settings.name == "custom"
    assert settings.description == "custom desc"


def test_version_is_never_overridable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Even a stray MF_SERVICE_VERSION cannot change the reported version: it is
    # always the metadata value, so the service can't misreport its build.
    monkeypatch.setenv("MF_SERVICE_VERSION", "9.9.9")
    _name, _description, version = distribution_identity()
    assert Settings().version == version


def test_server_defaults() -> None:
    settings = Settings()
    assert settings.host == "0.0.0.0"
    assert settings.port == 8000


def test_firestore_defaults() -> None:
    settings = Settings()
    assert settings.firestore_project is None  # auto-detect from ADC
    assert settings.firestore_database == "(default)"
    assert settings.batches_collection == "batches"


def test_firestore_overrides_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MF_SERVICE_FIRESTORE_PROJECT", "proj-x")
    monkeypatch.setenv("MF_SERVICE_FIRESTORE_DATABASE", "db-x")
    monkeypatch.setenv("MF_SERVICE_BATCHES_COLLECTION", "my_batches")
    settings = Settings()
    assert settings.firestore_project == "proj-x"
    assert settings.firestore_database == "db-x"
    assert settings.batches_collection == "my_batches"


def test_empty_firestore_project_env_is_blank_not_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An explicitly empty MF_SERVICE_FIRESTORE_PROJECT is accepted and read as a
    # blank string. The client builders treat a falsy project as "auto-detect from
    # ADC" (their `if project:` guard), so blank behaves the same as leaving it
    # unset.
    monkeypatch.setenv("MF_SERVICE_FIRESTORE_PROJECT", "")
    settings = Settings()
    assert settings.firestore_project == ""
    assert not settings.firestore_project  # falsy -> auto-detect downstream


def test_storage_defaults() -> None:
    settings = Settings()
    assert settings.storage_bucket == "batches"


def test_storage_overrides_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MF_SERVICE_STORAGE_BUCKET", "my-bucket")
    settings = Settings()
    assert settings.storage_bucket == "my-bucket"


def test_server_overrides_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MF_SERVICE_HOST", "127.0.0.1")
    monkeypatch.setenv("MF_SERVICE_PORT", "9001")
    settings = Settings()
    assert settings.host == "127.0.0.1"
    assert settings.port == 9001


@pytest.mark.parametrize("value", [0, -1, 65536])
def test_port_must_be_in_valid_tcp_range(value: int) -> None:
    # Field(ge=1, le=65535): a misconfigured out-of-range port is rejected at
    # load (consistent with the timeout's lower bound), not deferred to uvicorn.
    with pytest.raises(ValidationError):
        Settings(port=value)


def test_port_range_boundaries_are_allowed() -> None:
    assert Settings(port=1).port == 1
    assert Settings(port=65535).port == 65535


def test_processing_timeout_default() -> None:
    assert Settings().processing_timeout_seconds == 3600


def test_processing_timeout_override_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MF_SERVICE_PROCESSING_TIMEOUT_SECONDS", "1800")
    assert Settings().processing_timeout_seconds == 1800


@pytest.mark.parametrize("value", [0, -1])
def test_processing_timeout_must_be_positive(value: int) -> None:
    # Field(ge=1): a misconfigured non-positive value is rejected at load, so a
    # bad env can't make the sweep time out batches that only just started.
    with pytest.raises(ValidationError):
        Settings(processing_timeout_seconds=value)


def test_get_settings_is_cached() -> None:
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()
    finally:
        get_settings.cache_clear()
