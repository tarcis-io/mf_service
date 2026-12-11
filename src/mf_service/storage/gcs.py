"""Google Cloud Storage-backed :class:`~mf_service.storage.BatchStorage`.

One folder per batch: objects are written at ``<batch id>/<filename>`` within
the configured bucket. ``google-cloud-storage`` is only used through the passed
client, so importing this module never requires the library (the client is
built in :mod:`mf_service.core.deps`).
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from mf_service.storage.batch import ObjectNotFoundError, StoredFile

if TYPE_CHECKING:  # type-checker only; no runtime Storage import
    from google.cloud.storage import Client

#: How long a signed upload URL stays valid. Long enough for a client to upload a
#: file, short enough that a leaked URL is not a lasting write grant.
_UPLOAD_URL_TTL = timedelta(minutes=15)


def _object_path(batch_id: str, filename: str) -> str:
    """Return the object path for a batch file: ``<batch id>/<filename>``."""
    return f"{batch_id}/{filename}"


def _batch_prefix(batch_id: str) -> str:
    """Return the folder prefix for a batch: ``<batch id>/``."""
    return f"{batch_id}/"


class GCSBatchStorage:
    """A :class:`~mf_service.storage.BatchStorage` backed by a GCS bucket."""

    def __init__(self, client: Client, *, bucket: str) -> None:
        self._client = client
        self._bucket_name = bucket

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        # A V4 PUT URL for exactly this object. On Cloud Run the client's
        # credentials come from the metadata server and have no private key, so
        # signing delegates to the IAM signBlob API via the service account's own
        # email + an access token (see _signing_credentials); locally with a
        # service-account key file, those are left None and the key signs
        # directly.
        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        email, token = self._signing_credentials()
        return blob.generate_signed_url(
            version="v4",
            expiration=_UPLOAD_URL_TTL,
            method="PUT",
            service_account_email=email,
            access_token=token,
        )

    def _signing_credentials(
        self,
    ) -> tuple[str | None, str | None]:  # pragma: no cover - needs live ADC
        """Return ``(service_account_email, access_token)`` for URL signing.

        Resolved from Application Default Credentials and refreshed to mint an
        OAuth token, so ``generate_signed_url`` can sign via the IAM API without a
        local private key (the Cloud Run case). Its own method so the live-GCP
        credential dance stays out of :meth:`signed_upload_url`, which tests cover
        through a fake blob. Returns ``(None, None)`` when ADC already exposes a
        private key (e.g. a local service-account key file), letting the key sign.
        """
        import google.auth
        import google.auth.transport.requests

        credentials, _ = google.auth.default()
        if hasattr(credentials, "signer_email"):
            credentials.refresh(google.auth.transport.requests.Request())
            return credentials.service_account_email, credentials.token
        return None, None

    def upload(
        self,
        batch_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        blob.upload_from_string(data, content_type=content_type)

    def list_files(self, batch_id: str) -> list[StoredFile]:
        # List the batch's folder and strip the prefix so callers see bare
        # filenames, not <batch id>/<filename>. Pass the Bucket object (as
        # delete_batch does) rather than the name, so list_blobs is called the
        # same way in both places. Sort by filename for a stable order (GCS
        # already lists lexicographically; sorting makes the guarantee explicit
        # and backend-independent — see the BatchStorage.list_files contract).
        prefix = _batch_prefix(batch_id)
        bucket = self._client.bucket(self._bucket_name)
        blobs = self._client.list_blobs(bucket, prefix=prefix)
        files = [
            StoredFile(
                filename=blob.name[len(prefix):],
                size=blob.size or 0,
                content_type=blob.content_type or "application/octet-stream",
                updated=blob.updated,
            )
            for blob in blobs
        ]
        return sorted(files, key=lambda f: f.filename)

    def download(self, batch_id: str, filename: str) -> bytes:
        from google.cloud.exceptions import NotFound

        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        try:
            data: bytes = blob.download_as_bytes()
        except NotFound as exc:
            raise ObjectNotFoundError(
                _object_path(batch_id, filename)
            ) from exc
        return data

    def delete_batch(self, batch_id: str) -> None:
        # List the batch's folder and delete each object. Listing by prefix is
        # how GCS models a "folder"; an empty result (nothing uploaded) deletes
        # nothing, so this is safe for a batch that never finished uploading.
        bucket = self._client.bucket(self._bucket_name)
        for blob in self._client.list_blobs(
            bucket, prefix=_batch_prefix(batch_id)
        ):
            blob.delete()


__all__ = ["GCSBatchStorage"]
