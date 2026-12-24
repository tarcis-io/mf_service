"""Tests for the /batches CRUD routes.

These exercise the full HTTP surface against an isolated in-memory repository and
file store (the ``batch_client`` fixture), including user scoping via the
X-User-Id header, the JSON create + signed-URL response, the
``/complete`` confirmation step, and the 404/409/422 mappings.

Uploads no longer flow through the service — the client PUTs each file straight
to object storage via the signed URLs that create returns — so tests that need a
batch's files present seed the in-memory store directly (``_seed_files``) the way
a real client's direct uploads would.
"""

from __future__ import annotations

import inspect
import io
import zipfile
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import mf_service.api.v1.batches as batches_module
from conftest import USER, auth
from mf_service.domain import REQUIRED_BATCH_FILES, Batch, BatchStatus
from mf_service.repository import InMemoryBatchRepository
from mf_service.schemas import BatchResponse
from mf_service.storage import InMemoryBatchStorage, ObjectNotFoundError

BATCH_FIELDS = {
    "id",
    "user_id",
    "name",
    "statistic",
    "measure",
    "fields",
    "created",
    "updated",
    "status",
    "error_message",
}


def test_response_model_fields_match_the_domain_entity() -> None:
    # BatchResponse is populated from a Batch via from_attributes, so the two
    # must carry the same fields: a field added to one but not the other would
    # silently vanish from the API. This guards that pairing (and BATCH_FIELDS).
    import dataclasses

    domain_fields = {f.name for f in dataclasses.fields(Batch)}
    assert set(BatchResponse.model_fields) == domain_fields == BATCH_FIELDS


def _create(
    client: TestClient, name: str = "b1", user: str = USER
) -> dict:
    """POST a batch (JSON name) and return the created batch dict.

    The 201 body is ``{"batch": ..., "upload_urls": ...}``; this returns the
    inner batch (status 'creating') for the common case. Tests that assert on the
    URLs read the full body themselves.
    """
    resp = client.post("/batches", json={"name": name}, headers=auth(user))
    assert resp.status_code == 201, resp.text
    batch: dict = resp.json()["batch"]
    return batch


def _seed_files(
    storage: InMemoryBatchStorage, batch_id: str, **overrides: bytes
) -> dict[str, bytes]:
    """Write the required files straight into the store, as a client's uploads would.

    Each file defaults to a tiny unique CSV/TSV payload; pass ``overrides`` keyed
    by filename to replace a part's bytes. Returns ``{filename: bytes}`` so
    download assertions can check exact bytes.
    """
    written: dict[str, bytes] = {}
    for filename in REQUIRED_BATCH_FILES:
        ctype = (
            "text/tab-separated-values"
            if filename.endswith(".tsv")
            else "text/csv"
        )
        data = overrides.get(filename, f"col\n{filename}".encode())
        storage.upload(batch_id, filename, data, content_type=ctype)
        written[filename] = data
    return written


# --- create ------------------------------------------------------------------


def test_create_returns_201_with_batch_and_upload_urls(
    batch_client: TestClient,
) -> None:
    resp = batch_client.post("/batches", json={"name": "b1"}, headers=auth())
    assert resp.status_code == 201
    body = resp.json()
    assert set(body) == {"batch", "upload_urls"}
    assert set(body["batch"]) == BATCH_FIELDS


def test_create_returns_creating_and_stores_nothing(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
    batch_storage: InMemoryBatchStorage,
) -> None:
    # Create persists the batch as 'creating' and hands back upload URLs, but the
    # service itself writes no files — the client uploads them directly to storage
    # afterwards, then calls /complete.
    body = _create(batch_client, "b1")
    assert body["status"] == BatchStatus.CREATING.value

    stored_batch = batch_repo.get(USER, body["id"])
    assert stored_batch.status is BatchStatus.CREATING
    assert batch_storage.files_for(body["id"]) == {}


def test_create_returns_a_url_for_every_required_file(
    batch_client: TestClient,
) -> None:
    body = batch_client.post(
        "/batches", json={"name": "b1"}, headers=auth()
    ).json()
    urls = body["upload_urls"]
    # One URL per required file, and each is a non-empty string.
    assert set(urls) == set(REQUIRED_BATCH_FILES)
    assert all(isinstance(u, str) and u for u in urls.values())


