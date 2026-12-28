import re
from dataclasses import dataclass, field
from math import ceil, sqrt
from pathlib import Path
from threading import Lock

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app import ocr
from app.config import Settings
from app.extraction_schemas import Method, PageMetadata

PDFIUM_LOCK = Lock()
PDF_ERRORS = (PyPdfError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, OverflowError)


@dataclass
class ExtractedPage:
    metadata: PageMetadata
    text: str = ""
    confidence_values: list[float] = field(default_factory=list)


def usable_text(value: str) -> bool:
    # Reject blank or garbled pages and page-number-only native layers.
    words = re.findall(r"[A-Za-z]{2,}", value)
    return len(words) >= 3 and sum(map(len, words)) >= 12 and value.count("\ufffd") * 10 <= len(value)


def render_pdf_page(path: Path, index: int, settings: Settings) -> tuple[ocr.PreparedImage, float]:
    # PDFium's native library requires serialization even across different documents.
    with PDFIUM_LOCK, pdfium.PdfDocument(path, password="") as pdf:
        page = pdf[index]
        try:
            width, height = page.get_size()
            scale = ocr.bounded_scale(width, height, settings.ocr_pdf_dpi / 72, settings)
            if ceil(width * scale) * ceil(height * scale) > settings.ocr_max_image_pixels:
                # Reserve one pixel of rounding space per dimension.
                scale = min(scale, (sqrt(settings.ocr_max_image_pixels * width / height) - 1) / width,
                            (sqrt(settings.ocr_max_image_pixels * height / width) - 1) / height)
            if scale <= 0 or ceil(width * scale) * ceil(height * scale) > settings.ocr_max_image_pixels:
                raise ocr.PageFailure("RENDER_PIXEL_LIMIT")
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()
    return ocr.preprocess(image, settings, upscale=False), round(scale * 72, 1)


def recognize_page(path: Path, number: int, settings: Settings, native_characters: int | None,
                   *, recognizer=None) -> ExtractedPage:
    metadata = PageMetadata(page_number=number, method="ocr", usable=False, native_characters=native_characters)
    try:
        if native_characters is None:
            prepared = ocr.load_original_image(path, settings)
        else:
            prepared, metadata.rendered_dpi = render_pdf_page(path, number - 1, settings)
        with prepared.pixels as image:
            metadata.width_px, metadata.height_px = image.size
            content, scores = (recognizer or ocr.recognize)(image, settings, dark_bands=prepared.dark_bands)
        metadata.ocr_confidence = ocr.confidence_summary(scores)
        metadata.usable = usable_text(content)
        if not metadata.usable:
            metadata.error_code = "NO_USABLE_PAGE_TEXT"
        return ExtractedPage(metadata, content, scores)
    except ocr.PageFailure as error:
        metadata.error_code = error.code
    except (OSError, ValueError, Image.DecompressionBombError, pdfium.PdfiumError):
        metadata.error_code = "UNREADABLE_PAGE"
    return ExtractedPage(metadata)


def extract_pdf(path: Path, settings: Settings, *, recognizer=None) -> list[ExtractedPage]:
    with path.open("rb") as stream:
        try:
            pdf = PdfReader(stream, strict=True)
            if pdf.is_encrypted and not pdf.decrypt(""):
                raise ocr.PageFailure("ENCRYPTED_PDF")
            limit = settings.document_max_pdf_pages
            if pdf.root_object["/Pages"]["/Count"] > limit or len(pdf.pages) > limit:
                raise ocr.PageFailure("PDF_PAGE_LIMIT")
            if not pdf.pages:
                raise ocr.PageFailure("UNREADABLE_DOCUMENT")
        except PDF_ERRORS:
            raise ocr.PageFailure("UNREADABLE_DOCUMENT") from None

        pages = []
        for index in range(len(pdf.pages)):
            try:
                native = pdf.pages[index].extract_text(extraction_mode="layout").replace("\x00", "").strip()
            except PDF_ERRORS:
                native = ""
            if usable_text(native):
                page = ExtractedPage(PageMetadata(
                    page_number=index + 1, method="native_pdf", usable=True, native_characters=len(native),
                ), native)
            else:
                page = recognize_page(path, index + 1, settings, len(native), recognizer=recognizer)
            pages.append(page)
        return pages


def extract_pages(path: Path, mime_type: str, settings: Settings, *, recognizer=None) -> list[ExtractedPage]:
    if mime_type == "application/pdf":
        return extract_pdf(path, settings, recognizer=recognizer)
    if mime_type in {"image/png", "image/jpeg"}:
        return [recognize_page(path, 1, settings, None, recognizer=recognizer)]
    raise ocr.PageFailure("UNSUPPORTED_DOCUMENT_TYPE")


def extraction_method(pages: list[ExtractedPage]) -> Method:
    methods = {page.metadata.method for page in pages}
    if len(methods) > 1:
        return "mixed"
    return next(iter(methods), "unavailable")
