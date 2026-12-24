"""Tests for the POST /process route (start processing a batch).

/process is not user-scoped. These exercise batch selection (explicit id vs the
oldest 'created'), the 404/409 guards, and the background pipeline that flips the
batch to 'processed' (or 'error') and uploads the results workbook.

The route's background job runs the real pipeline, which imports the annotation
and abundance processors (and ``ANNOTATION_COLUMNS``) from ``mf_engine``. The
shared ``fake_engine`` fixture (in ``conftest.py``) installs fakes for those (see
:mod:`_fakes`), and the overrides below swap ``get_annotation_processor`` /
``get_abundance_processor`` for fake processors, so no real engine is needed. The
produced ``massflowai.xlsx`` is read back with ``openpyxl`` (a real dependency).
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from _fakes import (
    BoomAnnotationProcessor as _BoomProcessor,
)
from _fakes import (
    FakeAbundanceProcessor,
    FakeAnnotationProcessor,
    seed_inputs,
)
from conftest import USER
from mf_service import create_app
from mf_service.api.v1.process import _content_type_for, _run_pipeline_then_finish
from mf_service.core.deps import (
    get_abundance_processor,
    get_annotation_processor,
    get_batch_repository,
    get_batch_storage,
)
from mf_service.domain import REQUIRED_BATCH_FILES, Batch, BatchStatus
from mf_service.processing import RESULTS_OUTPUT
from mf_service.repository import BatchNotFoundError, InMemoryBatchRepository
from mf_service.storage import InMemoryBatchStorage

_XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

_seed_inputs = seed_inputs


def _make_client(
    repo: InMemoryBatchRepository,
    storage: InMemoryBatchStorage,
    annotation_processor: Any,
    abundance_processor: Any = None,
) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_batch_repository] = lambda: repo
    app.dependency_overrides[get_batch_storage] = lambda: storage
    app.dependency_overrides[get_annotation_processor] = lambda: annotation_processor
    app.dependency_overrides[get_abundance_processor] = (
        lambda: abundance_processor or FakeAbundanceProcessor()
    )
    return TestClient(app)


def _run_job(
    repo: InMemoryBatchRepository,
    storage: InMemoryBatchStorage,
    batch_id: str,
    annotation_processor: Any,
) -> None:
    """Drive the background job directly with both processors."""
    _run_pipeline_then_finish(
        repo, storage, annotation_processor, FakeAbundanceProcessor(), batch_id
    )


def _created_batch(
    repo: InMemoryBatchRepository, name: str = "b1", user: str = USER
) -> Batch:
    batch = repo.create(Batch(user_id=user, name=name))
    return repo.update_status(batch.id, BatchStatus.CREATED)


# --- output content-type mapping (unit) --------------------------------------


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        # The real output today: an .xlsx workbook.
        ("massflowai.xlsx", _XLSX_CONTENT_TYPE),
        # The extension is matched case-insensitively.
        ("REPORT.XLSX", _XLSX_CONTENT_TYPE),
        ("table.csv", "text/csv"),
        ("table.tsv", "text/tab-separated-values"),
        # An unrecognised / missing extension falls back to octet-stream.
        ("README", "application/octet-stream"),
    ],
)
def test_content_type_for_maps_extension(filename: str, expected: str) -> None:
    # These branches are otherwise not all exercised by the pipeline (which emits
    # only massflowai.xlsx), so pin each extension's mapping — and the fallback —
    # directly.
    assert _content_type_for(filename) == expected


# --- request body (unit) -----------------------------------------------------


def test_process_request_folds_blank_batch_id_to_none() -> None:
    # The validator normalises a blank/whitespace id to None so the route's
    # "explicit id vs oldest" branch treats it as "no id given" (not an empty
    # explicit id that would 404).
    from mf_service.schemas import ProcessRequest

    assert ProcessRequest(batch_id="   ").batch_id is None
    assert ProcessRequest(batch_id="").batch_id is None
    assert ProcessRequest(batch_id="abc").batch_id == "abc"
    assert ProcessRequest().batch_id is None


def test_process_request_rejects_overlong_batch_id() -> None:
    # batch_id is length-bounded so a pathological multi-KB id can't become
    # a Firestore key lookup. 256 chars is over the 255 max.
    from pydantic import ValidationError

    from mf_service.schemas import ProcessRequest

    with pytest.raises(ValidationError):
        ProcessRequest(batch_id="x" * 256)


# --- selection ---------------------------------------------------------------


def test_process_explicit_id_returns_processing_then_processed(
    fake_engine: None,
) -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)
    _seed_inputs(storage, batch.id)
    client = _make_client(repo, storage, FakeAnnotationProcessor())

    resp = client.post("/process", json={"batch_id": batch.id})
    assert resp.status_code == 200
    # The response is the batch at claim time: 'processing'.
    assert resp.json()["status"] == BatchStatus.PROCESSING.value
    # The background job has finished by the time the call returns: 'processed',
    # and the results workbook is in storage, stored with the xlsx content type.
    stored = repo.get(USER, batch.id)
    assert stored.status is BatchStatus.PROCESSED
    output = next(
        f for f in storage.list_files(batch.id) if f.filename == RESULTS_OUTPUT
    )
    assert output.content_type == _XLSX_CONTENT_TYPE


def test_process_result_workbook_has_annotation_and_abundance_tabs(
    fake_engine: None,
) -> None:
    # End to end: the stored massflowai.xlsx carries the annotations tab and one
    # abundance tab per grouping field, titled "abundances - <field>" — here the
    # single auto-selected column, since the seeded metadata has
    # ATTRIBUTE_Sample_Type (truncated to fit the prefix within Excel's 31 chars).
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)
    _seed_inputs(storage, batch.id)
    client = _make_client(repo, storage, FakeAnnotationProcessor())

    client.post("/process", json={"batch_id": batch.id})

    data = storage.download(batch.id, RESULTS_OUTPUT)
    workbook = load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == ["annotations", "abundances - ATTRIBUTE_Sample_T"]


def test_process_forwards_batch_abundance_config(fake_engine: None) -> None:
    # End to end: a batch created with custom statistic/measure/fields has them
    # reach the abundance processor at processing time. The route reads the config
    # off the claimed batch and threads it through the pipeline, so a batch is
    # aggregated and grouped however it was created without any code change.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = repo.create(
        Batch(
            user_id=USER,
            name="b1",
            statistic="sum",
            measure="height",
            fields=("ATTRIBUTE_Specie",),
        )
    )
    repo.update_status(batch.id, BatchStatus.CREATED)
    _seed_inputs(storage, batch.id)
    abundance = FakeAbundanceProcessor()
    client = _make_client(repo, storage, FakeAnnotationProcessor(), abundance)

    resp = client.post("/process", json={"batch_id": batch.id})
    assert resp.status_code == 200
    # The background job runs inline under TestClient, so by now the processor has
    # been called with the batch's own config.
    assert abundance.received is not None
    assert abundance.received.statistic == "sum"
    assert abundance.received.measure == "height"
    assert abundance.received_fields == ["ATTRIBUTE_Specie"]


def test_process_no_body_picks_oldest_created(fake_engine: None) -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    base = datetime(2026, 1, 1, tzinfo=UTC)
    older = repo.create(Batch(user_id="u1", name="older", created=base))
    newer = repo.create(
        Batch(user_id="u1", name="newer", created=base + timedelta(hours=1))
    )
    repo.update_status(older.id, BatchStatus.CREATED)
    repo.update_status(newer.id, BatchStatus.CREATED)
    _seed_inputs(storage, older.id)
    client = _make_client(repo, storage, FakeAnnotationProcessor())

    # No body at all → oldest created batch is selected.
    resp = client.post("/process")
    assert resp.status_code == 200
    assert resp.json()["id"] == older.id


def test_process_blank_batch_id_falls_back_to_oldest(fake_engine: None) -> None:
    # A blank/whitespace batch_id is normalised to None (see ProcessRequest), so
    # it behaves like an omitted body — the oldest 'created' batch is processed,
    # not a 404 on an empty explicit id.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)
    _seed_inputs(storage, batch.id)
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    resp = client.post("/process", json={"batch_id": "   "})
    assert resp.status_code == 200
    assert resp.json()["id"] == batch.id


def test_process_empty_queue_is_404(fake_engine: None) -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    repo.create(Batch(user_id="u1", name="creating"))  # not 'created'
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    assert client.post("/process").status_code == 404


def test_process_missing_id_is_404(fake_engine: None) -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    resp = client.post("/process", json={"batch_id": "nope"})
    assert resp.status_code == 404


def test_process_rejects_unknown_body_field(fake_engine: None) -> None:
    # extra="forbid" on the /process body: an unknown field is a 422 (mirrors the
    # batch bodies), not silently ignored.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    resp = client.post("/process", json={"batch_id": "abc", "unknown": "x"})
    assert resp.status_code == 422


def test_process_non_created_status_is_409(fake_engine: None) -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    creating = repo.create(Batch(user_id="u1", name="fresh"))
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    resp = client.post("/process", json={"batch_id": creating.id})
    assert resp.status_code == 409


def test_process_already_processed_batch_is_409(fake_engine: None) -> None:
    # The "can't re-run" case, asserted end to end: a batch already in a terminal
    # status (processed) is not 'created', so re-submitting it to /process is a
    # 409 rather than kicking off a second run.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = repo.create(Batch(user_id="u1", name="done"))
    repo.update_status(batch.id, BatchStatus.PROCESSED)
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    resp = client.post("/process", json={"batch_id": batch.id})
    assert resp.status_code == 409


def test_process_is_not_user_scoped(fake_engine: None) -> None:
    # No X-User-Id is sent, and the batch belongs to some other user.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo, user="someone-else")
    _seed_inputs(storage, batch.id)
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    resp = client.post("/process", json={"batch_id": batch.id})
    assert resp.status_code == 200


# --- background pipeline failure ---------------------------------------------


def test_process_pipeline_error_sets_error_status_and_message(
    fake_engine: None,
) -> None:
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    batch = _created_batch(repo)
    _seed_inputs(storage, batch.id)
    client = _make_client(repo, storage, _BoomProcessor())

    resp = client.post("/process", json={"batch_id": batch.id})
    # The response is still 200 'processing' — the failure happens afterwards.
    assert resp.status_code == 200
    assert resp.json()["status"] == BatchStatus.PROCESSING.value

    stored = repo.get(USER, batch.id)
    assert stored.status is BatchStatus.ERROR
    assert "engine exploded" in (stored.error_message or "")
    # No results workbook was written (the task raised before producing it).
    assert RESULTS_OUTPUT not in storage.files_for(batch.id)


# --- background job when the batch is deleted mid-run ------------------------
#
# The /process response returns before the background task runs, so a batch can
# be deleted in between. Then the task's status writes raise BatchNotFoundError,
# which the job must swallow as a no-op. TestClient runs background tasks inline
# (no window to delete between), so these drive the job function directly with a
# repository that has no such batch.


def test_background_job_success_path_cleans_up_if_batch_gone(
    fake_engine: None,
) -> None:
    # Pipeline succeeds and uploads the output, but the batch was deleted
    # mid-run, so update_status(PROCESSED) raises BatchNotFoundError — swallowed,
    # and the now-orphaned output is dropped (covers the success-path cleanup).
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    _seed_inputs(storage, "ghost")  # inputs exist so the pipeline can run
    _run_job(repo, storage, "ghost", FakeAnnotationProcessor())
    # No batch record exists to mark, and the output it wrote has been cleaned up
    # so nothing is left orphaned under a batch that no longer exists.
    assert storage.files_for("ghost") == {}
    with pytest.raises(BatchNotFoundError):  # no such batch was ever marked
        repo.get(USER, "ghost")


# --- POST /process/timeouts (sweep stuck in-progress batches) ----------------
#
# These use the shared batch_client/batch_repo fixtures (no engine needed — the
# sweep only flips statuses). Stuck batches are seeded by pinning the clock to an
# old time while driving them to an in-progress status.


def _stuck(
    batch_repo: InMemoryBatchRepository,
    monkeypatch: pytest.MonkeyPatch,
    status: BatchStatus,
    when: datetime,
    name: str,
) -> Batch:
    batch = batch_repo.create(Batch(user_id=USER, name=name))
    monkeypatch.setattr("mf_service.domain.batch._now", lambda: when)
    stuck = batch_repo.update_status(batch.id, status)
    monkeypatch.undo()  # restore the real clock for the rest of the test
    return stuck


def test_timeouts_default_threshold_sweeps_old_batches(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stamped two hours ago — older than the default 1h threshold.
    long_ago = datetime.now(UTC) - timedelta(hours=2)
    c = _stuck(batch_repo, monkeypatch, BatchStatus.CREATING, long_ago, "c")
    p = _stuck(batch_repo, monkeypatch, BatchStatus.PROCESSING, long_ago, "p")

    resp = batch_client.post("/process/timeouts")
    assert resp.status_code == 200
    body = resp.json()
    assert {b["id"] for b in body} == {c.id, p.id}
    assert all(b["status"] == "error" for b in body)
    assert all(b["error_message"] for b in body)


def test_timeouts_respects_explicit_older_than_seconds(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stamped 30 min ago: under the default 1h, but over an explicit 60s cutoff.
    half_hour_ago = datetime.now(UTC) - timedelta(minutes=30)
    _stuck(batch_repo, monkeypatch, BatchStatus.PROCESSING, half_hour_ago, "p")

    # Default threshold leaves it (not yet an hour old).
    assert batch_client.post("/process/timeouts").json() == []
    # An explicit small threshold sweeps it.
    body = batch_client.post("/process/timeouts?older_than_seconds=60").json()
    assert len(body) == 1 and body[0]["status"] == "error"


def test_timeouts_empty_when_nothing_stuck(batch_client: TestClient) -> None:
    assert batch_client.post("/process/timeouts").json() == []


def test_timeouts_rejects_non_positive_threshold(
    batch_client: TestClient,
) -> None:
    # older_than_seconds must be >= 1 (Query ge=1): 0 or negative is a 422.
    for value in (0, -5):
        resp = batch_client.post(f"/process/timeouts?older_than_seconds={value}")
        assert resp.status_code == 422


def test_timeouts_needs_no_user_header(
    batch_client: TestClient,
    batch_repo: InMemoryBatchRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No X-User-Id is sent (the sweep is global) and it still succeeds.
    long_ago = datetime.now(UTC) - timedelta(hours=2)
    _stuck(batch_repo, monkeypatch, BatchStatus.PROCESSING, long_ago, "p")
    resp = batch_client.post("/process/timeouts")
    assert resp.status_code == 200
    assert len(resp.json()) == 1


def test_background_job_failure_path_is_noop_if_batch_gone(
    fake_engine: None,
) -> None:
    # The task raises AND the batch is gone, so update_status(ERROR) also raises
    # BatchNotFoundError — swallowed (covers the failure-path inner except).
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    _seed_inputs(storage, "ghost")
    # Must not raise even though both the pipeline and the error write fail.
    _run_job(repo, storage, "ghost", _BoomProcessor())


# --- full lifecycle (integration) --------------------------------------------


def test_full_lifecycle_create_complete_process_download(fake_engine: None) -> None:
    # End to end over the real routes: create a batch, upload its files (as the
    # client's signed-URL PUTs would), confirm, process, then read it back as
    # 'processed' and download the results workbook. Exercises the intended client
    # flow across /batches and /process in one pass.
    repo, storage = InMemoryBatchRepository(), InMemoryBatchStorage()
    client = _make_client(repo, storage, FakeAnnotationProcessor())
    headers = {"X-User-Id": USER}

    # 1. Create → status 'creating', with one signed upload URL per required file.
    created = client.post("/batches", json={"name": "run"}, headers=headers)
    assert created.status_code == 201
    body = created.json()
    assert body["batch"]["status"] == "creating"
    assert set(body["upload_urls"]) == set(REQUIRED_BATCH_FILES)
    batch_id = body["batch"]["id"]

    # 2. Upload every required file straight to storage (the client's direct PUTs).
    #    seed_inputs writes all five required files, so /complete sees the full set.
    _seed_inputs(storage, batch_id)

    # 3. Confirm the uploads → 'created'.
    completed = client.post(f"/batches/{batch_id}/complete", headers=headers)
    assert completed.status_code == 200
    assert completed.json()["status"] == BatchStatus.CREATED.value

    # 4. Process → returns 'processing'; under TestClient the background job runs
    #    inline, so it has moved to 'processed' by the time the call returns.
    processed = client.post("/process", json={"batch_id": batch_id})
    assert processed.status_code == 200
    assert processed.json()["status"] == BatchStatus.PROCESSING.value

    # 5. The batch is now 'processed' and the results workbook is downloadable.
    fetched = client.get(f"/batches/{batch_id}", headers=headers)
    assert fetched.json()["status"] == BatchStatus.PROCESSED.value
    download = client.get(
        f"/batches/{batch_id}/files/{RESULTS_OUTPUT}", headers=headers
    )
    assert download.status_code == 200
    workbook = load_workbook(io.BytesIO(download.content))
    assert workbook.sheetnames == ["annotations", "abundances - ATTRIBUTE_Sample_T"]


# --- route is sync (not async) -----------------------------------------------


def test_process_routes_are_sync() -> None:
    # The routes are plain `def` (run in FastAPI's threadpool), not `async def`:
    # the claim/sweep do blocking backend work and the engine pipeline is
    # CPU-bound, so running on the event loop would stall it. (Mirrors the
    # batch-route check in test_batches.py.)
    import inspect

    from mf_service.api.v1 import process as process_module

    for fn in (process_module.process_batch, process_module.timeout_stuck_batches):
        assert not inspect.iscoroutinefunction(fn)