def test_create_assigns_server_managed_fields(batch_client: TestClient) -> None:
    body = _create(batch_client, "b1")
    assert body["name"] == "b1"
    assert body["user_id"] == USER
    assert body["id"]  # server-generated UUID
    assert body["status"] == BatchStatus.CREATING.value
    assert body["error_message"] is None
    # A fresh batch has updated == created.
    assert body["updated"] == body["created"]


def test_create_defaults_abundance_config_when_omitted(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
) -> None:
    # Omitting the abundance config falls back to the documented defaults (and no
    # explicit grouping fields), both in the response and on the persisted batch —
    # so existing clients that send only a name keep working unchanged.
    from mf_service.domain import DEFAULT_MEASURE, DEFAULT_STATISTIC

    body = _create(batch_client, "b1")
    assert body["statistic"] == DEFAULT_STATISTIC
    assert body["measure"] == DEFAULT_MEASURE
    assert body["fields"] is None
    stored = batch_repo.get(USER, body["id"])
    assert stored.statistic == DEFAULT_STATISTIC
    assert stored.measure == DEFAULT_MEASURE
    assert stored.fields is None


def test_create_accepts_custom_abundance_config(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
) -> None:
    # Per-batch statistic/measure/fields are accepted, echoed, and persisted (fields
    # stored on the entity as a tuple) — the whole point of per-batch config: a
    # batch is aggregated and grouped however it was created.
    resp = batch_client.post(
        "/batches",
        json={
            "name": "b1",
            "statistic": "sum",
            "measure": "height",
            "fields": ["ATTRIBUTE_Specie", "ATTRIBUTE_Genus"],
        },
        headers=auth(),
    )
    assert resp.status_code == 201
    batch = resp.json()["batch"]
    assert batch["statistic"] == "sum"
    assert batch["measure"] == "height"
    assert batch["fields"] == ["ATTRIBUTE_Specie", "ATTRIBUTE_Genus"]
    stored = batch_repo.get(USER, batch["id"])
    assert stored.fields == ("ATTRIBUTE_Specie", "ATTRIBUTE_Genus")


def test_create_rejects_unknown_statistic(batch_client: TestClient) -> None:
    # statistic is a Literal of the engine's known set, so an unknown value is a
    # 422 at the API boundary rather than surfacing only at processing time.
    resp = batch_client.post(
        "/batches",
        json={"name": "b1", "statistic": "average"},
        headers=auth(),
    )
    assert resp.status_code == 422


def test_statistic_name_pins_the_accepted_set() -> None:
    # Drift guard: StatisticName is a manual mirror of the engine's
    # statistics. Pin the set so adding/removing one is a deliberate edit here
    # (and a nudge to re-check it against the engine), not an accident.
    from typing import get_args

    from mf_service.schemas.batch import StatisticName

    assert set(get_args(StatisticName)) == {
        "mean",
        "sum",
        "max",
        "min",
        "median",
        "count",
    }


def test_create_rejects_blank_measure(batch_client: TestClient) -> None:
    # measure is a free string but must be non-empty; an all-blank value trims to
    # empty and fails min_length -> 422.
    resp = batch_client.post(
        "/batches",
        json={"name": "b1", "measure": "   "},
        headers=auth(),
    )
    assert resp.status_code == 422


def test_create_measure_at_max_length_is_allowed(batch_client: TestClient) -> None:
    # measure is capped at 255 (like name); the boundary value is accepted.
    resp = batch_client.post(
        "/batches", json={"name": "b1", "measure": "m" * 255}, headers=auth()
    )
    assert resp.status_code == 201


def test_create_measure_too_long_is_422(batch_client: TestClient) -> None:
    # One past the cap is rejected at the boundary.
    resp = batch_client.post(
        "/batches", json={"name": "b1", "measure": "m" * 256}, headers=auth()
    )
    assert resp.status_code == 422


