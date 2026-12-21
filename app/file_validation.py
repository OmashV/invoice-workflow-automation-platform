import logging
from pathlib import Path, PureWindowsPath
from unicodedata import category

from PIL import Image
from pypdf import PdfReader
from pypdf.errors import DependencyError, PyPdfError
from pypdf.generic import ArrayObject, StreamObject

from app.config import Settings
from app.document_errors import DocumentError

EXTENSION_TYPES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
}
CANONICAL_EXTENSIONS = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg"}
SIGNATURES = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))

# Parser diagnostics can quote untrusted contents. The API logs its own safe error codes.
pdf_logger = logging.getLogger("pypdf")
pdf_logger.addHandler(logging.NullHandler())
pdf_logger.propagate = False


def validate_filename(filename: str | None) -> str:
    if (
        not filename or filename.strip() != filename or filename in {".", ".."}
        or any(char in '/\\<>:"|?*' or category(char).startswith("C") for char in filename)
        or len(filename.encode("utf-8")) > 255 or filename.endswith(".")
        or PureWindowsPath(filename).is_reserved()
    ):
        raise DocumentError(400, "INVALID_FILENAME", "Provide a plain filename without path or control characters.")
    return filename


def attachment_filename(filename: str, content_type: str) -> str:
    try:
        return validate_filename(filename)
    except DocumentError:
        return f"document{CANONICAL_EXTENSIONS[content_type]}"


def file_size_error() -> DocumentError:
    return DocumentError(413, "FILE_TOO_LARGE", "The uploaded file exceeds the configured size limit.")


def validation_type(filename: str) -> str:
    content_type = EXTENSION_TYPES.get(Path(filename).suffix.lower())
    if content_type is None:
        raise DocumentError(415, "UNSUPPORTED_FORMAT", "Supported formats are PDF, PNG, JPG, and JPEG.")
    return content_type


def validate_file(path: Path, expected_type: str, settings: Settings) -> None:
    with path.open("rb") as stream:
        header = stream.read(8)
    if not header:
        raise DocumentError(400, "EMPTY_FILE", "The uploaded file is empty.")
    detected = next((mime for signature, mime in SIGNATURES if header.startswith(signature)), None)
    if detected is None:
        raise DocumentError(415, "UNSUPPORTED_FORMAT", "The file does not have a supported document signature.")
    if detected != expected_type:
        raise DocumentError(415, "FILE_TYPE_MISMATCH", "The filename extension does not match the file contents.")

    if detected == "application/pdf":
        verify_pdf(path, settings.document_max_pdf_pages)
    else:
        verify_image(path, "PNG" if detected == "image/png" else "JPEG", settings.document_max_image_pixels)


def verify_pdf(path: Path, max_pages: int) -> None:
    page_limit = DocumentError(413, "PDF_PAGE_LIMIT", "The PDF exceeds the configured page limit.")
    encrypted = DocumentError(422, "ENCRYPTED_PDF", "The PDF cannot be opened without a password.")
    with path.open("rb") as stream:
        try:
            pdf = PdfReader(stream, strict=True)
            if pdf.is_encrypted and not pdf.decrypt(""):
                raise encrypted
            if pdf.root_object["/Pages"]["/Count"] > max_pages or len(pdf.pages) > max_pages:
                raise page_limit
            if not pdf.pages:
                raise ValueError("Empty page tree")
            for page in pdf.pages:
                if page.get("/Type") != "/Page" or page.mediabox.width <= 0 or page.mediabox.height <= 0:
                    raise ValueError("Invalid page")
                if "/Contents" in page:
                    content = page["/Contents"]
                    streams = content if isinstance(content, ArrayObject) else [content]
                    if not all(isinstance(item.get_object(), StreamObject) for item in streams):
                        raise ValueError("Invalid page stream")
        except (DependencyError, NotImplementedError):
            raise encrypted from None
        except (PyPdfError, ValueError, KeyError, TypeError, IndexError, AttributeError,
                OverflowError, RecursionError, EOFError):
            raise DocumentError(422, "INVALID_PDF", "The PDF is malformed or unreadable.") from None


def verify_image(path: Path, image_format: str, max_pixels: int) -> None:
    pixel_limit = DocumentError(413, "IMAGE_PIXEL_LIMIT", "The image exceeds the configured pixel limit.")
    try:
        with Image.open(path, formats=[image_format]) as image:
            if image.width * image.height > max_pixels:
                raise pixel_limit
            image.verify()
        with Image.open(path, formats=[image_format]) as image:
            decoded_pixels = 0
            for frame in range(getattr(image, "n_frames", 1)):
                image.seek(frame)
                decoded_pixels += image.width * image.height
                if decoded_pixels > max_pixels:
                    raise pixel_limit
                image.load()
    except Image.DecompressionBombError:
        raise pixel_limit from None
    except (FileNotFoundError, PermissionError):
        raise
    except (OSError, SyntaxError, ValueError, EOFError, OverflowError, IndexError, TypeError):
        raise DocumentError(422, "INVALID_IMAGE", "The image is malformed or unreadable.") from None
