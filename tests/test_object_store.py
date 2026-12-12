"""Content-addressed store: idempotent puts, tamper detection, chunk restore."""

import hashlib
from pathlib import Path

import pytest

from ipolens.errors import StorageIntegrityError
from ipolens.storage import LocalObjectStore


def _key(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_re_put_of_identical_bytes_does_not_overwrite(tmp_path: Path):
    store = LocalObjectStore(tmp_path)
    data = b"northwind prospectus bytes"
    key = _key(data)
    assert store.put(key, data, "application/pdf") == f"local://{key}"
    path = tmp_path / key
    before = path.stat()
    assert store.put(key, data, "application/pdf") == f"local://{key}"
    after = path.stat()
    assert after.st_ino == before.st_ino
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_size == before.st_size
    assert store.get(key) == data
    store.verify_integrity(key)


def test_a_different_payload_under_an_existing_hash_is_refused(tmp_path: Path):
    store = LocalObjectStore(tmp_path)
    data = b"original"
    key = _key(data)
    store.put(key, data, "application/pdf")
    with pytest.raises(StorageIntegrityError, match="sha256 of the bytes"):
        store.put(key, b"different", "application/pdf")
    assert store.get(key) == data


def test_a_key_that_is_not_the_payload_hash_is_refused(tmp_path: Path):
    store = LocalObjectStore(tmp_path)
    with pytest.raises(StorageIntegrityError, match="sha256 of the bytes"):
        store.put("ab" * 32, b"not-those-bytes", "application/pdf")
    assert list(tmp_path.iterdir()) == []


def test_corrupted_bytes_on_disk_fail_the_verified_read(tmp_path: Path):
    store = LocalObjectStore(tmp_path)
    data = b"intact prospectus"
    key = _key(data)
    store.put(key, data, "application/pdf")
    (tmp_path / key).write_bytes(b"tampered prospectus")
    with pytest.raises(StorageIntegrityError, match="failed integrity check"):
        store.get(key)
    with pytest.raises(StorageIntegrityError, match="failed integrity check"):
        store.verify_integrity(key)
    with pytest.raises(StorageIntegrityError):
        store.put(key, data, "application/pdf")


def test_chunked_store_verifies_and_restores_the_assembled_file(tmp_path: Path):
    store = LocalObjectStore(tmp_path, chunk_bytes=4)
    data = b"0123456789abcdefghij"
    key = _key(data)
    store.put(key, data, "application/pdf")
    manifest = tmp_path / f"{key}.manifest.json"
    chunk_dir = tmp_path / f"{key}.chunks"
    assert manifest.is_file()
    assert sorted(path.name for path in chunk_dir.iterdir()) == [
        "000000",
        "000001",
        "000002",
        "000003",
        "000004",
    ]
    store.verify_integrity(key)
    assert store.get(key) == data

    assembled = tmp_path / key
    before = (chunk_dir / "000000").stat()
    assert store.put(key, data, "application/pdf") == f"local://{key}"
    assert (chunk_dir / "000000").stat().st_mtime_ns == before.st_mtime_ns

    assembled.unlink()
    store.verify_integrity(key)
    assert store.get(key) == data
    assert assembled.read_bytes() == data

    (chunk_dir / "000002").write_bytes(b"XXXX")
    with pytest.raises(StorageIntegrityError, match="chunk 2"):
        store.get(key)
    with pytest.raises(StorageIntegrityError, match="chunk 2"):
        store.verify_integrity(key)


def test_a_corrupt_assembled_file_is_not_hidden_by_good_chunks(tmp_path: Path):
    store = LocalObjectStore(tmp_path, chunk_bytes=8)
    data = b"abcdefghijklmnop"
    key = _key(data)
    store.put(key, data, "application/pdf")
    (tmp_path / key).write_bytes(b"XXXXXXXXXXXXXXXX")
    with pytest.raises(StorageIntegrityError, match="assembled object"):
        store.get(key)
    with pytest.raises(StorageIntegrityError, match="assembled object"):
        store.verify_integrity(key)
