"""Per-page text from a PDF.

A page with enough embedded text is trusted as text. A page that is mostly
an image goes through the OCR engine. A page with neither is stored as
`no_text` — we do not invent characters. The OCR engine is an interface so
tests can substitute a fake and so Tesseract can be replaced later.
"""

import shutil
from dataclasses import dataclass
from io import BytesIO
from typing import Protocol

from pypdf import PdfReader

from ipolens.errors import PermanentJobError


@dataclass(frozen=True, slots=True)
class ParsedPage:
    page_number: int
    text: str
    extraction_method: str
    ocr_engine: str | None
    image_count: int
    width: float | None
    height: float | None

    @property
    def char_count(self) -> int:
        return len(self.text)


class OcrEngine(Protocol):
    name: str

    def ocr_image(self, image_bytes: bytes) -> str: ...


class TesseractOcrEngine:
    name = "tesseract"

    def ocr_image(self, image_bytes: bytes) -> str:
        if shutil.which("tesseract") is None:
            raise PermanentJobError("tesseract is not installed")
        try:
            import pytesseract
            from PIL import Image
        except ImportError as exc:
            raise PermanentJobError("ocr dependencies are not installed") from exc
        try:
            image = Image.open(BytesIO(image_bytes))
            return pytesseract.image_to_string(image) or ""
        except Exception as exc:
            raise PermanentJobError(f"ocr failed: {exc}") from exc


class DisabledOcrEngine:
    name = "disabled"

    def ocr_image(self, image_bytes: bytes) -> str:
        del image_bytes
        raise PermanentJobError("ocr is disabled")


def build_ocr(enabled: bool) -> OcrEngine:
    if enabled:
        return TesseractOcrEngine()
    return DisabledOcrEngine()


def resolve_page_text(
    text: str,
    images: list[bytes],
    ocr: OcrEngine,
    min_text_chars: int,
) -> tuple[str, str]:
    """Return (text, method) for one page.

    Method is `pdf_text`, `ocr`, or `no_text`. OCR is only called when the
    embedded text is too short and the page actually contains an image.
    """
    if len(text.strip()) >= min_text_chars:
        return text, "pdf_text"
    if not images:
        return "", "no_text"
    parts = [ocr.ocr_image(blob).strip() for blob in images]
    return "\n".join(part for part in parts if part), "ocr"


def _image_payloads(page: object) -> list[bytes]:
    images = getattr(page, "images", None)
    if not images:
        return []
    payloads: list[bytes] = []
    for image in images:
        data = getattr(image, "data", None)
        if data:
            payloads.append(data)
    return payloads


def _normalize(text: str) -> str:
    # Keep the character positions stable. Spans in later extraction refer to
    # this stored string, so we only drop NUL and unify newlines.
    return text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def parse_pdf(data: bytes, *, ocr: OcrEngine, min_text_chars: int) -> list[ParsedPage]:
    if not data.startswith(b"%PDF"):
        raise PermanentJobError("file is not a PDF")
    try:
        reader = PdfReader(BytesIO(data))
    except Exception as exc:
        raise PermanentJobError(f"unreadable PDF: {exc}") from exc
    if reader.is_encrypted:
        raise PermanentJobError("encrypted PDFs are not accepted")

    pages: list[ParsedPage] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            raw = page.extract_text() or ""
        except Exception as exc:
            raise PermanentJobError(f"failed to read page {index}: {exc}") from exc
        text = _normalize(raw)
        images = _image_payloads(page)
        try:
            box = page.mediabox
            width = float(box.width)
            height = float(box.height)
        except Exception:
            width = None
            height = None
        resolved, method = resolve_page_text(text, images, ocr, min_text_chars)
        pages.append(
            ParsedPage(
                page_number=index,
                text=resolved,
                extraction_method=method,
                ocr_engine=ocr.name if method == "ocr" else None,
                image_count=len(images),
                width=width,
                height=height,
            )
        )
    return pages
