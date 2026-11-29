"""Object storage seams for the seat-telemetry pipeline (stages 1, 3, and 9).

The pipeline moves three kinds of payload between services: raw benchmark
datasets (stage 1), fitted prior bundles (stage 3), and generated datasets plus
model artifacts (stage 9). All three are addressed through one small store
interface so the same code path runs against GCS in production and against a
temporary directory in tests.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import pandas as pd
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.priors.schema import PriorBundle

logger = get_logger(__name__)

RAW_DATASET_FILES: tuple[str, ...] = (
    "hr/human_resources.csv",
    "churn/customer_churn.csv",
    "saas/subscriptions.csv",
    "saas/feature_usage.csv",
    "saas/churn_events.csv",
)


class StorageError(RuntimeError):
    """Raised when an artifact cannot be read from or written to object storage."""


def validate_identifier(value: str) -> str:
    """Reject empty identifiers, path separators, and traversal components."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) or ".." in value:
        raise ValueError(f"invalid pipeline identifier: {value!r}")
    return value


class BlobStore(Protocol):
    """Minimal key/value object store used by the pipeline."""

    def upload_bytes(self, key: str, payload: bytes, *, content_type: str) -> str:
        """Write ``payload`` at ``key`` and return a displayable location."""

    def download_bytes(self, key: str) -> bytes:
        """Read the object stored at ``key``."""

    def download_to(self, key: str, destination: Path) -> Path:
        """Copy the object at ``key`` onto the local filesystem."""

    def upload_file(self, key: str, source: Path, *, content_type: str) -> str:
        """Upload a local file to ``key`` and return a displayable location."""

    def exists(self, key: str) -> bool:
        """Return whether ``key`` currently exists."""


