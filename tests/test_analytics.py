from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import analytics_routes
from app.config import Settings
from app.models import (
    ApprovalDecision, ApprovalRequest, AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice,
    InvoiceLineItem, Notification, NotificationState, NotificationType, Vendor,
)
from scripts.verify_analytics import compare, independent_report
from tests.test_business_validation import new_candidate, post_validation, validation_engine
from tests.test_document_ingestion import TEST_DB, assert_error, client, storage_root, test_engine
from tests.test_review_workflow import decide, submit, workflow_engine

URL = "/api/v1/analytics/summary"


@pytest.fixture
def analytics_engine(workflow_engine, monkeypatch):
    monkeypatch.setattr(analytics_routes, "get_engine", lambda: workflow_engine)
    return workflow_engine


def read(client, **filters):
    response = client.get(URL, params=filters)
    assert response.status_code == 200, response.text
    return response.json()


def validate_value(client, engine, number, value, *, currency="LKR"):
    amount = Decimal(value)
    doc_id, _ = new_candidate(engine, invoice_number=number, currency=currency, subtotal=amount,
                              tax_amount=Decimal("0.00"), total_amount=amount)
    with engine.begin() as connection:
        invoice_id = connection.scalar(select(Invoice.id).where(Invoice.document_id == doc_id))
        connection.execute(update(InvoiceLineItem).where(InvoiceLineItem.invoice_id == invoice_id).values(
            quantity=Decimal("1"), unit_price=amount, net_line_amount=amount, line_tax_amount=Decimal("0.00"),
        ))
    assert post_validation(client, doc_id)["status"] == "VALIDATED"
    return doc_id


def test_decimal_financial_metrics_keep_approved_pending_and_currencies_separate(client, analytics_engine, monkeypatch):
    approved = validate_value(client, analytics_engine, "VALUE-APPROVED", "0.10")
    pending = validate_value(client, analytics_engine, "VALUE-PENDING", "0.20")
    assert submit(client, approved).status_code == 200
    assert decide(client, approved).status_code == 200
    assert submit(client, pending).status_code == 200
    invalid, _ = new_candidate(analytics_engine, invoice_number="INVALID", total_amount=Decimal("90.55"))
    assert post_validation(client, invalid)["status"] == "NEEDS_REVIEW"
    monkeypatch.setenv("VALIDATION_CURRENCY", "USD")
    validate_value(client, analytics_engine, "VALUE-USD", "2.99", currency="USD")
    report = read(client)
    grouped = {row["currency"]: row for row in report["financials"]["by_currency"]}
    assert grouped["LKR"] == {"currency": "LKR", "invoice_count": 2, "invoice_value": "0.30", "average_invoice_value": "0.15",
                              "approved_count": 1, "approved_invoice_value": "0.10", "pending_approval_count": 1,
                              "pending_approval_invoice_value": "0.20"}
    assert grouped["USD"]["invoice_value"] == "2.99"
    assert report["financials"]["by_month"][0]["invoice_month"] == "2025-01-01"
    assert len(report["financials"]["by_vendor"]) == 2
    selected = read(client, status="APPROVED")
    assert selected["documents"]["total"] == 1
    assert selected["financials"]["by_currency"][0]["approved_invoice_value"] == "0.10"
    assert selected["financials"]["by_currency"][0]["pending_approval_count"] == 0


def test_filters_use_colombo_intake_cohort_and_handle_empty_data(client, analytics_engine):
    clean = validate_value(client, analytics_engine, "JAN-CLEAN", "2.15")
    extracted, _ = new_candidate(analytics_engine, invoice_number="JAN-EXTRACTED")
    boundary = datetime(2025, 1, 1, 18, 30, tzinfo=timezone.utc)
    with analytics_engine.begin() as connection:
        connection.execute(update(Document).where(Document.id == clean).values(created_at=boundary))
        connection.execute(update(Document).where(Document.id == extracted).values(created_at=boundary - timedelta(microseconds=1)))
        connection.execute(update(Invoice).where(Invoice.document_id == clean).values(
            invoice_date=date(2025, 2, 3), due_date=date(2025, 2, 5),
        ))
    vendor, = client.get("/api/v1/analytics/vendors").json()
    report = read(client, date_from="2025-01-02", date_to="2025-01-02", vendor_id=vendor["id"], status="VALIDATED")
    assert report["documents"]["by_status"] == {"VALIDATED": 1}
    assert report["financials"]["by_month"][0]["invoice_month"] == "2025-02-01"
    earlier = read(client, date_to="2025-01-01")
    assert earlier["documents"]["by_status"] == {"EXTRACTED": 1}
    empty = read(client, status="DUPLICATE")
    assert empty["financials"]["by_currency"] == []
    assert empty["extraction"]["success_rate"] is None and empty["extraction"]["processing_ms"]["median"] is None
    assert empty["notifications"]["terminal_delivery_rate"] is None
    assert_error(client.get(URL, params={"date_from": "2025-02-01", "date_to": "2025-01-01"}), 422, "INVALID_ANALYTICS_PERIOD")


