"""Blob storage. The object key is the sha256 of the bytes.

Local disk is the default so `docker compose up` needs no cloud account.
S3-compatible storage (AWS S3, MinIO, Cloudflare R2) is the same interface
with a different URI.

The same bytes may be put again. That call does not rewrite the file.
A different payload under an existing key, a key that is not the sha256 of
the payload, or bytes on disk that no longer hash to the key raise
StorageIntegrityError. When `chunk_bytes` is set, the local store also
writes a chunk-hash manifest. A missing assembled file is rebuilt from
those chunks. Callers still use `put` and `get`.
"""

import hashlib
import json
import re
from pathlib import Path
from typing import Protocol

from ipolens.config import Settings
from ipolens.errors import StorageIntegrityError

_KEY = re.compile(r"^[a-f0-9]{64}$")


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> str: ...

    def get(self, key: str) -> bytes: ...

    def uri(self, key: str) -> str: ...

    def verify_integrity(self, sha256: str) -> None: ...


def _require_key(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise ValueError("storage key must be a sha256 hex digest")
    return key


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_address(key: str, data: bytes) -> str:
    digest = _require_key(key)
    actual = _sha256(data)
    if actual != digest:
        raise StorageIntegrityError("storage key does not match the sha256 of the bytes")
    return digest


def _assert_hash(key: str, data: bytes) -> None:
    actual = _sha256(data)
    if actual != key:
        raise StorageIntegrityError(f"object {key} failed integrity check: sha256 is {actual}")


def split_chunks(data: bytes, chunk_bytes: int) -> list[bytes]:
    if chunk_bytes < 1:
        raise ValueError("chunk_bytes must be positive")
    if not data:
        return []
    return [data[start : start + chunk_bytes] for start in range(0, len(data), chunk_bytes)]


def build_manifest(key: str, data: bytes, chunk_bytes: int) -> dict[str, object]:
    chunks = []
    for index, piece in enumerate(split_chunks(data, chunk_bytes)):
        chunks.append({"index": index, "sha256": _sha256(piece), "size": len(piece)})
    return {
        "sha256": key,
        "size": len(data),
        "chunk_bytes": chunk_bytes,
        "chunks": chunks,
    }


def verify_manifest(key: str, data: bytes, manifest: object) -> None:
    """Check a chunk-hash manifest against the assembled bytes."""
    if not isinstance(manifest, dict):
        raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
    if manifest.get("sha256") != key:
        raise StorageIntegrityError(f"chunk manifest for {key} names a different object")
    entries = manifest.get("chunks")
    if not isinstance(entries, list):
        raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
    if manifest.get("size") != len(data):
        raise StorageIntegrityError(f"chunk manifest for {key} records a different size")
    offset = 0
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("index") != position:
            raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
        size = entry.get("size")
        if not isinstance(size, int) or size < 0:
            raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
        piece = data[offset : offset + size]
        offset += size
        if len(piece) != size or _sha256(piece) != entry.get("sha256"):
            raise StorageIntegrityError(f"chunk {position} of {key} failed integrity check")
    if offset != len(data):
        raise StorageIntegrityError(f"chunk manifest for {key} does not cover the object")
    _assert_hash(key, data)


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def _manifest_document(raw: bytes, key: str) -> dict[str, object]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StorageIntegrityError(f"chunk manifest for {key} is corrupt") from exc
    if not isinstance(parsed, dict):
        raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
    return parsed


class LocalObjectStore:
    def __init__(self, root: Path, *, chunk_bytes: int | None = None) -> None:
        if chunk_bytes is not None and chunk_bytes < 1:
            raise ValueError("chunk_bytes must be positive")
        self.root = root
        self.chunk_bytes = chunk_bytes
        self.root.mkdir(parents=True, exist_ok=True)

    def _under_root(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        root = self.root.resolve()
        if path.parent != root and root not in path.parents:
            raise ValueError("storage key escapes the blob directory")
        return path

    def _path(self, key: str) -> Path:
        digest = _require_key(key)
        path = (self.root / digest).resolve()
        if path.parent != self.root.resolve():
            raise ValueError("storage key escapes the blob directory")
        return path

    def _manifest_path(self, key: str) -> Path:
        return self._under_root(f"{_require_key(key)}.manifest.json")

    def _chunk_dir(self, key: str) -> Path:
        return self._under_root(f"{_require_key(key)}.chunks")

    def uri(self, key: str) -> str:
        return f"local://{_require_key(key)}"

    def put(self, key: str, data: bytes, content_type: str) -> str:
        del content_type  # stored on the document row, not beside the bytes
        digest = _require_address(key, data)
        path = self._path(digest)
        manifest_path = self._manifest_path(digest)
        if path.exists() or manifest_path.exists():
            current = self._load(digest, restore=False)
            if current != data:
                raise StorageIntegrityError("refusing to overwrite content-addressed bytes")
            return self.uri(digest)
        self._write_new(digest, data)
        return self.uri(digest)

    def get(self, key: str) -> bytes:
        return self._load(_require_key(key), restore=True)

    def verify_integrity(self, sha256: str) -> None:
        self._load(_require_key(sha256), restore=False)

    def _write_new(self, key: str, data: bytes) -> None:
        if self.chunk_bytes:
            chunk_dir = self._chunk_dir(key)
            chunk_dir.mkdir(parents=True, exist_ok=True)
            for index, piece in enumerate(split_chunks(data, self.chunk_bytes)):
                _atomic_write(chunk_dir / f"{index:06d}", piece)
            manifest = build_manifest(key, data, self.chunk_bytes)
            _atomic_write(
                self._manifest_path(key),
                json.dumps(manifest, separators=(",", ":")).encode(),
            )
        _atomic_write(self._path(key), data)

    def _load(self, key: str, *, restore: bool) -> bytes:
        path = self._path(key)
        manifest_path = self._manifest_path(key)
        if manifest_path.is_file():
            manifest = _manifest_document(manifest_path.read_bytes(), key)
            data = self._read_chunks(key, manifest)
            verify_manifest(key, data, manifest)
            if path.is_file():
                on_disk = path.read_bytes()
                if on_disk != data:
                    raise StorageIntegrityError(f"assembled object {key} does not match its chunk manifest")
            elif restore:
                _atomic_write(path, data)
            return data
        if not path.is_file():
            raise FileNotFoundError(key)
        data = path.read_bytes()
        _assert_hash(key, data)
        return data

    def _read_chunks(self, key: str, manifest: dict[str, object]) -> bytes:
        entries = manifest.get("chunks")
        if not isinstance(entries, list):
            raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
        parts: list[bytes] = []
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
            chunk_path = self._chunk_dir(key) / f"{position:06d}"
            if not chunk_path.is_file():
                raise StorageIntegrityError(f"chunk {position} of {key} is missing")
            piece = chunk_path.read_bytes()
            size = entry.get("size")
            if len(piece) != size or _sha256(piece) != entry.get("sha256"):
                raise StorageIntegrityError(f"chunk {position} of {key} failed integrity check")
            parts.append(piece)
        return b"".join(parts)


class S3ObjectStore:
    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        endpoint_url: str | None,
        access_key: str | None,
        secret_key: str | None,
        chunk_bytes: int | None = None,
    ) -> None:
        import boto3

        if chunk_bytes is not None and chunk_bytes < 1:
            raise ValueError("chunk_bytes must be positive")
        self.bucket = bucket
        self.chunk_bytes = chunk_bytes
        self.client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
        )

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{_require_key(key)}"

    def put(self, key: str, data: bytes, content_type: str) -> str:
        digest = _require_address(key, data)
        current = self._read_optional(digest)
        if current is not None:
            if current != data or _sha256(current) != digest:
                raise StorageIntegrityError("refusing to overwrite content-addressed bytes")
            return self.uri(digest)
        self.client.put_object(Bucket=self.bucket, Key=digest, Body=data, ContentType=content_type)
        if self.chunk_bytes:
            for index, piece in enumerate(split_chunks(data, self.chunk_bytes)):
                self.client.put_object(
                    Bucket=self.bucket,
                    Key=f"{digest}.chunks/{index:06d}",
                    Body=piece,
                    ContentType="application/octet-stream",
                )
            manifest = build_manifest(digest, data, self.chunk_bytes)
            self.client.put_object(
                Bucket=self.bucket,
                Key=f"{digest}.manifest.json",
                Body=json.dumps(manifest, separators=(",", ":")).encode(),
                ContentType="application/json",
            )
        return self.uri(digest)

    def get(self, key: str) -> bytes:
        digest = _require_key(key)
        data = self._read_optional(digest)
        if data is None:
            data = self._restore_from_chunks(digest)
        if data is None:
            raise FileNotFoundError(digest)
        self._verify_payload(digest, data)
        return data

    def verify_integrity(self, sha256: str) -> None:
        self.get(sha256)

    def _verify_payload(self, key: str, data: bytes) -> None:
        _assert_hash(key, data)
        raw = self._read_optional(f"{key}.manifest.json")
        if raw is None:
            return
        verify_manifest(key, data, _manifest_document(raw, key))

    def _restore_from_chunks(self, key: str) -> bytes | None:
        raw = self._read_optional(f"{key}.manifest.json")
        if raw is None:
            return None
        manifest = _manifest_document(raw, key)
        entries = manifest.get("chunks")
        if not isinstance(entries, list):
            raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
        parts: list[bytes] = []
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise StorageIntegrityError(f"chunk manifest for {key} is invalid")
            piece = self._read_optional(f"{key}.chunks/{position:06d}")
            if piece is None or len(piece) != entry.get("size") or _sha256(piece) != entry.get("sha256"):
                raise StorageIntegrityError(f"chunk {position} of {key} failed integrity check")
            parts.append(piece)
        data = b"".join(parts)
        verify_manifest(key, data, manifest)
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType="application/octet-stream")
        return data

    def _read_optional(self, key: str) -> bytes | None:
        from botocore.exceptions import ClientError

        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"NoSuchKey", "404", "NotFound"}:
                return None
            raise
        return response["Body"].read()


def build_store(settings: Settings) -> ObjectStore:
    chunk_bytes = settings.storage_chunk_bytes or None
    if settings.storage_backend == "local":
        return LocalObjectStore(Path(settings.storage_local_path), chunk_bytes=chunk_bytes)
    if settings.storage_backend == "s3":
        if not settings.s3_bucket:
            raise RuntimeError("S3_BUCKET is required when STORAGE_BACKEND=s3")
        return S3ObjectStore(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key_id,
            secret_key=settings.s3_secret_access_key,
            chunk_bytes=chunk_bytes,
        )
    raise RuntimeError(f"unknown storage backend {settings.storage_backend}")
