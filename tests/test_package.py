"""Tests for the package surface and the application factory."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError

import pytest
from fastapi import FastAPI

import mf_service
from mf_service import app, create_app
from mf_service.core import identity
from mf_service.core.identity import (
    DISTRIBUTION,
    VERSION_FALLBACK,
    distribution_identity,
)


def test_public_surface() -> None:
    assert set(mf_service.__all__) == {"app", "create_app", "__version__"}
    assert isinstance(app, FastAPI)
    assert callable(create_app)


def test_version_is_a_string() -> None:
    assert isinstance(mf_service.__version__, str)
    assert mf_service.__version__


def test_create_app_builds_distinct_apps() -> None:
    # The factory returns a fresh instance each call (isolation for tests and
    # alternate entry points), and the module-level `app` is one such instance.
    first = create_app()
    second = create_app()
    assert isinstance(first, FastAPI)
    assert first is not second
    assert isinstance(app, FastAPI)


def test_app_metadata_comes_from_identity() -> None:
    # OpenAPI metadata is sourced from the package identity (single source).
    name, description, version = distribution_identity()
    built = create_app()
    assert built.title == name
    assert built.version == version


def test_identity_falls_back_for_uninstalled_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When the distribution isn't installed, importlib.metadata raises
    # PackageNotFoundError; distribution_identity must swallow it and return the
    # fallback tuple rather than blow up at import. Force that path.
    def raise_not_found(_name: str) -> object:
        raise PackageNotFoundError

    monkeypatch.setattr(identity, "metadata", raise_not_found)
    assert distribution_identity() == (DISTRIBUTION, "", VERSION_FALLBACK)
    assert VERSION_FALLBACK == "0.0.0"


def test_identity_coerces_missing_summary_to_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # importlib.metadata's PackageMetadata yields None (not KeyError) for an
    # absent key, so distribution_identity's `or ""` must coerce a missing Summary
    # to "". A mapping whose "Summary" is None stands in for that metadata.
    fake_meta = {"Name": "mf_service", "Summary": None, "Version": "1.2.3"}
    monkeypatch.setattr(identity, "metadata", lambda _name: fake_meta)
    assert distribution_identity() == ("mf_service", "", "1.2.3")
