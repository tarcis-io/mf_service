"""Google Cloud Storage-backed :class:`~mf_service.storage.BatchStorage`.

One folder per batch: objects are written at ``<batch id>/<filename>`` within
the configured bucket. ``google-cloud-storage`` is only used through the passed
client, so importing this module never requires the library (the client is
built in :mod:`mf_service.core.deps`).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING

from mf_service.storage.batch import ObjectNotFoundError, StoredFile

if TYPE_CHECKING:  # type-checker only; no runtime Storage import
    from google.cloud.storage import Client

#: How long a signed upload URL stays valid. Long enough for a client to upload a
#: file, short enough that a leaked URL is not a lasting write grant.
_UPLOAD_URL_TTL = timedelta(minutes=15)

#: Objects deleted per batched request when clearing a batch folder. The Cloud
#: Storage JSON API caps a batch at 100 sub-requests, so deletes are chunked to
#: that — turning "one round-trip per object" into one request per 100.
_DELETE_BATCH_CHUNK = 100


def _object_path(batch_id: str, filename: str) -> str:
    """Return the object path for a batch file: ``<batch id>/<filename>``."""
    return f"{batch_id}/{filename}"


def _batch_prefix(batch_id: str) -> str:
    """Return the folder prefix for a batch: ``<batch id>/``."""
    return f"{batch_id}/"


def _signs_locally(credentials: object) -> bool:
    """Return whether ``credentials`` can sign a URL with a local private key.

    A local service-account **key** file can: google-auth models that ability as
    its ``Signing`` interface, whose giveaway is a callable ``sign_bytes``; for
    such credentials :meth:`GCSBatchStorage._signing_credentials` signs directly.
    Cloud Run / GCE credentials come from the metadata server and have no private
    key (just an access token and a ``service_account_email``), so ``sign_bytes``
    is absent and this returns ``False``, routing signing through the IAM
    ``signBlob`` API instead.

    Keying off a *callable* ``sign_bytes`` matches the exact check the storage
    library makes before it signs locally (``isinstance(credentials, Signing)``),
    so the two cannot disagree (see the regression test for the Cloud Run bug a
    weaker check caused).
    """
    return callable(getattr(credentials, "sign_bytes", None))


class GCSBatchStorage:
    """A :class:`~mf_service.storage.BatchStorage` backed by a GCS bucket."""

    def __init__(self, client: Client, *, bucket: str) -> None:
        self._client = client
        self._bucket_name = bucket

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        # Single-file convenience: delegate to the batch signer so there is one
        # signing code path (it resolves the credentials for the one file).
        return self.signed_upload_urls(batch_id, (filename,))[filename]

    def signed_upload_urls(
        self, batch_id: str, filenames: Iterable[str]
    ) -> dict[str, str]:
        # One V4 PUT URL per file. On Cloud Run the client's credentials come from
        # the metadata server and have no private key, so signing delegates to the
        # IAM signBlob API via the service account's own email + an access token
        # (see _signing_credentials); locally with a service-account key file,
        # those are left None and the key signs directly. The credentials are
        # resolved ONCE here and reused for every file, so minting the create
        # endpoint's full set of URLs costs a single ADC/token resolution rather
        # than one per file.
        bucket = self._client.bucket(self._bucket_name)
        email, token = self._signing_credentials()
        urls: dict[str, str] = {}
        for filename in filenames:
            blob = bucket.blob(_object_path(batch_id, filename))
            # generate_signed_url is untyped (google-cloud-storage ships no
            # stubs), so bind to a typed local or mypy's warn_return_any trips
            # (as in download).
            url: str = blob.generate_signed_url(
                version="v4",
                expiration=_UPLOAD_URL_TTL,
                method="PUT",
                service_account_email=email,
                access_token=token,
            )
            urls[filename] = url
        return urls

    def _signing_credentials(
        self,
    ) -> tuple[str | None, str | None]:  # pragma: no cover - needs live ADC
        """Return ``(service_account_email, access_token)`` for URL signing.

        Resolved from Application Default Credentials. When those credentials have
        no local private key (the Cloud Run / metadata-server case) they are
        refreshed to mint an OAuth token, and the service account's own email is
        returned alongside it so ``generate_signed_url`` signs via the IAM
        ``signBlob`` API. Its own method so the live-GCP credential dance stays out
        of :meth:`signed_upload_urls`, which tests cover through a fake blob. Returns
        ``(None, None)`` when ADC already exposes a private key (e.g. a local
        service-account key file), letting the key sign locally.

        The local-vs-IAM decision is delegated to :func:`_signs_locally` (a pure,
        unit-tested helper); only the ADC lookup and token refresh — which need
        live credentials — stay behind this ``no cover`` boundary. The email is
        read *after* ``refresh``: on the metadata server ``service_account_email``
        is the literal ``"default"`` until the first refresh resolves the real one.
        """
        import google.auth
        import google.auth.transport.requests

        credentials, _ = google.auth.default()
        if _signs_locally(credentials):
            return None, None
        credentials.refresh(google.auth.transport.requests.Request())
        # Read via getattr (not attribute access): google.auth.default() is typed
        # to the base Credentials, which has no service_account_email — only the
        # metadata-server/key-file subclasses do — so direct access would not
        # type-check. (Same reason the local-vs-IAM decision goes through the
        # object-typed _signs_locally helper.)
        email: str | None = getattr(credentials, "service_account_email", None)
        return email, credentials.token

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
                filename=blob.name[len(prefix) :],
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
        # List the batch's folder and delete its objects. Listing by prefix is
        # how GCS models a "folder"; an empty result (nothing uploaded) deletes
        # nothing, so this is safe for a batch that never finished uploading.
        # Deletes go through client.batch() in chunks of _DELETE_BATCH_CHUNK, so
        # clearing a many-file folder costs a few grouped requests rather than one
        # round-trip per object.
        bucket = self._client.bucket(self._bucket_name)
        blobs = list(
            self._client.list_blobs(bucket, prefix=_batch_prefix(batch_id))
        )
        for chunk in batched(blobs, _DELETE_BATCH_CHUNK):
            with self._client.batch():
                for blob in chunk:
                    blob.delete()


__all__ = ["GCSBatchStorage"]
