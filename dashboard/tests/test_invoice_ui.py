import json
from io import BytesIO
from pathlib import Path

import httpx
import pandas as pd
import pytest
from PIL import Image
from streamlit.testing.v1 import AppTest

from invoice_ui import app, pages
from invoice_ui.api import ApiError, InvoiceApi
from invoice_ui.queues import LINE_FIELDS, replacement_lines

MAIN = Path(__file__).resolve().parents[1] / "main.py"
DOC = "e1170810-c5b9-41b8-91de-fc46574af771"
PEER = "07e6e150-704f-41ff-909c-b19304d6abdb"
STAMP = "2026-12-28T10:00:00Z"
HEADER = {"invoice_number": "TEST-001", "extracted_vendor_name": "Example Supplies", "invoice_date": "2026-12-01",
          "due_date": "2026-12-15", "currency": "LKR", "subtotal": "10.00", "tax_amount": "0.00", "total_amount": "11.00"}
LINES = [{"line_number": 1, "description": "Synthetic item", "quantity": "1", "unit_price": "10.00",
          "net_line_amount": "10.00", "line_tax_amount": "0.00"}]


def test_api_client_uses_local_rest_requests_and_reads_error_envelope():
    def handle(request):
        assert request.url.host == "api" and request.url.path.startswith("/api/v1/documents")
        if request.method == "POST" and request.url.path == "/api/v1/documents":
            assert "multipart/form-data" in request.headers["content-type"]
            assert b'filename="invoice.pdf"' in request.read()
            return httpx.Response(201, json={"document_id": DOC, "is_duplicate": False})
        return httpx.Response(409, json={"error": {"code": "SELF_APPROVAL_FORBIDDEN", "message": "Use a different approver."}})

    with InvoiceApi("http://api:8000", transport=httpx.MockTransport(handle)) as api:
        assert api.upload("invoice.pdf", b"synthetic", "application/pdf")["document_id"] == DOC
        with pytest.raises(ApiError, match="Use a different approver") as error:
            api.decide(DOC, {"decision": "APPROVED"})
        assert error.value.status == 409 and error.value.code == "SELF_APPROVAL_FORBIDDEN"


@pytest.fixture
def mock_api(monkeypatch):
    activity = {"status": "NEEDS_REVIEW", "writes": [], "duplicates": False}
    image = BytesIO()
    Image.new("RGB", (12, 16), "white").save(image, format="PNG")

    def doc(identifier=DOC):
        return {"document_id": identifier, "original_filename": "work.pdf" if identifier == DOC else "copy.pdf", "status": activity["status"],
                "sha256": "a" * 64, "file_size": 500, "content_type": "application/pdf", "received_at": STAMP}

    def review(identifier=DOC):
        issues = [{"id": "warning-id", "issue_code": "LOW_OCR_CONFIDENCE", "severity": "WARNING", "affected_field": "total_amount",
                   "message": "Check the printed total", "related_document_ids": []}]
        if activity["duplicates"]:
            issues.append({"id": "duplicate-id", "issue_code": "BUSINESS_DUPLICATE", "severity": "ERROR", "affected_field": "invoice_number",
                           "message": "Concurrent duplicate candidate", "related_document_ids": [PEER]})
        return {"document": doc(identifier), "review_version": 7, "candidate_invoice": {"header": HEADER, "line_items": LINES},
                "extraction": {"header": HEADER, "line_items": LINES, "warnings": ["Check OCR"], "extraction_method": "ocr",
                               "parser_version": "1.0.0", "ocr_confidence": {"mean": 83.5, "word_count": 45}}, "issues": issues}

    def handle(request):
        path = request.url.path.removeprefix("/api/v1/")
        if request.method == "PATCH":
            update = json.loads(request.read())
            activity["writes"].append((path, update))
            return httpx.Response(200, json={"document": dict(doc(), status="VALIDATED"), "issues": []})
        if request.method == "POST" and path.endswith("/decision"):
            data = json.loads(request.read())
            activity["writes"].append((path, data))
            if data["approver"] == "Submitter":
                return httpx.Response(409, json={"error": {"code": "SELF_APPROVAL_FORBIDDEN", "message": "Choose another approver."}})
            return httpx.Response(200, json={"status": data["decision"]})
        if request.method == "POST" and path.endswith("/resolve-duplicate"):
            activity["writes"].append((path, json.loads(request.read())))
            return httpx.Response(200, json={"status": "VALIDATED"})
        if request.method == "POST" and path == "documents":
            activity["writes"].append((path, request.read()))
            duplicate = b'duplicate.pdf' in activity["writes"][-1][1]
            return httpx.Response(200 if duplicate else 201, json={"is_duplicate": duplicate, "status": "RECEIVED", "document_id": DOC})
        if path == "overview":
            return httpx.Response(200, json={"total_documents": 48, "successful_extractions": 46,
                                             "status_counts": {"NEEDS_REVIEW": 16, "PENDING_APPROVAL": 29, "APPROVED": 1, "REJECTED": 1}})
        if path in {"audit/events", "notifications"}:
            return httpx.Response(200, json={"items": []})
        if path in {"review/queue", "documents"}:
            return httpx.Response(200, json={"items": [doc()]})
        if path.endswith("/approvals"):
            return httpx.Response(200, json={"status": activity["status"], "submission": {"submitter": "Submitter", "created_at": STAMP}})
        if path.endswith("/review"):
            return httpx.Response(200, json=review(path.split("/")[1]))
        if path.endswith("/preview"):
            return httpx.Response(200, content=image.getvalue(), headers={"X-Document-Pages": "1"})
        if path.endswith("/extraction"):
            result = review()
            return httpx.Response(200, json={**result["extraction"], "candidate_invoice": result["candidate_invoice"]})
        if path.startswith("documents/") and path.count("/") == 1:
            return httpx.Response(200, json=doc(path.split("/")[1]))
        raise AssertionError(f"Unexpected mocked request {request.method} {path}")

    monkeypatch.setattr(app, "make_api", lambda: InvoiceApi("http://api:8000", transport=httpx.MockTransport(handle)))
    return activity


