from datetime import date
from pathlib import Path

import httpx
from streamlit.testing.v1 import AppTest

from invoice_ui import app
from invoice_ui.analytics import export_csv
from invoice_ui.api import InvoiceApi

MAIN = Path(__file__).resolve().parents[1] / "main.py"


def analytics_payload(empty=False):
    value = {"currency": "LKR", "invoice_count": 1, "invoice_value": "10.50", "average_invoice_value": "10.50",
             "approved_count": 1, "approved_invoice_value": "10.50", "pending_approval_count": 0, "pending_approval_invoice_value": "0"}
    timing = {"samples": 0, "average": None, "median": None} if empty else {"samples": 1, "average": 100, "median": 100}
    return {"scope": {"date_basis": "document_received_at"}, "documents": {"total": 0 if empty else 1,
            "by_status": {} if empty else {"APPROVED": 1}},
            "financials": {"by_currency": [] if empty else [value], "excluded_ready_documents": 0,
                           "by_vendor": [] if empty else [value | {"vendor_name": "Test Vendor"}],
                           "by_month": [] if empty else [value | {"invoice_month": "2026-07-01"}]},
            "extraction": {"attempted_documents": 0 if empty else 1, "successful_documents": 0 if empty else 1,
                           "success_rate": None if empty else 1.0, "processing_ms": timing,
                           "by_method": [] if empty else [{"method": "native_pdf", "documents": 1, "processing_ms": timing}]},
            "review": {"needs_review": 0, "documents_with_open_review_issues": 0, "active_issues": []},
            "duplicates": {"exact_upload_events": 1},
            "approvals": {"pending_documents": 0, "by_decision": {"APPROVED": {"decisions": 0 if empty else 1,
                                                                                "turnaround_seconds": timing}}},
            "notifications": {"terminal_delivery_rate": None if empty else 1, "delivery_attempts": 1,
                              "retried_notifications": 0, "by_state": {} if empty else {"SENT": 1}}}


def test_analytics_page_renders_charts_exports_and_filters(monkeypatch):
    seen = []

    def backend(request):
        if request.url.path.endswith("/analytics/vendors"):
            return httpx.Response(200, json=[{"id": "vendor-id", "canonical_name": "Test Vendor"}])
        if request.url.path.endswith("/analytics/summary"):
            seen.append(request.url.params)
            return httpx.Response(200, json=analytics_payload("date_from" in request.url.params))
        return httpx.Response(503, json={"error": {"code": "TEST_ONLY", "message": "Analytics mock only"}})

    monkeypatch.setattr(app, "make_api", lambda: InvoiceApi("http://api:8000", transport=httpx.MockTransport(backend)))
    test = AppTest.from_file(str(MAIN)).run()
    test.sidebar.radio[0].set_value("Analytics").run()
    assert not test.exception and not test.error
    assert {item.label: item.value for item in test.metric}["Approved invoice value"] == "LKR 10.50"
    assert test.get("vega_lite_chart") and len(test.get("download_button")) == 2
    test.date_input[0].set_value(date(2026, 7, 1)).run()
    assert seen[-1]["date_from"] == "2026-07-01"
    assert not test.exception and any("No documents match" in note.value for note in test.info)


def test_analytics_page_handles_backend_error_and_csv_preserves_cents(monkeypatch):
    def backend(request):
        if request.url.path.endswith("/analytics/vendors"):
            return httpx.Response(200, json=[])
        return httpx.Response(503, json={"error": {"code": "DATABASE_UNAVAILABLE", "message": "Database unavailable"}})

    monkeypatch.setattr(app, "make_api", lambda: InvoiceApi("http://api:8000", transport=httpx.MockTransport(backend)))
    test = AppTest.from_file(str(MAIN)).run()
    test.sidebar.radio[0].set_value("Analytics").run()
    assert not test.exception and "DATABASE_UNAVAILABLE" in test.error[0].value
    assert "'@Example,0.30" in export_csv([{"vendor": "@Example", "amount": "0.30"}]).decode("utf-8-sig")
