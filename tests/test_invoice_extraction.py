from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from io import BytesIO
from shutil import which
from threading import Event
from uuid import UUID, uuid4

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import func, select, update

from app import extraction_service, ocr
from app.config import Settings
from app.extraction_schemas import PageMetadata
from app.invoice_parser import parse_date, parse_invoice, read_amount
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice, InvoiceLineItem
from app.text_extraction import ExtractedPage, extract_pages
from scripts.evaluate_extraction import read_snapshots
from scripts.generate_fixtures import raster_pages
from scripts.invoice_layouts import embed_scan
from tests.test_document_ingestion import TEST_DB, URL, assert_error, client, storage_root, test_engine, upload

TEXT = """TAX INVOICE
Vendor: Cedar Lantern Supplies
Invoice number: CS-478
Issue date: 01/03/2025
Due date: 21 Mar 2025
Currency: LKR
Description                     Qty       Unit price       Net LKR     Tax LKR
01  Drawing sheets              2         10.50            21.00       1.05
Subtotal: LKR 21.00
Tax amount: LKR 1.05
Grand total: LKR 99.99"""


def sample_pdf(text=TEXT) -> bytes:
    target = BytesIO()
    canvas = Canvas(target, invariant=1)
    canvas.setFont("Courier", 11)
    for index, line in enumerate(text.splitlines()):
        canvas.drawString(35, 790 - 25 * index, line)
    canvas.save()
    return target.getvalue()


@pytest.fixture
def settings():
    return Settings(postgres_db="unused", postgres_user="unused", postgres_password="unused")


def test_native_pdf_extracts_header_line_and_printed_total(tmp_path, settings):
    path = tmp_path / "example.pdf"
    path.write_bytes(sample_pdf())
    pages = extract_pages(path, "application/pdf", settings)
    result = parse_invoice(pages)
    assert result.extraction_method == "native_pdf"
    assert result.header.invoice_number == "CS-478"
    assert result.header.extracted_vendor_name == "Cedar Lantern Supplies"
    assert result.header.due_date == date(2025, 3, 21)
    assert result.header.total_amount == Decimal("99.99")
    assert result.line_items[0].model_dump() == {
        "line_number": 1, "description": "Drawing sheets", "quantity": Decimal("2"),
        "unit_price": Decimal("10.50"), "net_line_amount": Decimal("21.00"), "line_tax_amount": Decimal("1.05"),
    }
    assert result.field_provenance["total_amount"].page_number == 1


def test_decimal_dates_missing_and_ambiguous_headers():
    assert parse_date("05.06.2025") == date(2025, 6, 5)
    assert parse_date("2025-02-30") is None
    assert read_amount("LKR 1,023.40") == (Decimal("1023.40"), "LKR")
    assert read_amount("LKR 1,O23.40")[0] is None
    page = ExtractedPage(PageMetadata(page_number=1, method="native_pdf", usable=True),
                         "Invoice number: \nInvoice date: 2025-06-05\nDue date: 2025-06-01\nTotal: 99\nTotal: 98")
    result = parse_invoice([page])
    assert result.header.invoice_number is None and result.header.total_amount is None
    assert "MISSING_FIELD:invoice_number" in result.warnings
    assert "AMBIGUOUS_FIELD:total_amount" in result.warnings
    assert result.header.due_date < result.header.invoice_date
    assert result.header.currency is None