def test_live_and_confirmed_duplicates_and_invalid_approvals_do_not_inflate_values(client, analytics_engine):
    approved = validate_value(client, analytics_engine, "INV-DUPE", "10.50")
    assert submit(client, approved).status_code == 200
    assert decide(client, approved).status_code == 200
    peer, _ = new_candidate(analytics_engine, invoice_number="inv-dupe")
    with Session(analytics_engine) as session, session.begin():
        for _ in range(2):
            session.add(AuditEvent(document_id=approved, event_type="DOCUMENT_DUPLICATE_UPLOAD", actor="test-intake"))
    prevalidation = read(client, status="APPROVED")
    assert prevalidation["financials"]["excluded_ready_documents"] == 1
    assert prevalidation["financials"]["by_currency"] == []
    assert post_validation(client, peer)["status"] == "NEEDS_REVIEW"
    assert read(client)["duplicates"]["unresolved_business_documents"] == 1
    with analytics_engine.begin() as connection:
        connection.execute(update(Document).where(Document.id == peer).values(status=DocumentStatus.DUPLICATE, duplicate_of_document_id=approved))
    confirmed = read(client, status="APPROVED")
    assert confirmed["financials"]["by_currency"][0]["approved_invoice_value"] == "10.50"
    assert confirmed["duplicates"]["exact_upload_events"] == 2 and confirmed["duplicates"]["exact_original_documents"] == 1
    assert read(client)["duplicates"]["confirmed_business_copies"] == 1
    with analytics_engine.begin() as connection:
        connection.execute(update(Invoice).where(Invoice.document_id == approved).values(total_amount=Decimal("500.00")))
    assert read(client, status="APPROVED")["financials"]["by_currency"] == []


def test_operational_metrics_deduplicate_attempts_and_reconcile_independently(client, analytics_engine):
    first, _ = new_candidate(analytics_engine, invoice_number="DURATION-A")
    second, _ = new_candidate(analytics_engine, invoice_number="DURATION-B", confidence=Decimal("0.98"))
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)
    failed_id = UUID("63fb4626-fadb-4b20-9d9d-fe945f0c24d6")
    with Session(analytics_engine) as session, session.begin():
        for doc_id, duration_ms in ((first, 8), (second, 40)):
            attempt, = session.scalars(select(ExtractionAttempt).where(ExtractionAttempt.document_id == doc_id))
            attempt.execution_metadata = {"duration_ms": duration_ms}
            session.add(ExtractionAttempt(document_id=doc_id, method="ocr", created_at=base,
                                          completed_at=base, execution_metadata={"error_code": "OCR_TIMEOUT", "duration_ms": 2000}))
            session.add(ExtractionAttempt(document_id=doc_id, method=attempt.method, completed_at=base,
                                          created_at=datetime.now(timezone.utc) + timedelta(hours=1),
                                          structured_output=attempt.structured_output, execution_metadata={"duration_ms": 500}))
        session.add(Document(id=failed_id, original_filename="fault.pdf", mime_type="application/pdf", status=DocumentStatus.FAILED,
                             file_size_bytes=1, sha256="e" * 64, storage_key="test/fault.pdf"))
        session.flush()
        session.add(ExtractionAttempt(document_id=failed_id, method="ocr", completed_at=base, execution_metadata={"error_code": "OCR_TIMEOUT"}))
    post_validation(client, first)
    assert submit(client, first).status_code == 200
    assert decide(client, first).status_code == 200
    with Session(analytics_engine) as session, session.begin():
        session.get(ApprovalRequest, first).created_at = base
        decision, = session.scalars(select(ApprovalDecision).where(ApprovalDecision.document_id == first))
        decision.created_at = base + timedelta(minutes=5)
        source, = session.scalars(select(AuditEvent).where(AuditEvent.document_id == first, AuditEvent.event_type == "INVOICE_APPROVED"))
        session.add(Notification(source_event_id=source.id, document_id=first, state=NotificationState.SENT,
                                 notification_type=NotificationType.INVOICE_APPROVED, recipient="finance@example.invalid",
                                 attempt_count=2, sent_at=base + timedelta(minutes=6)))
    result = read(client)
    assert result["extraction"]["attempted_documents"] == 3 and result["extraction"]["successful_documents"] == 2
    assert result["extraction"]["success_rate"] == pytest.approx(2 / 3)
    assert result["extraction"]["processing_ms"] == {"samples": 2, "average": 24, "median": 24}
    assert result["approvals"]["by_decision"]["APPROVED"]["turnaround_seconds"] == {"samples": 1, "average": 300, "median": 300}
    assert result["notifications"]["retried_notifications"] == 1 and result["notifications"]["delivery_attempts"] == 2
    with analytics_engine.connect() as connection:
        schema = analytics_engine.get_execution_options()["schema_translate_map"][None]
        connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
        expected = independent_report(connection, TEST_DB, dict.fromkeys(("date_from", "date_to", "vendor_id", "status")),
                                      Settings().validation_monetary_tolerance)
    assert compare(expected, result) == []
