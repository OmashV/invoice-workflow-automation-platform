from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import validation_routes, validation_service
from app.extraction_schemas import ExtractionPayload, InvoiceHeader, LineItem
from app.extraction_service import add_candidate
from app.invoice_normalization import normalize_name
from app.models import AuditEvent, ApprovalDecision, Document, DocumentStatus, ExtractionAttempt, Invoice, ValidationIssue, Vendor
from scripts.fixture_data import BUSINESS, DIGITAL, EXACT, EXACT_CODE, INVALID
from scripts.verify_validation import extraction_digests, verify
from tests.test_document_ingestion import TEST_DB, URL, assert_error, client, storage_root, test_engine
from tests.test_postgres_schema import document_values

ISSUE_URL = "/api/v1/validation/issues"
VENDOR = "Cedar Lantern Supplies"


@pytest.fixture
def validation_engine(test_engine, monkeypatch):
    monkeypatch.setattr(validation_routes, "get_engine", lambda: test_engine)
    with Session(test_engine) as session, session.begin():
        session.add(Vendor(vendor_code="SYN-TEST", canonical_name=VENDOR, normalized_name=normalize_name(VENDOR)))
    return test_engine


def new_candidate(engine, *, status=DocumentStatus.EXTRACTED, confidence=None, filename=None, **overrides):
    fields = {
        "invoice_number": "INV-01/5", "extracted_vendor_name": VENDOR, "currency": "LKR",
        "invoice_date": date(2025, 1, 2), "due_date": date(2025, 1, 3),
        "subtotal": Decimal("10.00"), "tax_amount": Decimal("0.50"), "total_amount": Decimal("10.50"),
    } | overrides
    payload = ExtractionPayload(
        extraction_method="ocr" if confidence is not None else "native_pdf", header=InvoiceHeader(**fields),
        line_items=[LineItem(line_number=1, description="Paper", quantity=Decimal("2"), unit_price=Decimal("5.00"),
                             net_line_amount=Decimal("10.00"), line_tax_amount=Decimal("0.50"))],
    )
    values = document_values()
    if filename:
        values["original_filename"] = filename
    with Session(engine) as session, session.begin():
        document = Document(**values, status=status)
        session.add(document)
        session.flush()
        add_candidate(session, document.id, payload)
        session.add(ExtractionAttempt(document_id=document.id, raw_text="Original extracted text",
                                      method=payload.extraction_method, structured_output=payload.model_dump(mode="json"),
                                      confidence=confidence, completed_at=datetime.now(timezone.utc)))
        return document.id, document.sha256


def post_validation(client, doc_id, *, revalidate=False):
    response = client.post(f"{URL}/{doc_id}/validate", params={"revalidate": revalidate})
    assert response.status_code == 200, response.text
    return response.json()


def test_validation_api_persists_vendor_status_and_audit(client, validation_engine):
    doc_id, digest = new_candidate(validation_engine)
    with Session(validation_engine) as session:
        baseline = extraction_digests(session, [digest])
    assert_error(client.get(f"{URL}/{doc_id}/validation"), 404, "VALIDATION_NOT_FOUND")
    result = post_validation(client, doc_id)
    assert result["outcome"] == result["status"] == "VALIDATED" and result["issues"] == []
    assert result["matched_vendor"]["vendor_code"] == "SYN-TEST"
    assert client.get(f"{URL}/{doc_id}/validation").json() == result
    assert post_validation(client, doc_id) == result
    with Session(validation_engine) as session:
        assert extraction_digests(session, [digest]) == baseline
        assert session.scalar(select(Invoice.vendor_id)) == UUID(result["matched_vendor"]["id"])
        event = session.scalars(select(AuditEvent)).one()
        assert event.event_type == "VALIDATION_COMPLETED"
        assert event.event_metadata["previous_status"] == "EXTRACTED"
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 0


def test_warning_alone_routes_to_review_and_records_audit(client, validation_engine):
    doc_id, _ = new_candidate(validation_engine, confidence=Decimal("0.84"))
    result = post_validation(client, doc_id)
    assert result["status"] == "NEEDS_REVIEW"
    assert [(issue["issue_code"], issue["severity"]) for issue in result["issues"]] == [("LOW_OCR_CONFIDENCE", "WARNING")]
    with Session(validation_engine) as session:
        assert set(session.scalars(select(AuditEvent.event_type))) == {"VALIDATION_COMPLETED", "VALIDATION_REQUIRES_REVIEW"}