@pytest.mark.skipif(not which("tesseract"), reason="Run real OCR tests inside the API container")
@pytest.mark.parametrize("kind", ["png", "jpeg", "scanned", "mixed"])
def test_real_ocr_images_scans_and_mixed_pages(tmp_path, settings, kind):
    content = sample_pdf()
    path = tmp_path / "source"
    pages = raster_pages(content)
    if kind in {"png", "jpeg"}:
        options = {"quality": 89} if kind == "jpeg" else {}
        pages[0].save(path, format=kind.upper(), **options)
        mime = f"image/{kind}"
    else:
        scanned = embed_scan(pages)
        mime = "application/pdf"
        if kind == "mixed":
            writer = PdfWriter()
            first = sample_pdf(TEXT.replace("Drawing sheets", "Canvas sheets"))
            for data in (first, scanned):
                writer.add_page(PdfReader(BytesIO(data)).pages[0])
            writer.write(path)
        else:
            path.write_bytes(scanned)
    results = extract_pages(path, mime, settings)
    payload = parse_invoice(results)
    assert payload.extraction_method == ("mixed" if kind == "mixed" else "ocr")
    assert payload.header.invoice_number == "CS-478", results[-1].text
    assert payload.ocr_confidence.word_count > 0
    assert results[-1].metadata.width_px <= settings.ocr_max_image_side
    assert results[-1].metadata.width_px * results[-1].metadata.height_px <= settings.ocr_max_image_pixels
    assert [page.page_number for page in payload.pages] == list(range(1, len(results) + 1))
    assert payload.line_items[-1].description == "Drawing sheets"
    if kind == "mixed":
        assert [page.metadata.method for page in results] == ["native_pdf", "ocr"]
        assert [item.description for item in payload.line_items] == ["Canvas sheets", "Drawing sheets"]


def test_ocr_confidence_filters_invalid_values_and_timeout_is_safe(monkeypatch, settings):
    data = {
        "text": ["A", "B", "C", "D"], "conf": ["-1", "92", "nan", "104"],
        "block_num": [1] * 4, "par_num": [1] * 4, "line_num": [1] * 4,
        "left": [0, 10, 20, 30], "top": [0] * 4, "width": [9] * 4, "height": [9] * 4,
    }
    monkeypatch.setattr(ocr.pytesseract, "image_to_data", lambda *args, **kwargs: data)
    result, values = ocr.recognize(Image.new("L", (60, 60)), settings)
    assert result == "A B C D" and values == [92.0]

    def timeout(*args, **kwargs):
        raise RuntimeError("Tesseract process timeout: private-input-detail")

    monkeypatch.setattr(ocr.pytesseract, "image_to_data", timeout)
    with pytest.raises(ocr.PageFailure, match="^OCR_TIMEOUT$"):
        ocr.recognize(Image.new("L", (60, 60)), settings)


@pytest.fixture
def extraction_engine(test_engine, monkeypatch):
    monkeypatch.setattr(extraction_service, "get_engine", lambda: test_engine)
    return test_engine


def register(client, data=None, filename="invoice.pdf"):
    result = upload(client, sample_pdf() if data is None else data, filename)
    assert result.status_code == 201, result.text
    return result.json()["document_id"]


def test_extraction_persists_and_repeated_request_is_idempotent(client, extraction_engine):
    document_id = register(client)
    path = f"{URL}/{document_id}"
    assert_error(client.get(f"{path}/extraction"), 404, "EXTRACTION_NOT_FOUND")
    response = client.post(f"{path}/extract")
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["status"] == "EXTRACTED" and first["header"]["total_amount"] == "99.99"
    assert client.post(f"{path}/extract").json() == first
    latest = client.get(f"{path}/extraction").json()
    assert latest["candidate_invoice"]["vendor_id"] is None
    assert latest["candidate_invoice"]["header"]["total_amount"] == "99.99"
    with extraction_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(ExtractionAttempt)) == 1
        assert connection.scalar(select(func.count()).select_from(Invoice)) == 1
        assert connection.scalar(select(func.count()).select_from(InvoiceLineItem)) == 1
        assert "Grand total" in connection.scalar(select(ExtractionAttempt.raw_text))
        assert set(connection.scalars(select(AuditEvent.event_type))) == {
            "DOCUMENT_RECEIVED", "EXTRACTION_STARTED", "EXTRACTION_COMPLETED",
        }
    with extraction_engine.begin() as connection:
        digest = connection.scalar(select(Document.sha256))
        connection.execute(update(Invoice).values(total_amount=Decimal("22.05")))
        snapshots = read_snapshots(connection, TEST_DB, [digest])
        assert snapshots[digest].payload["header"]["total_amount"] == "99.99"


