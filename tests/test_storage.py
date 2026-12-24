"""Tests for the batch storage backends.

``InMemoryBatchStorage`` is exercised directly. ``GCSBatchStorage`` is driven
against a tiny in-memory fake of the google-cloud-storage client surface it uses
(``bucket``/``blob``/``upload_from_string``/``download_as_bytes`` and
``list_blobs`` + ``blob.delete``), plus a fake ``google.cloud.exceptions.NotFound``
installed for the download path — so the full contract runs without the real
library or a live bucket.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import timedelta
from typing import Any

import pytest

from mf_service.storage import (
    BatchStorage,
    GCSBatchStorage,
    InMemoryBatchStorage,
    ObjectNotFoundError,
    StoredFile,
)

# --- in-memory ---------------------------------------------------------------


def test_in_memory_satisfies_the_protocol() -> None:
    assert isinstance(InMemoryBatchStorage(), BatchStorage)


def test_in_memory_upload_then_read_back() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"hello", content_type="text/csv")
    assert store.files_for("b1") == {"a.csv": b"hello"}


def test_in_memory_upload_overwrites() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"one")
    store.upload("b1", "a.csv", b"two")
    assert store.files_for("b1") == {"a.csv": b"two"}


def test_in_memory_delete_batch_removes_only_that_batch() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"x")
    store.upload("b1", "b.csv", b"y")
    store.upload("b2", "a.csv", b"z")
    store.delete_batch("b1")
    assert store.files_for("b1") == {}
    assert store.files_for("b2") == {"a.csv": b"z"}  # untouched


def test_in_memory_delete_unknown_batch_is_noop() -> None:
    store = InMemoryBatchStorage()
    store.delete_batch("nope")  # must not raise


def test_in_memory_list_files_returns_metadata() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"hello", content_type="text/csv")
    store.upload("b2", "other.csv", b"x")  # another batch, must not appear
    files = store.list_files("b1")
    assert [f.filename for f in files] == ["a.csv"]
    f = files[0]
    assert isinstance(f, StoredFile)
    assert f.size == 5
    assert f.content_type == "text/csv"
    assert f.updated is not None  # upload stamps a write time


def test_in_memory_list_files_defaults_content_type() -> None:
    # An upload with no content_type falls back to octet-stream.
    store = InMemoryBatchStorage()
    store.upload("b1", "a.bin", b"x")
    assert store.list_files("b1")[0].content_type == "application/octet-stream"


def test_in_memory_list_files_empty_for_unknown_batch() -> None:
    assert InMemoryBatchStorage().list_files("nope") == []


def test_in_memory_list_files_sorted_by_filename() -> None:
    # The listing is ordered lexicographically by filename, independent of upload
    # order — a stable, backend-independent guarantee clients can rely on, and the
    # folder may hold files written by another service too.
    store = InMemoryBatchStorage()
    for name in ("c.csv", "a.csv", "b.csv", "massflowai.xlsx"):
        store.upload("b1", name, b"x")
    assert [f.filename for f in store.list_files("b1")] == [
        "a.csv",
        "b.csv",
        "c.csv",
        "massflowai.xlsx",
    ]


def test_in_memory_download_returns_bytes() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"hello")
    assert store.download("b1", "a.csv") == b"hello"


def test_in_memory_download_missing_raises() -> None:
    store = InMemoryBatchStorage()
    with pytest.raises(ObjectNotFoundError):
        store.download("b1", "ghost.csv")


def test_in_memory_signed_upload_url_is_deterministic() -> None:
    # The fake URL encodes the object path so create-endpoint tests can assert on
    # it; it is stable for a given (batch_id, filename).
    store = InMemoryBatchStorage()
    url = store.signed_upload_url("b1", "a.csv")
    assert url == "memory://upload/b1/a.csv"
    assert store.signed_upload_url("b1", "a.csv") == url


def test_in_memory_signed_upload_urls_signs_each_file() -> None:
    # The batch variant returns one URL per filename (the shape the create
    # endpoint consumes), each matching the single-file URL.
    store = InMemoryBatchStorage()
    urls = store.signed_upload_urls("b1", ["a.csv", "b.csv"])
    assert urls == {
        "a.csv": "memory://upload/b1/a.csv",
        "b.csv": "memory://upload/b1/b.csv",
    }


# --- a tiny fake of the GCS surface the repo uses ----------------------------


class _FakeNotFound(Exception):
    """Stand-in for ``google.cloud.exceptions.NotFound``."""


class _Blob:
    def __init__(self, client: _FakeStorageClient, path: str) -> None:
        self._client = client
        self.name = path

    # Metadata the list path reads (populated on upload).
    @property
    def size(self) -> int | None:
        # The real client leaves `size` as None until the blob's metadata is
        # loaded; mirror that for paths marked unsized, so the repo's `size or 0`
        # guard against a missing size can be exercised.
        if self.name in self._client._unsized:
            return None
        data = self._client._store.get(self.name)
        return None if data is None else len(data)

    @property
    def content_type(self) -> str | None:
        return self._client._ctype.get(self.name)

    @property
    def updated(self) -> Any:
        return self._client._updated.get(self.name)

    def upload_from_string(
        self, data: bytes, content_type: str | None = None
    ) -> None:
        self._client._store[self.name] = data
        if content_type is not None:
            self._client._ctype[self.name] = content_type
        self._client._updated[self.name] = "2026-01-15T09:30:05Z"

    def download_as_bytes(self) -> bytes:
        try:
            return self._client._store[self.name]
        except KeyError as exc:
            raise _FakeNotFound(self.name) from exc

    def generate_signed_url(self, **kwargs: Any) -> str:
        # Record the signing kwargs so a test can assert them, and return a
        # deterministic, recognisable URL (the real client returns an opaque
        # signed URL — the repo only passes it through).
        self._client._signed_calls.append({"name": self.name, **kwargs})
        return f"https://signed.example/{self.name}"

    def delete(self) -> None:
        self._client._store.pop(self.name, None)
        self._client._ctype.pop(self.name, None)
        self._client._updated.pop(self.name, None)


class _Bucket:
    def __init__(self, client: _FakeStorageClient, name: str) -> None:
        self._client = client
        self.name = name

    def blob(self, path: str) -> _Blob:
        return _Blob(self._client, path)


class _FakeStorageClient:
    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}
        self._ctype: dict[str, str] = {}
        self._updated: dict[str, Any] = {}
        self._unsized: set[str] = set()  # paths whose blob.size reads as None
        self._signed_calls: list[dict[str, Any]] = []  # generate_signed_url kwargs

    def bucket(self, name: str) -> _Bucket:
        return _Bucket(self, name)

    def batch(self) -> Any:
        # Mirror Client.batch()'s context-manager shape. The real client defers
        # the enclosed mutations and flushes them on exit; the fake applies them
        # immediately (via _Blob.delete), so a no-op context is enough to drive
        # delete_batch's chunked client.batch() path — the end state is identical.
        return nullcontext()

    def list_blobs(self, bucket: _Bucket, prefix: str = "") -> list[_Blob]:
        # The real client accepts a bucket name or a Bucket; the repo passes a
        # Bucket in both call sites, so pin that here — a regression to a bare
        # name string would trip this assert.
        assert isinstance(bucket, _Bucket), "list_blobs expects a Bucket object"
        return [
            _Blob(self, path)
            for path in list(self._store)
            if path.startswith(prefix)
        ]


@pytest.fixture
def fake_gcs_exceptions() -> Iterator[None]:
    """Install a fake ``google.cloud.exceptions`` exposing ``NotFound``.

    The GCS download path imports ``NotFound`` lazily; the real library is not
    installed in tests, so stand one in (restoring any prior modules after).
    """
    module = types.ModuleType("google.cloud.exceptions")
    module.NotFound = _FakeNotFound  # type: ignore[attr-defined]
    google = sys.modules.get("google") or types.ModuleType("google")
    cloud = sys.modules.get("google.cloud") or types.ModuleType("google.cloud")
    saved = {
        name: sys.modules.get(name)
        for name in ("google", "google.cloud", "google.cloud.exceptions")
    }
    sys.modules["google"] = google
    sys.modules["google.cloud"] = cloud
    sys.modules["google.cloud.exceptions"] = module
    try:
        yield
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


@pytest.fixture
def gcs() -> GCSBatchStorage:
    return GCSBatchStorage(_FakeStorageClient(), bucket="batches")


# --- GCS-backed --------------------------------------------------------------


def test_gcs_satisfies_the_protocol(gcs: GCSBatchStorage) -> None:
    assert isinstance(gcs, BatchStorage)


def test_gcs_upload_writes_under_batch_folder(gcs: GCSBatchStorage) -> None:
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    # Stored at <batch id>/<filename>.
    assert gcs._client._store == {"b1/a.csv": b"hello"}  # type: ignore[attr-defined]


def test_gcs_delete_batch_removes_the_whole_folder(
    gcs: GCSBatchStorage,
) -> None:
    gcs.upload("b1", "a.csv", b"x")
    gcs.upload("b1", "b.csv", b"y")
    gcs.upload("b2", "a.csv", b"z")
    gcs.delete_batch("b1")
    store = gcs._client._store  # type: ignore[attr-defined]
    assert store == {"b2/a.csv": b"z"}  # only b1/* removed


def test_gcs_delete_unknown_batch_is_noop(gcs: GCSBatchStorage) -> None:
    gcs.delete_batch("nope")  # nothing to delete, must not raise
    assert gcs._client._store == {}  # type: ignore[attr-defined]


def test_gcs_list_files_strips_prefix_and_carries_metadata(
    gcs: GCSBatchStorage,
) -> None:
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    gcs.upload("b2", "other.csv", b"x")  # another batch, must not appear
    files = gcs.list_files("b1")
    assert [f.filename for f in files] == ["a.csv"]  # <batch id>/ stripped
    assert files[0].size == 5
    assert files[0].content_type == "text/csv"
    assert files[0].updated == "2026-01-15T09:30:05Z"


def test_gcs_list_files_defaults_content_type_when_absent(
    gcs: GCSBatchStorage,
) -> None:
    # A blob with no content_type (the fake leaves it unset when none is passed)
    # falls back to octet-stream — the `blob.content_type or ...` guard.
    gcs.upload("b1", "a.bin", b"x")  # no content_type
    files = gcs.list_files("b1")
    assert files[0].content_type == "application/octet-stream"


def test_gcs_list_files_defaults_size_when_unknown(gcs: GCSBatchStorage) -> None:
    # The real client can report `blob.size` as None (metadata not loaded); the
    # repo guards that with `size or 0`. Mark the blob unsized to exercise it.
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    gcs._client._unsized.add("b1/a.csv")  # type: ignore[attr-defined]
    files = gcs.list_files("b1")
    assert files[0].size == 0


def test_gcs_list_files_empty_for_unknown_batch(gcs: GCSBatchStorage) -> None:
    assert gcs.list_files("nope") == []


def test_gcs_list_files_sorted_by_filename(gcs: GCSBatchStorage) -> None:
    # Ordered lexicographically by filename. Upload out of order (the fake lists
    # in insertion order) so the sort is proven to happen in GCSBatchStorage, not
    # the fake client.
    for name in ("c.csv", "a.csv", "b.csv", "massflowai.xlsx"):
        gcs.upload("b1", name, b"x")
    assert [f.filename for f in gcs.list_files("b1")] == [
        "a.csv",
        "b.csv",
        "c.csv",
        "massflowai.xlsx",
    ]


def test_gcs_download_returns_bytes(gcs: GCSBatchStorage) -> None:
    gcs.upload("b1", "a.csv", b"hello")
    assert gcs.download("b1", "a.csv") == b"hello"


def test_gcs_download_missing_raises_object_not_found(
    gcs: GCSBatchStorage, fake_gcs_exceptions: None
) -> None:
    # The GCS NotFound is translated into the storage-agnostic error the route
    # maps to 404; needs the fake google.cloud.exceptions installed.
    with pytest.raises(ObjectNotFoundError):
        gcs.download("b1", "ghost.csv")


def test_gcs_signed_upload_url_signs_a_v4_put_for_the_object(
    gcs: GCSBatchStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stub the live-ADC credential dance (its own pragma'd method) so signing
    # doesn't touch GCP; the key-file path signs locally with (None, None).
    monkeypatch.setattr(gcs, "_signing_credentials", lambda: (None, None))

    url = gcs.signed_upload_url("b1", "a.csv")

    assert url == "https://signed.example/b1/a.csv"
    # The repo signed a V4 PUT for exactly <batch id>/<filename>, with a
    # positive, finite expiry.
    (call,) = gcs._client._signed_calls  # type: ignore[attr-defined]
    assert call["name"] == "b1/a.csv"
    assert call["version"] == "v4"
    assert call["method"] == "PUT"
    assert isinstance(call["expiration"], timedelta)
    assert call["expiration"] > timedelta(0)


def test_gcs_signed_upload_url_passes_iam_signer_when_present(
    gcs: GCSBatchStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On Cloud Run the credentials have no private key, so signing goes through
    # the IAM API: the service account email + an access token are forwarded to
    # generate_signed_url. Simulate that by having _signing_credentials return a
    # pair, and assert it reaches the signer.
    monkeypatch.setattr(
        gcs, "_signing_credentials", lambda: ("svc@proj.iam", "tok-123")
    )

    gcs.signed_upload_url("b1", "a.csv")

    (call,) = gcs._client._signed_calls  # type: ignore[attr-defined]
    assert call["service_account_email"] == "svc@proj.iam"
    assert call["access_token"] == "tok-123"


def test_gcs_signed_upload_urls_resolves_credentials_once(
    gcs: GCSBatchStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The point of the batch signer: resolve the signing credentials a
    # single time for the whole set of files, not once per file — on Cloud Run
    # each resolution is a live ADC lookup + token refresh.
    calls = {"n": 0}

    def counting_credentials() -> tuple[str | None, str | None]:
        calls["n"] += 1
        return None, None

    monkeypatch.setattr(gcs, "_signing_credentials", counting_credentials)

    urls = gcs.signed_upload_urls("b1", ["a.csv", "b.csv", "c.csv"])

    assert set(urls) == {"a.csv", "b.csv", "c.csv"}
    assert urls["a.csv"] == "https://signed.example/b1/a.csv"
    assert calls["n"] == 1  # resolved once for all three, not three times
    signed_names = {
        c["name"]
        for c in gcs._client._signed_calls  # type: ignore[attr-defined]
    }
    assert signed_names == {"b1/a.csv", "b1/b.csv", "b1/c.csv"}


# --- _signs_locally (pure credential-capability pick) ------------------------
#
# The live-ADC dance in _signing_credentials stays `no cover`, but the one piece
# of real logic in it — whether the credential can sign with a local private key,
# which decides local vs IAM signing — is extracted into _signs_locally so it can
# be unit-tested with fake credential objects (no GCP, no network).


def test_signs_locally_true_for_credentials_with_sign_bytes() -> None:
    # A local service-account key file implements the Signing interface: it has a
    # callable sign_bytes, so it signs the URL locally with its private key.
    from types import SimpleNamespace

    from mf_service.storage.gcs import _signs_locally

    creds = SimpleNamespace(
        sign_bytes=lambda message: b"signature",
        signer_email="svc@proj.iam.gserviceaccount.com",
    )
    assert _signs_locally(creds) is True


def test_signs_locally_false_without_sign_bytes() -> None:
    # Cloud Run / GCE metadata credentials have no private key and no sign_bytes;
    # the helper returns False so the caller refreshes a token and signs via IAM.
    from types import SimpleNamespace

    from mf_service.storage.gcs import _signs_locally

    creds = SimpleNamespace(
        service_account_email="svc@proj.iam.gserviceaccount.com",
        token="ya29.token",
    )  # no sign_bytes attribute
    assert _signs_locally(creds) is False


def test_signs_locally_false_when_sign_bytes_is_not_callable() -> None:
    # Regression guard for the production bug: the Cloud Run credential exposes a
    # service_account_email but cannot sign locally, and must route to IAM. An
    # earlier version keyed off a signer_email attribute instead — which the
    # metadata-server credential does not expose — so it misread that credential
    # as a local signer and let the library raise "you need a private key to sign
    # credentials" from the local-signing path. Keying off a *callable*
    # sign_bytes fixes that; guard that a non-callable sign_bytes attribute is
    # likewise not mistaken for signing ability.
    from types import SimpleNamespace

    from mf_service.storage.gcs import _signs_locally

    creds = SimpleNamespace(
        sign_bytes=None,
        service_account_email="svc@proj.iam.gserviceaccount.com",
    )
    assert _signs_locally(creds) is False