def test_revalidation_is_idempotent_and_resolves_obsolete_issues(client, validation_engine):
    doc_id, _ = new_candidate(validation_engine, extracted_vendor_name="Coastal Paper", total_amount=Decimal("11.50"))
    first = post_validation(client, doc_id)
    assert first["status"] == "NEEDS_REVIEW" and first["matched_vendor"] is None
    assert {issue["issue_code"] for issue in first["issues"]} == {"VENDOR_NOT_FOUND", "TOTAL_MISMATCH"}
    again = post_validation(client, doc_id, revalidate=True)
    assert again["issues"] == first["issues"]

    # Simulate an upstream data change in the isolated test schema.
    with Session(validation_engine) as session, session.begin():
        session.add(Vendor(vendor_code="SYN-PAPER", canonical_name="Coastal Paper", normalized_name="coastal paper"))
        session.execute(update(Invoice).where(Invoice.document_id == doc_id).values(total_amount=Decimal("10.50")))
    assert post_validation(client, doc_id)["status"] == "NEEDS_REVIEW"
    result = post_validation(client, doc_id, revalidate=True)
    assert result["status"] == "VALIDATED" and result["issues"] == []
    result = post_validation(client, doc_id, revalidate=True)
    assert result["status"] == "VALIDATED" and result["issues"] == []
    history = client.get(f"{URL}/{doc_id}/validation", params={"include_resolved": True}).json()["issues"]
    assert {issue["id"] for issue in history} == {issue["id"] for issue in first["issues"]}
    assert all(issue["resolved_at"] is not None for issue in history)
    filtered = client.get(ISSUE_URL, params={"resolved": True, "document_id": str(doc_id),
                                             "issue_code": "TOTAL_MISMATCH", "severity": "ERROR"}).json()
    assert [issue["issue_code"] for issue in filtered["items"]] == ["TOTAL_MISMATCH"]
    page = client.get(ISSUE_URL, params={"resolved": True, "limit": 1, "offset": 1}).json()
    assert len(page["items"]) == page["limit"] == page["offset"] == 1
    assert client.get(ISSUE_URL).json()["items"] == []


def test_duplicate_matching_and_group_reconciliation(client, validation_engine):
    first, first_hash = new_candidate(validation_engine)
    assert post_validation(client, first)["status"] == "VALIDATED"
    second, second_hash = new_candidate(validation_engine, invoice_number="inv-01/5", extracted_vendor_name=" Ｃedar LANTERN supplies")
    third, _ = new_candidate(validation_engine)
    different, _ = new_candidate(validation_engine, invoice_number="INV-015")
    assert first_hash != second_hash
    result = post_validation(client, second)
    assert result["status"] == "NEEDS_REVIEW"
    assert {str(first), str(third)} == set(result["issues"][0]["related_document_ids"])
    for member in (first, third):
        result = client.get(f"{URL}/{member}/validation").json()
        assert result["status"] == "NEEDS_REVIEW"
        assert result["issues"][0]["issue_code"] == "BUSINESS_DUPLICATE"
        assert str(second) in result["issues"][0]["related_document_ids"]
    assert post_validation(client, different)["status"] == "VALIDATED"
    with Session(validation_engine) as session, session.begin():
        session.execute(update(Vendor).values(active=False))
    assert post_validation(client, second, revalidate=True)["matched_vendor"] is None
    for member in (first, second, third):
        history = client.get(f"{URL}/{member}/validation", params={"include_resolved": True}).json()
        assert {(issue["issue_code"], issue["resolved_at"] is not None) for issue in history["issues"]} == {
            ("BUSINESS_DUPLICATE", True), ("INACTIVE_VENDOR", False),
        }


def test_duplicate_matching_differentiates_distinct_vendors(client, validation_engine):
    with Session(validation_engine) as session, session.begin():
        session.add(Vendor(vendor_code="SYN-OTHER", canonical_name="Other Supply", normalized_name="other supply"))
    first, _ = new_candidate(validation_engine)
    second, _ = new_candidate(validation_engine, extracted_vendor_name="Other Supply")
    assert post_validation(client, first)["status"] == post_validation(client, second)["status"] == "VALIDATED"


def test_two_concurrent_requests_for_duplicate_group_create_one_active_issue_each(client, validation_engine):
    first, _ = new_candidate(validation_engine)
    second, _ = new_candidate(validation_engine)
    barrier = Barrier(4, timeout=10)

    def request(doc_id):
        barrier.wait()
        return post_validation(client, doc_id, revalidate=True)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(request, (first, second, first, second)))
    assert all(result["status"] == "NEEDS_REVIEW" for result in results)
    with Session(validation_engine) as session:
        issues = list(session.scalars(select(ValidationIssue)))
        assert len(issues) == 2 and {issue.document_id for issue in issues} == {first, second}
        assert all(issue.resolved_at is None and issue.issue_code == "BUSINESS_DUPLICATE" for issue in issues)


