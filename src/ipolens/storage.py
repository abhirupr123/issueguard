"""Blob storage. The object key is the sha256 of the bytes.

Local disk is the default so `docker compose up` needs no cloud account.
S3-compatible storage (AWS S3, MinIO, Cloudflare R2) is the same interface
with a different URI. Re-putting a key does not rewrite the bytes: the key
is the content, so a second writer has nothing new to store.
"""

import re
from pathlib import Path
from typing import Protocol

from ipolens.config import Settings

_KEY = re.compile(r"^[a-f0-9]{64}$")


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> str: ...

    def get(self, key: str) -> bytes: ...

    def uri(self, key: str) -> str: ...


def _require_key(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise ValueError("storage key must be a sha256 hex digest")
    return key


class LocalObjectStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        digest = _require_key(key)
        path = (self.root / digest).resolve()
        if path.parent != self.root.resolve():
            raise ValueError("storage key escapes the blob directory")
        return path

    def uri(self, key: str) -> str:
        return f"local://{_require_key(key)}"

    def put(self, key: str, data: bytes, content_type: str) -> str:
        del content_type  # stored on the document row, not beside the bytes
        path = self._path(key)
        if path.exists():
            return self.uri(key)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
        return self.uri(key)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        return path.read_bytes()


class S3ObjectStore:
    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        endpoint_url: str | None,
        access_key: str | None,
        secret_key: str | None,
    ) -> None:
        import boto3

        self.bucket = bucket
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
        digest = _require_key(key)
        self.client.put_object(Bucket=self.bucket, Key=digest, Body=data, ContentType=content_type)
        return self.uri(digest)

    def get(self, key: str) -> bytes:
        digest = _require_key(key)
        response = self.client.get_object(Bucket=self.bucket, Key=digest)
        return response["Body"].read()


def build_store(settings: Settings) -> ObjectStore:
    if settings.storage_backend == "local":
        return LocalObjectStore(Path(settings.storage_local_path))
    if settings.storage_backend == "s3":
        if not settings.s3_bucket:
            raise RuntimeError("S3_BUCKET is required when STORAGE_BACKEND=s3")
        return S3ObjectStore(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key_id,
            secret_key=settings.s3_secret_access_key,
        )
    raise RuntimeError(f"unknown storage backend {settings.storage_backend}")