def test_create_rejects_empty_or_blank_fields(batch_client: TestClient) -> None:
    # An explicit empty fields list (which the engine treats as an error) and a
    # list with a blank entry are both rejected up front with a 422, rather than
    # reaching the engine at processing time.
    empty = batch_client.post(
        "/batches", json={"name": "b1", "fields": []}, headers=auth()
    )
    assert empty.status_code == 422
    blank_entry = batch_client.post(
        "/batches", json={"name": "b2", "fields": ["   "]}, headers=auth()
    )
    assert blank_entry.status_code == 422


def test_create_duplicate_name_is_409(batch_client: TestClient) -> None:
    _create(batch_client, "dup")
    resp = batch_client.post("/batches", json={"name": "dup"}, headers=auth())
    assert resp.status_code == 409
    assert resp.json()["detail"]  # a non-empty message (copy not pinned here)


def test_create_same_name_different_users_both_succeed(
    batch_client: TestClient,
) -> None:
    _create(batch_client, "same", user="user-a")
    resp = batch_client.post(
        "/batches", json={"name": "same"}, headers=auth("user-b")
    )
    assert resp.status_code == 201


def test_create_without_user_header_is_422(batch_client: TestClient) -> None:
    resp = batch_client.post("/batches", json={"name": "b1"})
    assert resp.status_code == 422


def test_create_with_blank_user_header_is_422(batch_client: TestClient) -> None:
    resp = batch_client.post(
        "/batches", json={"name": "b1"}, headers={"X-User-Id": "   "}
    )
    assert resp.status_code == 422


def test_create_with_whitespace_name_is_422(batch_client: TestClient) -> None:
    # Whitespace is stripped first (str_strip_whitespace), so an all-blank name
    # trims to empty and fails min_length -> 422.
    resp = batch_client.post(
        "/batches", json={"name": "   "}, headers=auth()
    )
    assert resp.status_code == 422


def test_create_without_name_is_422(batch_client: TestClient) -> None:
    resp = batch_client.post("/batches", json={}, headers=auth())
    assert resp.status_code == 422


def test_create_with_empty_name_is_422(batch_client: TestClient) -> None:
    resp = batch_client.post("/batches", json={"name": ""}, headers=auth())
    assert resp.status_code == 422


def test_create_name_at_max_length_is_allowed(batch_client: TestClient) -> None:
    resp = batch_client.post(
        "/batches", json={"name": "x" * 255}, headers=auth()
    )
    assert resp.status_code == 201


def test_create_name_too_long_is_422(batch_client: TestClient) -> None:
    resp = batch_client.post(
        "/batches", json={"name": "x" * 256}, headers=auth()
    )
    assert resp.status_code == 422


def test_create_with_unknown_field_is_422(batch_client: TestClient) -> None:
    # extra="forbid" on the create body: an attempt to set a server-managed field
    # (e.g. status) is rejected rather than ignored.
    resp = batch_client.post(
        "/batches",
        json={"name": "b1", "status": "created"},
        headers=auth(),
    )
    assert resp.status_code == 422


def test_create_response_field_types(batch_client: TestClient) -> None:
    # The wire format: timestamps are ISO strings, status is a string, and an
    # unset error_message is null — guards against a field silently changing type.
    body = _create(batch_client, "b1")
    assert isinstance(body["id"], str)
    assert isinstance(body["created"], str)
    assert isinstance(body["updated"], str)
    datetime.fromisoformat(body["created"])  # parseable ISO-8601
    datetime.fromisoformat(body["updated"])
    assert body["status"] == "creating"
    assert body["error_message"] is None


def test_create_and_batch_routes_are_sync() -> None:
    # The routes are plain `def` (run in FastAPI's threadpool), not `async def`:
    # a real backend/engine call here is blocking and must not stall the loop.
    for fn in (
        batches_module.create_batch,
        batches_module.complete_batch,
        batches_module.list_batches,
        batches_module.get_batch,
        batches_module.update_batch,
        batches_module.delete_batch,
    ):
        assert not inspect.iscoroutinefunction(fn)


# --- complete (confirm uploads) ----------------------------------------------


