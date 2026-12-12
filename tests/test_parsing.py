from pathlib import Path

import pytest

from ipolens.config import get_settings
from ipolens.errors import PermanentJobError
from ipolens.parsing import parse_pdf, resolve_page_text
from ipolens.sample_pdf import make_blank_pdf, make_text_pdf
from ipolens.storage import LocalObjectStore, build_store


class BoomOcr:
    name = "boom"

    def ocr_image(self, image_bytes: bytes) -> str:
        raise AssertionError("text pages must not call OCR")


class FakeOcr:
    name = "fake"

    def __init__(self) -> None:
        self.calls = 0

    def ocr_image(self, image_bytes: bytes) -> str:
        self.calls += 1
        return f"read {len(image_bytes)} bytes"


def test_text_pdf_keeps_page_numbers_and_skips_ocr():
    payload = make_text_pdf(
        [
            "Northwind Sensors Limited",
            "Offer price band\nSecond page",
        ]
    )
    pages = parse_pdf(payload, ocr=BoomOcr(), min_text_chars=8)
    assert [page.page_number for page in pages] == [1, 2]
    assert pages[0].extraction_method == "pdf_text"
    assert "Northwind Sensors" in pages[0].text
    assert pages[1].extraction_method == "pdf_text"
    assert "Second page" in pages[1].text
    assert pages[0].ocr_engine is None


def test_blank_page_is_no_text_rather_than_invented_text():
    pages = parse_pdf(make_blank_pdf(), ocr=BoomOcr(), min_text_chars=8)
    assert len(pages) == 1
    assert pages[0].extraction_method == "no_text"
    assert pages[0].text == ""
    assert pages[0].page_number == 1


def test_short_text_with_an_image_uses_the_ocr_engine():
    engine = FakeOcr()
    text, method = resolve_page_text("x", [b"image-bytes"], engine, min_text_chars=8)
    assert method == "ocr"
    assert engine.calls == 1
    assert "image-bytes" in text or "11" in text


def test_enough_text_wins_over_images():
    engine = FakeOcr()
    text, method = resolve_page_text("Northwind Sensors Limited", [b"img"], engine, min_text_chars=8)
    assert method == "pdf_text"
    assert text.startswith("Northwind")
    assert engine.calls == 0


def test_garbage_pdf_is_permanent():
    with pytest.raises(PermanentJobError):
        parse_pdf(b"%PDF-1.4\nthis is not a pdf", ocr=BoomOcr(), min_text_chars=8)


def test_local_store_is_content_addressed(tmp_path: Path):
    import hashlib

    from ipolens.errors import StorageIntegrityError

    store = LocalObjectStore(tmp_path)
    data = b"abc"
    key = hashlib.sha256(data).hexdigest()
    assert store.put(key, data, "application/pdf").endswith(key)
    stored = (tmp_path / key).stat()
    assert store.put(key, data, "application/pdf").endswith(key)
    assert (tmp_path / key).stat().st_mtime_ns == stored.st_mtime_ns
    assert store.get(key) == data
    with pytest.raises(StorageIntegrityError):
        store.put(key, b"different", "application/pdf")
    with pytest.raises(ValueError):
        store.put("../etc/passwd", b"x", "text/plain")


def test_s3_backend_requires_a_bucket():
    settings = get_settings().model_copy(update={"storage_backend": "s3", "s3_bucket": None})
    with pytest.raises(RuntimeError):
        build_store(settings)
