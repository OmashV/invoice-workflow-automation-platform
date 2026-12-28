from io import BytesIO
from math import isfinite
from pathlib import Path

import pypdfium2 as pdfium

from app.document_errors import DocumentError
from app.text_extraction import PDFIUM_LOCK

PREVIEW_SIDE = 1200


def preview_pdf(path: Path, page_number: int, max_pages: int) -> tuple[bytes, int]:
    try:
        with PDFIUM_LOCK, pdfium.PdfDocument(path, password="") as pdf:
            page_count = len(pdf)
            if page_count > max_pages:
                raise DocumentError(422, "PREVIEW_PAGE_LIMIT", "The PDF exceeds the preview page limit.")
            if page_number > page_count:
                raise DocumentError(404, "PREVIEW_PAGE_NOT_FOUND", "That page does not exist in the original PDF.")
            page = pdf[page_number - 1]
            try:
                width, height = page.get_size()
                if not all(isfinite(value) and value > 0 for value in (width, height)):
                    raise ValueError("Invalid PDF page dimensions")
                bitmap = page.render(scale=min(2, (PREVIEW_SIDE - 1) / max(width, height)))
                try:
                    with BytesIO() as stream, bitmap.to_pil() as image:
                        image.save(stream, format="PNG")
                        return stream.getvalue(), page_count
                finally:
                    bitmap.close()
            finally:
                page.close()
    except (pdfium.PdfiumError, ValueError, OverflowError):
        raise DocumentError(422, "PREVIEW_UNAVAILABLE", "The original PDF page could not be rendered.") from None