def test_complete_marks_batch_created(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
    batch_storage: InMemoryBatchStorage,
) -> None:
    # All required files uploaded (seeded directly, as the client's PUTs would):
    # /complete flips the batch to 'created' and returns it.
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.post(
        f"/batches/{created['id']}/complete", headers=auth()
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == BatchStatus.CREATED.value
    assert batch_repo.get(USER, created["id"]).status is BatchStatus.CREATED


def test_complete_with_no_files_is_409(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.post(
        f"/batches/{created['id']}/complete", headers=auth()
    )
    assert resp.status_code == 409
    # The message names what is still missing.
    assert "missing" in resp.json()["detail"].lower()


def test_complete_with_partial_upload_is_409(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # Only some required files present → not ready, so 409 (and the batch stays
    # 'creating', not flipped).
    created = _create(batch_client, "b1")
    batch_storage.upload(created["id"], REQUIRED_BATCH_FILES[0], b"x")
    resp = batch_client.post(
        f"/batches/{created['id']}/complete", headers=auth()
    )
    assert resp.status_code == 409


def test_complete_is_idempotent_guard_second_call_is_409(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # Once confirmed, the batch is no longer 'creating', so a second /complete is
    # a 409 (BatchNotConfirmableError) rather than re-stamping it.
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    assert (
        batch_client.post(
            f"/batches/{created['id']}/complete", headers=auth()
        ).status_code
        == 200
    )
    second = batch_client.post(
        f"/batches/{created['id']}/complete", headers=auth()
    )
    assert second.status_code == 409


def test_complete_non_creating_missing_file_is_not_confirmable_409(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
    batch_storage: InMemoryBatchStorage,
) -> None:
    # A batch no longer 'creating' can't be confirmed whatever its files. Even
    # with a required file missing, the 409 must attribute the cause to the status
    # ('not confirmable'), not the upload ('missing') — status is checked first.
    created = _create(batch_client, "b1")
    # Drive it out of 'creating' (as a worker would) and seed only a partial upload.
    batch_repo.update_status(created["id"], BatchStatus.PROCESSED)
    batch_storage.upload(created["id"], REQUIRED_BATCH_FILES[0], b"x")
    resp = batch_client.post(
        f"/batches/{created['id']}/complete", headers=auth()
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"].lower()
    assert "not confirmable" in detail
    assert "missing" not in detail


def test_complete_missing_batch_is_404(batch_client: TestClient) -> None:
    resp = batch_client.post("/batches/missing/complete", headers=auth())
    assert resp.status_code == 404


def test_complete_other_users_batch_is_404(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    created = _create(batch_client, "b1", user="user-a")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.post(
        f"/batches/{created['id']}/complete", headers=auth("user-b")
    )
    assert resp.status_code == 404


def test_complete_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    assert (
        batch_client.post(f"/batches/{created['id']}/complete").status_code
        == 422
    )


# --- list --------------------------------------------------------------------


def test_list_empty(batch_client: TestClient) -> None:
    resp = batch_client.get("/batches", headers=auth())
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_returns_newest_first(batch_client: TestClient) -> None:
    _create(batch_client, "first")
    _create(batch_client, "second")
    _create(batch_client, "third")
    names = [b["name"] for b in batch_client.get("/batches", headers=auth()).json()]
    assert names == ["third", "second", "first"]


def test_list_is_scoped_to_the_caller(batch_client: TestClient) -> None:
    _create(batch_client, "mine", user="user-a")
    _create(batch_client, "theirs", user="user-b")
    a = batch_client.get("/batches", headers=auth("user-a")).json()
    assert [b["name"] for b in a] == ["mine"]


def test_list_without_user_header_is_422(batch_client: TestClient) -> None:
    assert batch_client.get("/batches").status_code == 422


def test_list_respects_limit_and_offset(batch_client: TestClient) -> None:
    # The list endpoint is paginated: ?limit= caps the page and ?offset=
    # skips the newest, over the newest-first order.
    for name in ("first", "second", "third"):
        _create(batch_client, name)
    # Newest first: third, second, first.
    page1 = batch_client.get("/batches?limit=2", headers=auth()).json()
    assert [b["name"] for b in page1] == ["third", "second"]
    page2 = batch_client.get("/batches?limit=2&offset=2", headers=auth()).json()
    assert [b["name"] for b in page2] == ["first"]


def test_list_rejects_invalid_pagination(batch_client: TestClient) -> None:
    # limit must be within 1..max and offset >= 0 (Query bounds), so a
    # zero/negative or over-max value is a 422 rather than an unbounded page.
    assert batch_client.get("/batches?limit=0", headers=auth()).status_code == 422
    assert (
        batch_client.get("/batches?limit=501", headers=auth()).status_code == 422
    )
    assert (
        batch_client.get("/batches?offset=-1", headers=auth()).status_code == 422
    )


# --- get ---------------------------------------------------------------------


def test_get_returns_the_batch(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.get(f"/batches/{created['id']}", headers=auth())
    assert resp.status_code == 200
    assert resp.json()["id"] == created["id"]


def test_get_missing_is_404(batch_client: TestClient) -> None:
    resp = batch_client.get("/batches/missing", headers=auth())
    assert resp.status_code == 404
    assert resp.json()["detail"]  # a non-empty message (copy not pinned here)


def test_get_other_users_batch_is_404(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1", user="user-a")
    resp = batch_client.get(f"/batches/{created['id']}", headers=auth("user-b"))
    assert resp.status_code == 404


def test_get_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    assert batch_client.get(f"/batches/{created['id']}").status_code == 422


# --- list files --------------------------------------------------------------


def test_list_files_returns_all_uploaded(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # With all files uploaded (seeded directly), the listing returns one entry per
    # file, with metadata.
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.get(f"/batches/{created['id']}/files", headers=auth())
    assert resp.status_code == 200
    body = resp.json()
    assert {f["filename"] for f in body} == set(REQUIRED_BATCH_FILES)
    one = body[0]
    assert set(one) == {"filename", "size", "content_type", "updated"}
    assert isinstance(one["size"], int)


def test_list_files_empty_before_any_upload(batch_client: TestClient) -> None:
    # A freshly created batch has no files yet (uploads happen after create), so
    # the listing is empty rather than a 404.
    created = _create(batch_client, "b1")
    resp = batch_client.get(f"/batches/{created['id']}/files", headers=auth())
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_files_missing_batch_is_404(batch_client: TestClient) -> None:
    resp = batch_client.get("/batches/missing/files", headers=auth())
    assert resp.status_code == 404


def test_list_files_other_users_batch_is_404(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1", user="user-a")
    resp = batch_client.get(
        f"/batches/{created['id']}/files", headers=auth("user-b")
    )
    assert resp.status_code == 404


def test_list_files_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    assert batch_client.get(f"/batches/{created['id']}/files").status_code == 422


# --- download a file ---------------------------------------------------------


def test_download_file_returns_bytes_and_disposition(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.get(
        f"/batches/{created['id']}/files/metadata.csv", headers=auth()
    )
    assert resp.status_code == 200
    # The body is the exact bytes _seed_files uploaded for that part.
    assert resp.content == b"col\nmetadata.csv"
    assert resp.headers["content-type"] == "application/octet-stream"
    disp = resp.headers["content-disposition"]
    assert "attachment" in disp
    assert "metadata.csv" in disp


# --- Content-Disposition construction (unit) ---------------------------------


def test_content_disposition_ascii_name() -> None:
    # A plain ASCII name appears verbatim in both the legacy filename and the
    # RFC 5987 filename* (percent-encoded).
    disp = batches_module._content_disposition("report.csv")
    assert disp == "attachment; filename=\"report.csv\"; filename*=UTF-8''report.csv"


def test_content_disposition_strips_quotes_and_control_chars() -> None:
    # A double-quote / backslash can't leak into the quoted legacy form (it would
    # break out of it); filename* still carries the full, percent-encoded name.
    disp = batches_module._content_disposition('a"b\\c.csv')
    assert 'filename="abc.csv"' in disp
    assert "filename*=UTF-8''a%22b%5Cc.csv" in disp


def test_content_disposition_strips_actual_control_chars() -> None:
    # A real control character (CR, LF, tab, DEL) is non-printable, so the
    # isprintable() filter drops it from the quoted legacy filename — it can't
    # inject a header break — while filename* still carries the full name
    # (control chars percent-encoded, e.g. LF -> %0A, DEL -> %7F).
    disp = batches_module._content_disposition("a\r\n\tb\x7f.csv")
    assert 'filename="ab.csv"' in disp
    # None of the raw control chars survive anywhere in the header.
    for raw in ("\r", "\n", "\t", "\x7f"):
        assert raw not in disp
    assert "filename*=UTF-8''a%0D%0A%09b%7F.csv" in disp


def test_content_disposition_all_non_ascii_name_falls_back_to_download() -> None:
    # A name with NO ASCII characters strips to empty; the legacy filename must
    # not become filename="" — it falls back to "download", while filename* still
    # carries the real name. (Use a name with no ASCII, not even an extension.)
    disp = batches_module._content_disposition("数据")
    assert 'filename="download"' in disp
    assert "filename=\"\"" not in disp
    # The real name survives in filename* (percent-encoded UTF-8).
    assert "filename*=UTF-8''" in disp
    assert "%" in disp.split("filename*=UTF-8''", 1)[1]


def test_content_disposition_keeps_semicolon_and_spaces_in_quoted_form() -> None:
    # A ';' and spaces are printable ASCII (not quotes/backslashes/control
    # chars), so they are deliberately kept verbatim inside the quoted legacy
    # filename — RFC 6266 tolerates them there, inside the quoted-string — while
    # filename* percent-encodes them (';' -> %3B, ' ' -> %20). This pins that the
    # stripping targets only header-breaking characters, not every punctuation
    # mark, so a legitimate name like "a; b.csv" is preserved rather than mangled.
    disp = batches_module._content_disposition("a; b.csv")
    assert 'filename="a; b.csv"' in disp
    assert "filename*=UTF-8''a%3B%20b.csv" in disp


def test_download_missing_file_is_404(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # Batch exists (and is owned), but the named file was never uploaded.
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.get(
        f"/batches/{created['id']}/files/nope.csv", headers=auth()
    )
    assert resp.status_code == 404


def test_download_missing_batch_is_404(batch_client: TestClient) -> None:
    resp = batch_client.get(
        "/batches/missing/files/metadata.csv", headers=auth()
    )
    assert resp.status_code == 404


def test_download_other_users_batch_is_404(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    created = _create(batch_client, "b1", user="user-a")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.get(
        f"/batches/{created['id']}/files/metadata.csv",
        headers=auth("user-b"),
    )
    assert resp.status_code == 404


def test_download_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.get(
        f"/batches/{created['id']}/files/metadata.csv"
    )
    assert resp.status_code == 422


# --- download archive (all files as a zip) -----------------------------------


def test_archive_returns_zip_of_all_files(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.get(
        f"/batches/{created['id']}/files/archive", headers=auth()
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    # The download is named after the batch, not its id.
    disp = resp.headers["content-disposition"]
    assert 'filename="b1.zip"' in disp
    assert created["id"] not in disp
    # The body is a valid zip containing exactly the required files, each with
    # the bytes _seed_files uploaded.
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    assert set(archive.namelist()) == set(REQUIRED_BATCH_FILES)
    assert archive.read("metadata.csv") == b"col\nmetadata.csv"


def test_archive_filename_uses_batch_name_with_spaces(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # A realistic name with spaces is carried through: the legacy filename keeps
    # it (quotes/control chars are stripped by _content_disposition, spaces are
    # fine) and filename* percent-encodes it.
    created = _create(batch_client, "Spring run 2026")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.get(
        f"/batches/{created['id']}/files/archive", headers=auth()
    )
    assert resp.status_code == 200
    disp = resp.headers["content-disposition"]
    assert 'filename="Spring run 2026.zip"' in disp
    assert "filename*=UTF-8''Spring%20run%202026.zip" in disp


def test_archive_of_batch_with_no_files_is_empty_zip(
    batch_client: TestClient,
) -> None:
    # A batch that exists but has no stored files yields a valid, empty zip
    # (not a 404) — e.g. before its uploads have happened.
    created = _create(batch_client, "empty")
    resp = batch_client.get(
        f"/batches/{created['id']}/files/archive", headers=auth()
    )
    assert resp.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    assert archive.namelist() == []


def test_archive_skips_file_that_vanishes_mid_build(
    batch_client: TestClient,
    batch_storage: InMemoryBatchStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Race: an object present when the batch's files are listed is deleted before
    # the zip loop reads it. The archive is 'whatever is present', so the vanished
    # entry is skipped and the download still succeeds (not a misleading 404).
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    real_download = batch_storage.download

    def vanishing_download(batch_id: str, filename: str) -> bytes:
        if filename == "annotations.csv":
            raise ObjectNotFoundError(f"{batch_id}/{filename}")
        return real_download(batch_id, filename)

    monkeypatch.setattr(batch_storage, "download", vanishing_download)

    resp = batch_client.get(
        f"/batches/{created['id']}/files/archive", headers=auth()
    )
    assert resp.status_code == 200
    names = set(zipfile.ZipFile(io.BytesIO(resp.content)).namelist())
    assert "annotations.csv" not in names  # the vanished entry was skipped
    assert names == set(REQUIRED_BATCH_FILES) - {"annotations.csv"}


def test_archive_does_not_shadow_single_file_download(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # Guards route ordering: '/files/archive' is the zip route, while
    # '/files/<name>' still downloads that one file (archive is not treated as a
    # filename, and a real filename is not treated as the archive route).
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    one = batch_client.get(
        f"/batches/{created['id']}/files/metadata.csv", headers=auth()
    )
    assert one.headers["content-type"] == "application/octet-stream"
    archive = batch_client.get(
        f"/batches/{created['id']}/files/archive", headers=auth()
    )
    assert archive.headers["content-type"] == "application/zip"


def test_archive_missing_batch_is_404(batch_client: TestClient) -> None:
    resp = batch_client.get("/batches/missing/files/archive", headers=auth())
    assert resp.status_code == 404


def test_archive_other_users_batch_is_404(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1", user="user-a")
    resp = batch_client.get(
        f"/batches/{created['id']}/files/archive", headers=auth("user-b")
    )
    assert resp.status_code == 404


def test_archive_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    assert (
        batch_client.get(f"/batches/{created['id']}/files/archive").status_code
        == 422
    )


# --- patch (rename) ----------------------------------------------------------


def test_patch_renames_the_batch(batch_client: TestClient) -> None:
    created = _create(batch_client, "old")
    resp = batch_client.patch(
        f"/batches/{created['id']}", json={"name": "new"}, headers=auth()
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "new"


def test_patch_does_not_change_status_or_updated(
    batch_client: TestClient,
) -> None:
    created = _create(batch_client, "old")
    # Baseline against the batch's current state (status 'creating', updated ==
    # created); renaming must leave both untouched.
    before = batch_client.get(
        f"/batches/{created['id']}", headers=auth()
    ).json()
    renamed = batch_client.patch(
        f"/batches/{created['id']}", json={"name": "new"}, headers=auth()
    ).json()
    assert renamed["status"] == before["status"]
    assert renamed["updated"] == before["updated"]


def test_patch_missing_is_404(batch_client: TestClient) -> None:
    resp = batch_client.patch(
        "/batches/missing", json={"name": "new"}, headers=auth()
    )
    assert resp.status_code == 404


def test_patch_duplicate_name_is_409(batch_client: TestClient) -> None:
    _create(batch_client, "taken")
    other = _create(batch_client, "free")
    resp = batch_client.patch(
        f"/batches/{other['id']}", json={"name": "taken"}, headers=auth()
    )
    assert resp.status_code == 409


def test_patch_other_users_batch_is_404(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1", user="user-a")
    resp = batch_client.patch(
        f"/batches/{created['id']}", json={"name": "new"}, headers=auth("user-b")
    )
    assert resp.status_code == 404


def test_patch_empty_name_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.patch(
        f"/batches/{created['id']}", json={"name": ""}, headers=auth()
    )
    assert resp.status_code == 422


def test_patch_name_too_long_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.patch(
        f"/batches/{created['id']}", json={"name": "x" * 256}, headers=auth()
    )
    assert resp.status_code == 422


def test_patch_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.patch(f"/batches/{created['id']}", json={"name": "new"})
    assert resp.status_code == 422


def test_patch_with_blank_user_header_is_422(batch_client: TestClient) -> None:
    # A blank/whitespace-only X-User-Id is rejected (trimmed to empty), same as
    # create — the header dependency is shared across all batch routes.
    created = _create(batch_client, "b1")
    resp = batch_client.patch(
        f"/batches/{created['id']}",
        json={"name": "new"},
        headers={"X-User-Id": "   "},
    )
    assert resp.status_code == 422


def test_patch_to_same_name_succeeds(batch_client: TestClient) -> None:
    # Renaming a batch to its own current name is a no-op, not a 409 — a batch
    # doesn't collide with itself.
    created = _create(batch_client, "keep")
    resp = batch_client.patch(
        f"/batches/{created['id']}", json={"name": "keep"}, headers=auth()
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "keep"


def test_patch_with_unknown_field_is_422(batch_client: TestClient) -> None:
    # extra="forbid" on the update body too (e.g. an attempt to PATCH a
    # server-managed field like status is rejected rather than ignored).
    created = _create(batch_client, "b1")
    resp = batch_client.patch(
        f"/batches/{created['id']}",
        json={"name": "new", "status": "processed"},
        headers=auth(),
    )
    assert resp.status_code == 422


# --- delete ------------------------------------------------------------------


def test_delete_returns_204_and_removes(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    resp = batch_client.delete(f"/batches/{created['id']}", headers=auth())
    assert resp.status_code == 204
    # Gone afterwards.
    assert (
        batch_client.get(f"/batches/{created['id']}", headers=auth()).status_code
        == 404
    )


def test_delete_also_removes_the_stored_files(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    # Deleting a batch cascades to its storage folder: the uploaded files are
    # gone afterwards.
    created = _create(batch_client, "b1")
    _seed_files(batch_storage, created["id"])
    assert batch_storage.files_for(created["id"])  # present before delete
    batch_client.delete(f"/batches/{created['id']}", headers=auth())
    assert batch_storage.files_for(created["id"]) == {}


def test_delete_missing_is_404(batch_client: TestClient) -> None:
    resp = batch_client.delete("/batches/missing", headers=auth())
    assert resp.status_code == 404


def test_delete_other_users_batch_leaves_files_intact(
    batch_client: TestClient, batch_storage: InMemoryBatchStorage
) -> None:
    created = _create(batch_client, "b1", user="user-a")
    _seed_files(batch_storage, created["id"])
    resp = batch_client.delete(f"/batches/{created['id']}", headers=auth("user-b"))
    assert resp.status_code == 404
    # A 404 must not touch storage — the owner's files are untouched.
    assert set(batch_storage.files_for(created["id"])) == set(REQUIRED_BATCH_FILES)


def test_delete_without_user_header_is_422(batch_client: TestClient) -> None:
    created = _create(batch_client, "b1")
    assert batch_client.delete(f"/batches/{created['id']}").status_code == 422


# --- precedence --------------------------------------------------------------


def test_missing_header_wins_over_missing_batch_is_422(
    batch_client: TestClient,
) -> None:
    # The X-User-Id dependency resolves before the route body, so a request with
    # neither a header nor an existing batch is 422 (auth-ish), not 404.
    resp = batch_client.get("/batches/does-not-exist")
    assert resp.status_code == 422


# --- round trip over the shared repository ----------------------------------


def test_created_batch_is_visible_through_the_repository(
    batch_client: TestClient, batch_repo: InMemoryBatchRepository
) -> None:
    # The route and the fixture share one repository, so a created batch is
    # retrievable directly — proving the route actually persisted it (as
    # 'creating', since uploads/confirmation happen afterwards).
    created = _create(batch_client, "b1")
    stored = batch_repo.get(USER, created["id"])
    assert stored.name == "b1"
    assert stored.status is BatchStatus.CREATING


def test_error_state_is_serialised_in_the_response(
    batch_client: TestClient, batch_repo: InMemoryBatchRepository
) -> None:
    # Drive the batch into the error state through the shared repo (as a worker
    # would), then confirm GET surfaces status=error and the error_message.
    created = _create(batch_client, "b1")
    batch_repo.update_status(
        created["id"], BatchStatus.ERROR, error_message="boom"
    )
    body = batch_client.get(f"/batches/{created['id']}", headers=auth()).json()
    assert body["status"] == "error"
    assert body["error_message"] == "boom"