def test_duplicate_run_rolls_back_if_a_peer_fails(client, validation_engine, monkeypatch):
    first, _ = new_candidate(validation_engine)
    second, _ = new_candidate(validation_engine)
    real_evaluate = validation_service.evaluate

    def fail_peer(invoice, *args):
        if invoice.document_id == second:
            raise SQLAlchemyError("simulated validation persistence error")
        return real_evaluate(invoice, *args)

    monkeypatch.setattr(validation_service, "evaluate", fail_peer)
    assert_error(client.post(f"{URL}/{first}/validate"), 503, "DATABASE_UNAVAILABLE")
    with Session(validation_engine) as session:
        assert set(session.scalars(select(Document.status))) == {DocumentStatus.EXTRACTED}
        assert set(session.scalars(select(Invoice.vendor_id))) == {None}
        for table in (ValidationIssue, AuditEvent):
            assert session.scalar(select(func.count()).select_from(table)) == 0


@pytest.mark.parametrize("status", [DocumentStatus.APPROVED, DocumentStatus.REJECTED, DocumentStatus.PENDING_APPROVAL])
def test_duplicate_peer_in_later_workflow_is_immutable(client, validation_engine, status):
    terminal, _ = new_candidate(validation_engine, status=status)
    candidate, _ = new_candidate(validation_engine)
    assert_error(client.post(f"{URL}/{terminal}/validate", params={"revalidate": True}), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    result = post_validation(client, candidate)
    assert result["status"] == "NEEDS_REVIEW" and result["issues"][0]["related_document_ids"] == [str(terminal)]
    with Session(validation_engine) as session:
        assert session.get(Document, terminal).status == status
        assert session.scalar(select(Invoice.vendor_id).where(Invoice.document_id == terminal)) is None
        assert session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.document_id == terminal)) == 0


def test_validation_api_errors_use_existing_envelope(client, validation_engine):
    doc_id, _ = new_candidate(validation_engine, status=DocumentStatus.RECEIVED)
    assert_error(client.post(f"{URL}/{doc_id}/validate"), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    assert_error(client.post(f"{URL}/{uuid4()}/validate"), 404, "DOCUMENT_NOT_FOUND")
    assert_error(client.get(f"{URL}/invalid/validation"), 422, "INVALID_REQUEST")
    assert_error(client.get(ISSUE_URL, params={"limit": 101}), 422, "INVALID_REQUEST")
    with Session(validation_engine) as session, session.begin():
        empty = Document(**document_values(), status=DocumentStatus.EXTRACTED)
        session.add(empty)
        session.flush()
        empty_id = empty.id
    assert_error(client.post(f"{URL}/{empty_id}/validate"), 409, "INVOICE_CANDIDATE_NOT_FOUND")


def test_verifier_uses_manifest_links_and_original_extraction(client, validation_engine):
    original, first_hash = new_candidate(validation_engine, filename="original.pdf")
    _, second_hash = new_candidate(validation_engine, filename="variant.pdf")
    incorrect, third_hash = new_candidate(validation_engine, filename="invalid.pdf", invoice_number="BAD-1",
                                          total_amount=Decimal("99.00"), confidence=Decimal("0.81"))
    rows = []
    for fixture, digest, category, codes, source in [
        ("original", first_hash, DIGITAL, [], None), ("variant", second_hash, BUSINESS, ["BUSINESS_DUPLICATE"], "original"),
        ("invalid", third_hash, INVALID, ["INCORRECT_PRINTED_TOTAL"], None),
        ("copy", first_hash, EXACT, [EXACT_CODE], "original"),
    ]:
        rows.append(dict(fixture_id=fixture, sha256=digest, relative_filename=f"documents/{fixture}.pdf",
                         case_category=category, dataset_split="development", expected_validation_issue_codes=codes,
                         source_fixture_id=source))
    with Session(validation_engine) as session:
        baseline = {"extraction_digests": extraction_digests(session, [first_hash, second_hash, third_hash])}
    post_validation(client, original)
    post_validation(client, incorrect)
    with Session(validation_engine) as session:
        summary, report = verify(session, rows, TEST_DB, baseline)
    assert summary["passed"], summary
    assert summary["unique_expected_documents"] == summary["candidates_matching_original_extraction"] == 3
    assert summary["exact_file_copies_excluded"] == 1 and summary["planted_findings_detected"] == 3
    assert summary["additional_active_issue_counts"] == {"LOW_OCR_CONFIDENCE": 1}
    assert len(report) == 4
    with Session(validation_engine) as session, session.begin():
        session.execute(update(ExtractionAttempt).where(ExtractionAttempt.document_id == original).values(raw_text="changed"))
        session.execute(update(Invoice).where(Invoice.document_id == original).values(total_amount=Decimal("70.00")))
    with Session(validation_engine) as session:
        failed, _ = verify(session, rows, TEST_DB, baseline)
    assert failed["failures"] == {"missing_or_changed_extraction": ["original"], "extraction_baseline_mismatches": [first_hash]}