@dataclass(frozen=True, slots=True)
class LocalStore:
    """Filesystem-backed store used by tests and local pipeline runs."""

    root: Path

    def _path(self, key: str) -> Path:
        """Resolve a key to a path inside the root, rejecting traversal."""
        candidate = (self.root / key).resolve()
        root = self.root.resolve()
        if root not in candidate.parents and candidate != root:
            raise StorageError(f"key {key!r} escapes the store root")
        return candidate

    def upload_bytes(self, key: str, payload: bytes, *, content_type: str) -> str:
        """Write bytes to the local store."""
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return str(target)

    def download_bytes(self, key: str) -> bytes:
        """Read bytes from the local store."""
        target = self._path(key)
        if not target.exists():
            raise StorageError(f"missing object {key!r}")
        return target.read_bytes()

    def download_to(self, key: str, destination: Path) -> Path:
        """Copy a local store object onto ``destination``."""
        payload = self.download_bytes(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        return destination

    def upload_file(self, key: str, source: Path, *, content_type: str) -> str:
        """Copy a local file into the local store."""
        return self.upload_bytes(key, source.read_bytes(), content_type=content_type)

    def exists(self, key: str) -> bool:
        """Return whether the local object exists."""
        return self._path(key).exists()


@dataclass(frozen=True, slots=True)
class GcsStore:
    """Google Cloud Storage backed store."""

    bucket: str
    project: str | None = None

    def _bucket(self) -> Any:
        """Create the GCS bucket handle lazily so imports stay optional."""
        from google.cloud import storage

        client = storage.Client(project=self.project)
        return client.bucket(self.bucket)

    def upload_bytes(self, key: str, payload: bytes, *, content_type: str) -> str:
        """Upload bytes to GCS."""
        blob = self._bucket().blob(key)
        blob.upload_from_file(io.BytesIO(payload), content_type=content_type)
        return f"gs://{self.bucket}/{key}"

    def download_bytes(self, key: str) -> bytes:
        """Download an object's bytes from GCS."""
        blob = self._bucket().blob(key)
        try:
            return cast(bytes, blob.download_as_bytes())
        except Exception as exc:
            raise StorageError(f"failed to read gs://{self.bucket}/{key}: {exc}") from exc

    def download_to(self, key: str, destination: Path) -> Path:
        """Download an object to a local path."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.download_bytes(key))
        return destination

    def upload_file(self, key: str, source: Path, *, content_type: str) -> str:
        """Upload a local file to GCS."""
        blob = self._bucket().blob(key)
        blob.upload_from_filename(str(source), content_type=content_type)
        return f"gs://{self.bucket}/{key}"

    def exists(self, key: str) -> bool:
        """Return whether the GCS object exists."""
        return bool(self._bucket().blob(key).exists())


@dataclass(frozen=True, slots=True)
class PipelineLayout:
    """Deterministic object-key layout for one pipeline run."""

    raw_prefix: str = "ml/raw"
    priors_prefix: str = "ml/priors"
    dataset_prefix: str = "ml/datasets"
    models_prefix: str = "models"

    def raw_key(self, dataset_id: str, relative_path: str) -> str:
        """Key for one raw upstream file."""
        return "/".join(
            filter(
                None, [self.raw_prefix.strip("/"), validate_identifier(dataset_id), relative_path]
            )
        )

    def priors_key(self, dataset_id: str) -> str:
        """Key for the fitted prior bundle of one raw dataset."""
        return "/".join(
            filter(
                None,
                [self.priors_prefix.strip("/"), validate_identifier(dataset_id), "priors.json"],
            )
        )

    def dataset_key(
        self, dataset_id: str, name: str, suffix: str = "parquet", *, run_id: str | None = None
    ) -> str:
        """Key for one generated dataset table."""
        return "/".join(
            filter(
                None,
                [
                    self.dataset_prefix.strip("/"),
                    validate_identifier(dataset_id),
                    validate_identifier(run_id) if run_id else "",
                    f"{validate_identifier(name)}.{validate_identifier(suffix)}",
                ],
            )
        )


def sha256_bytes(payload: bytes) -> str:
    """Return the SHA-256 hex digest of a byte payload."""
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of a file, streamed in 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stage_raw_datasets(
    store: BlobStore,
    layout: PipelineLayout,
    dataset_id: str,
    destination: Path,
) -> dict[str, Any]:
    """Download every raw benchmark file for ``dataset_id`` into ``destination``.

    Returns a manifest of relative paths and digests so the extraction job can
    prove which exact bytes produced the published priors.
    """
    files: dict[str, str] = {}
    for relative in RAW_DATASET_FILES:
        key = layout.raw_key(dataset_id, relative)
        if not store.exists(key):
            # ``churn_events.csv`` is optional; everything else is required.
            if relative.endswith("churn_events.csv"):
                logger.info("raw_dataset_optional_missing", key=key)
                continue
            raise StorageError(f"required raw dataset missing: {key}")
        target = store.download_to(key, destination / relative)
        files[relative] = sha256_file(target)
        logger.info("raw_dataset_staged", key=key, bytes=target.stat().st_size)

    if not files:
        raise StorageError(f"no raw datasets found under {layout.raw_prefix}/{dataset_id}")
    manifest = {"dataset_id": dataset_id, "files": files}
    (destination / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
    )
    return manifest


def publish_priors(
    store: BlobStore,
    layout: PipelineLayout,
    dataset_id: str,
    bundle: PriorBundle,
    *,
    input_manifest: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Publish a validated prior bundle and return its location and digest."""
    payload = bundle.to_json().encode("utf-8")
    key = layout.priors_key(dataset_id)
    digest = bundle.sha256()
    version_key = key.removesuffix("priors.json") + f"versions/{digest}.json"
    version_location = store.upload_bytes(version_key, payload, content_type="application/json")
    manifest_key = version_key.removesuffix(".json") + ".manifest.json"
    store.upload_bytes(
        manifest_key,
        json.dumps(
            {
                "dataset_id": dataset_id,
                "sha256": digest,
                "priors_kind": bundle.provenance_kind,
                "inputs": input_manifest or {},
            },
            indent=2,
            sort_keys=True,
        ).encode(),
        content_type="application/json",
    )
    # Publish the discovery object last; versioned bytes and source hashes exist first.
    location = store.upload_bytes(key, payload, content_type="application/json")
    logger.info(
        "priors_published",
        location=location,
        sha256=digest,
        dataset_id=dataset_id,
        kind=bundle.provenance_kind,
    )
    return {
        "location": location,
        "version_location": version_location,
        "sha256": digest,
        "dataset_id": dataset_id,
    }


def fetch_priors(
    store: BlobStore,
    layout: PipelineLayout,
    dataset_id: str,
    destination: Path,
) -> tuple[Path, str]:
    """Download a published prior bundle and verify it parses as JSON.

    Returns:
        The local path and the SHA-256 digest of the downloaded bytes.
    """
    key = layout.priors_key(dataset_id)
    payload = store.download_bytes(key)
    parsed = json.loads(payload.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise StorageError(f"priors object at {key} is not a JSON document")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    digest = sha256_bytes(payload)
    logger.info("priors_fetched", key=key, sha256=digest, bytes=len(payload))
    return destination, digest


def publish_dataset(
    store: BlobStore,
    layout: PipelineLayout,
    dataset_id: str,
    frames: dict[str, pd.DataFrame],
    *,
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist generated dataset tables as Parquet and return a manifest."""
    manifest: dict[str, Any] = {
        "dataset_id": dataset_id,
        "run_id": run_id,
        "tables": {},
        **(metadata or {}),
    }
    for name, frame in frames.items():
        key = layout.dataset_key(dataset_id, name, run_id=run_id)
        buffer = io.BytesIO()
        frame.to_parquet(buffer, index=False)
        payload = buffer.getvalue()
        location = store.upload_bytes(key, payload, content_type="application/vnd.apache.parquet")
        manifest["tables"][name] = {
            "location": location,
            "rows": len(frame),
            "sha256": sha256_bytes(payload),
        }
        logger.info("dataset_table_published", table=name, rows=len(frame), location=location)

    payload = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    manifest_location = store.upload_bytes(
        layout.dataset_key(dataset_id, "manifest", suffix="json", run_id=run_id),
        payload,
        content_type="application/json",
    )
    return {
        **manifest,
        "manifest_location": manifest_location,
        "manifest_sha256": sha256_bytes(payload),
    }


def publish_artifact_file(
    store: BlobStore,
    key: str,
    source: Path,
    *,
    content_type: str,
    metadata: dict[str, str] | None = None,
) -> dict[str, str]:
    """Upload one model artifact and report its location and digest."""
    location = store.upload_file(key, source, content_type=content_type)
    digest = sha256_file(source)
    logger.info(
        "artifact_published",
        location=location,
        sha256=digest,
        metadata=sorted((metadata or {}).items()),
    )
    return {"location": location, "sha256": digest}