def test_parser_opt_in_only_changes_new_attempts(client, extraction_engine, monkeypatch):
    first = register(client)
    baseline = client.post(f"{URL}/{first}/extract").json()
    assert baseline["parser_version"] == "1.0.0"

    monkeypatch.setenv("EXTRACTION_PARSER_VERSION", "1.1.0-candidate.1")
    second = register(client, sample_pdf("TAX INVOICE\nCedar Lantern Supplies\nTotal: LKR 77.00"))
    candidate = client.post(f"{URL}/{second}/extract").json()
    assert candidate["parser_version"] == "1.1.0-candidate.1"
    assert candidate["header"]["total_amount"] == "77.00"
    assert client.post(f"{URL}/{first}/extract").json() == baseline
    with extraction_engine.connect() as connection:
        versions = connection.scalars(select(ExtractionAttempt.structured_output["parser_version"].as_string()))
        assert sorted(versions) == ["1.0.0", "1.1.0-candidate.1"]


def test_missing_source_is_failed_and_requires_explicit_retry(client, storage_root, extraction_engine):
    document_id = register(client)
    path = f"{URL}/{document_id}"
    original = next(storage_root.rglob("*.pdf"))
    content = original.read_bytes()
    original.unlink()
    assert_error(client.post(f"{path}/extract"), 503, "SOURCE_UNAVAILABLE")
    failure = client.get(f"{path}/extraction").json()
    assert failure["status"] == "FAILED" and failure["attempt_state"] == "failed"
    assert failure["candidate_invoice"] is None
    assert_error(client.post(f"{path}/extract"), 409, "EXTRACTION_RETRY_REQUIRED")
    original.write_bytes(content)
    retry = client.post(f"{path}/extract", params={"retry": True}).json()
    assert retry["status"] == "EXTRACTED" and retry["extraction_attempt_id"] != failure["extraction_attempt_id"]
    with extraction_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(ExtractionAttempt)) == 2
        assert "EXTRACTION_FAILED" in set(connection.scalars(select(AuditEvent.event_type)))


def test_ocr_timeout_records_failed_status_without_creating_candidate(client, extraction_engine, monkeypatch):
    binary = BytesIO()
    Image.new("RGB", (60, 60)).save(binary, format="PNG")
    document_id = register(client, binary.getvalue(), "invoice.png")

    def timeout(*args, **kwargs):
        raise RuntimeError("Tesseract process timeout")

    monkeypatch.setattr(ocr.pytesseract, "image_to_data", timeout)
    assert_error(client.post(f"{URL}/{document_id}/extract"), 422, "OCR_TIMEOUT")
    result = client.get(f"{URL}/{document_id}/extraction").json()
    assert result["status"] == "FAILED" and result["pages"][0]["error_code"] == "OCR_TIMEOUT"
    assert result["candidate_invoice"] is None


def test_processing_claim_is_committed_before_extraction_and_blocks_racing_request(client, extraction_engine, monkeypatch):
    document_id = register(client)
    path = f"{URL}/{document_id}"
    proceed = Event()
    entered = Event()
    real_extract = extraction_service.extract_pages

    def hold(*args):
        entered.set()
        if not proceed.wait(timeout=12):
            raise RuntimeError("Test timeout")
        return real_extract(*args)

    monkeypatch.setattr(extraction_service, "extract_pages", hold)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(client.post, f"{path}/extract")
        try:
            assert entered.wait(timeout=10)
            assert client.get(f"{path}/extraction").json()["attempt_state"] == "processing"
            assert_error(client.post(f"{path}/extract"), 409, "EXTRACTION_IN_PROGRESS")
        finally:
            proceed.set()
        assert pending.result(timeout=10).status_code == 200


def test_incomplete_document_is_extracted_and_approved_is_immutable(client, extraction_engine):
    document_id = register(client, sample_pdf("TAX INVOICE\nCedar Lantern Supplies\nTotal: LKR 77.00"))
    path = f"{URL}/{document_id}"
    result = client.post(f"{path}/extract").json()
    assert result["status"] == "EXTRACTED" and result["header"]["invoice_number"] is None
    assert result["header"]["total_amount"] == "77.00"
    with extraction_engine.begin() as connection:
        connection.execute(update(Document).where(Document.id == UUID(document_id)).values(status=DocumentStatus.APPROVED))
    assert_error(client.post(f"{path}/extract", params={"retry": True}), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    assert_error(client.post(f"{URL}/{uuid4()}/extract"), 404, "DOCUMENT_NOT_FOUND")