def open_page(name):
    test = AppTest.from_file(str(MAIN)).run()
    test.sidebar.radio[0].set_value(name).run()
    assert not test.exception
    return test


def by_label(widgets, label):
    return next(widget for widget in widgets if widget.label == label)


def test_overview_renders_live_metrics_and_read_pages_load(mock_api):
    test = open_page("Overview")
    assert {metric.label: metric.value for metric in test.metric}["Total documents"] == "48"
    for page in ("Document Management", "Audit History", "Notifications"):
        test.sidebar.radio[0].set_value(page).run()
        assert not test.exception


def test_upload_streamlit_form_posts_new_and_duplicate_files(mock_api, monkeypatch):
    class Uploaded(BytesIO):
        type = "application/pdf"
        size = 4

        def __init__(self, name):
            super().__init__(b"demo")
            self.name = name

    monkeypatch.setattr(pages.st, "file_uploader", lambda *args, **kwargs: [Uploaded("new.pdf"), Uploaded("duplicate.pdf")])
    test = open_page("Upload Invoices")
    by_label(test.button, "Upload invoices").click().run()
    assert not test.exception
    assert len(mock_api["writes"]) == 2
    assert any("Exact duplicate" in frame.value.to_string() for frame in test.dataframe)
    assert "intake queue" in test.success[0].value


def test_review_streamlit_form_submits_versioned_corrections(mock_api):
    test = open_page("Human Review Queue")
    by_label(test.text_input, "Total").set_value("10.00")
    by_label(test.text_input, "Reviewer identity").set_value("Reviewer Example")
    by_label(test.text_area, "Correction reason").set_value("Compared with the original")
    by_label(test.button, "Save and revalidate").click().run()
    assert not test.exception
    path, payload = mock_api["writes"][-1]
    assert path == f"documents/{DOC}/review"
    assert payload == {"expected_version": 7, "reviewer": "Reviewer Example", "reason": "Compared with the original",
                       "fields": {"total_amount": "10.00"}}
    assert "Validated" in test.success[0].value


def test_review_duplicate_resolution_uses_selected_canonical_and_group(mock_api):
    mock_api["duplicates"] = True
    test = open_page("Human Review Queue")
    by_label(test.selectbox, "Canonical invoice").set_value(PEER).run()
    by_label(test.text_input, "Duplicate reviewer identity").set_value("Reviewer Example")
    by_label(test.text_area, "Duplicate resolution reason").set_value("Compared originals")
    by_label(test.checkbox, "I compared the original attachments and confirm this selection.").check()
    by_label(test.button, "Confirm duplicate copies").click().run()
    assert not test.exception
    path, payload = mock_api["writes"][-1]
    assert path == f"documents/{PEER}/resolve-duplicate"
    assert payload["duplicate_document_ids"] == [DOC] and payload["expected_version"] == 7
    assert "Duplicate copies archived" in test.success[0].value


def test_line_editor_preserves_decimal_strings_and_detects_missing_line_number():
    frame = pd.DataFrame(LINES, columns=LINE_FIELDS)
    assert replacement_lines(frame) == LINES
    frame.loc[0, "line_number"] = None
    with pytest.raises(ValueError, match="line number"):
        replacement_lines(frame)


def test_approval_streamlit_form_surfaces_backend_conflict_and_submits_human_decision(mock_api):
    mock_api["status"] = "PENDING_APPROVAL"
    test = open_page("Approval Queue")
    by_label(test.selectbox, "Decision").set_value("APPROVED")
    by_label(test.text_input, "Approver identity").set_value("Submitter")
    by_label(test.text_area, "Decision comment").set_value("Checked the invoice")
    by_label(test.button, "Record decision").click().run()
    assert not test.exception
    assert "SELF_APPROVAL_FORBIDDEN" in test.error[0].value
    by_label(test.text_input, "Approver identity").set_value("Reviewer Example")
    by_label(test.button, "Record decision").click().run()
    assert not test.exception
    path, payload = mock_api["writes"][-1]
    assert path == f"documents/{DOC}/decision" and payload == {"approver": "Reviewer Example", "comment": "Checked the invoice",
                                                               "decision": "APPROVED"}
    assert "Decision recorded" in test.success[0].value
