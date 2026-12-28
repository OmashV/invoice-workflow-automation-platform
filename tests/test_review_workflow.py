from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from random import Random
from threading import Barrier

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import approval_service, extraction_service, review_routes, review_service
from app.document_storage import DocumentStorage
from app.models import ApprovalDecision, ApprovalRequest, AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice
from scripts.demo_approval_workflow import SUBMITTER, run_demo
from scripts.generate_fixtures import SEED, make_records
from scripts.invoice_layouts import render_digital
from scripts.seed_vendors import seed_vendors
from scripts.verify_review_workflow import capture_baseline, verify
from tests.test_business_validation import new_candidate, post_validation, validation_engine
from tests.test_document_ingestion import TEST_DB, URL, assert_error, client, storage_root, test_engine, upload
from tests.test_invoice_extraction import sample_pdf

ACTORS = {"submitter": "Finance Planner", "approver": "Audit Reviewer", "reviewer": "Invoice Reviewer"}


@pytest.fixture
def workflow_engine(validation_engine, monkeypatch):
    monkeypatch.setattr(review_routes, "get_engine", lambda: validation_engine)
    monkeypatch.setattr(extraction_service, "get_engine", lambda: validation_engine)
    return validation_engine


def extract_upload(client, data, filename="review-invoice.pdf"):
    response = upload(client, data, filename)
    assert response.status_code == 201, response.text
    doc_id = response.json()["document_id"]
    result = client.post(f"{URL}/{doc_id}/extract")
    assert result.status_code == 200, result.text
    return doc_id


def review_patch(client, doc_id, version=0, **edits):
    return client.patch(f"{URL}/{doc_id}/review", json={"reviewer": ACTORS["reviewer"], "reason": "Compared with the original file",
                                                       "expected_version": version, **edits})


def submit(client, doc_id, **overrides):
    return client.post(f"{URL}/{doc_id}/submit-for-approval", json={"submitter": ACTORS["submitter"], **overrides})


def decide(client, doc_id, outcome="APPROVED", **overrides):
    return client.post(f"{URL}/{doc_id}/decision", json={"approver": ACTORS["approver"], "decision": outcome,
                                                       "comment": "Reviewed for the synthetic test", **overrides})


def resolve(client, canonical, copies, version=0):
    return client.post(f"{URL}/{canonical}/resolve-duplicate", json={"reviewer": ACTORS["reviewer"],
                                                                   "reason": "Compared both original files",
                                                                   "expected_version": version,
                                                                   "duplicate_document_ids": list(map(str, copies))})


def test_correct_invoice_and_lines_audits_snapshot_and_preserves_original(client, workflow_engine, storage_root):
    original_bytes = sample_pdf()
    doc_id = extract_upload(client, original_bytes)
    assert post_validation(client, doc_id)["status"] == "NEEDS_REVIEW"
    initial = client.get(f"{URL}/{doc_id}/review").json()
    assert initial["extraction"]["header"]["total_amount"] == "99.99"
    with Session(workflow_engine) as session:
        baseline = capture_baseline(session, TEST_DB, list(session.scalars(select(Document))))

    response = review_patch(client, doc_id, fields={"subtotal": "24.00", "tax_amount": "1.20", "total_amount": "25.20"},
                            line_items=[{"line_number": 1, "description": "Drawing sheets", "quantity": "2",
                                         "unit_price": "12.00", "net_line_amount": "24.00", "line_tax_amount": "1.20"}])
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["document"]["status"] == "VALIDATED" and result["review_version"] == 1 and result["issues"] == []
    assert result["extraction"]["header"] == initial["extraction"]["header"]
    assert result["extraction"]["line_items"] == initial["extraction"]["line_items"]
    assert result["candidate_invoice"]["header"]["total_amount"] == "25.20"
    assert result["candidate_invoice"]["line_items"][0]["unit_price"] == "12.00"
    assert client.get(f"{URL}/{doc_id}/file").content == original_bytes
    assert_error(review_patch(client, doc_id, fields={"total_amount": "27.00"}), 409, "STALE_REVIEW_VERSION")

    with Session(workflow_engine) as session:
        corrected = session.scalars(select(AuditEvent).where(AuditEvent.event_type == "INVOICE_CORRECTED")).one()
        assert corrected.actor == ACTORS["reviewer"] and corrected.created_at.utcoffset() is not None
        assert corrected.event_metadata["previous_status"] == "NEEDS_REVIEW"
        assert corrected.event_metadata["new_status"] == "VALIDATED"
        assert corrected.event_metadata["before"]["header"]["total_amount"] == "99.99"
        assert corrected.event_metadata["after"] == result["candidate_invoice"]
        assert session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.event_type == "INVOICE_REVIEWED")) == 1
        report = verify(session, DocumentStorage(storage_root), TEST_DB, baseline)
    assert report["passed"], report
    with Session(workflow_engine) as session, session.begin():
        session.execute(update(ExtractionAttempt).values(raw_text="unexpected change"))
    with Session(workflow_engine) as session:
        report = verify(session, DocumentStorage(storage_root), TEST_DB, baseline)
    assert "changed_extraction_digests_since_baseline" in report["integrity_failures"]


def test_acknowledgment_only_covers_extraction_warnings(client, workflow_engine):
    doc_id, _ = new_candidate(workflow_engine, total_amount=Decimal("11.50"), confidence=Decimal("0.80"))
    initial = post_validation(client, doc_id)
    ids = {issue["issue_code"]: issue["id"] for issue in initial["issues"]}
    assert_error(review_patch(client, doc_id, acknowledge_issue_ids=[ids["TOTAL_MISMATCH"]]), 409, "ISSUE_NOT_ACKNOWLEDGEABLE")
    response = review_patch(client, doc_id, acknowledge_issue_ids=[ids["LOW_OCR_CONFIDENCE"]])
    assert response.status_code == 200, response.text
    assert response.json()["document"]["status"] == "NEEDS_REVIEW"
    assert [issue["issue_code"] for issue in response.json()["issues"]] == ["TOTAL_MISMATCH"]
    assert [issue["issue_code"] for issue in post_validation(client, doc_id, revalidate=True)["issues"]] == ["TOTAL_MISMATCH"]
    response = review_patch(client, doc_id, version=1, fields={"total_amount": "10.50"})
    assert response.status_code == 200 and response.json()["document"]["status"] == "VALIDATED"
    history = client.get(f"{URL}/{doc_id}/review", params={"include_resolved": True}).json()["issues"]
    assert {issue["issue_code"] for issue in history} == {"LOW_OCR_CONFIDENCE", "TOTAL_MISMATCH"}
    assert all(issue["resolved_at"] for issue in history)
    assert submit(client, doc_id).status_code == 200
    assert decide(client, doc_id).status_code == 200


def test_review_queue_filters_active_findings_and_pages(client, workflow_engine):
    warning, _ = new_candidate(workflow_engine, invoice_number="WARN-1", confidence=Decimal("0.60"))
    error, _ = new_candidate(workflow_engine, invoice_number="ERR-1", total_amount=Decimal("12.00"))
    valid, _ = new_candidate(workflow_engine, invoice_number="OK-1")
    for doc_id in (warning, error, valid):
        post_validation(client, doc_id)
    queue_url = "/api/v1/review/queue"
    pages = [client.get(queue_url, params={"limit": 1, "offset": offset}).json() for offset in range(3)]
    assert {page["items"][0]["document_id"] for page in pages[:2]} == {str(warning), str(error)}
    assert pages[2]["items"] == []
    page = client.get(queue_url, params={"issue_code": "TOTAL_MISMATCH", "severity": "ERROR"}).json()
    assert [item["document_id"] for item in page["items"]] == [str(error)]
    assert client.get(queue_url, params={"severity": "WARNING"}).json()["items"][0]["document_id"] == str(warning)
    assert_error(client.get(queue_url, params={"limit": 101}), 422, "INVALID_REQUEST")


def test_review_replacement_can_remove_and_add_lines_and_checks_request_shape(client, workflow_engine):
    doc_id, _ = new_candidate(workflow_engine, total_amount=Decimal("12.00"))
    post_validation(client, doc_id)
    assert_error(review_patch(client, doc_id, fields={"total_amount": "1.001"}), 422, "INVALID_REQUEST")
    assert_error(review_patch(client, doc_id, fields={"invoice_number": "NUL\x00"}), 422, "INVALID_REQUEST")
    assert_error(review_patch(client, doc_id, line_items=[{"line_number": 1}, {"line_number": 1}]), 422, "INVALID_REQUEST")
    response = review_patch(client, doc_id, line_items=[])
    assert response.status_code == 200 and response.json()["candidate_invoice"]["line_items"] == []
    assert "MISSING_LINE_ITEMS" in {issue["issue_code"] for issue in response.json()["issues"]}
    result = review_patch(client, doc_id, version=1, fields={"total_amount": "10.50"}, line_items=[
        {"line_number": 2, "description": "Paper", "quantity": "2", "unit_price": "5.00",
         "net_line_amount": "10.00", "line_tax_amount": "0.50"},
    ])
    assert result.status_code == 200, result.text
    assert result.json()["document"]["status"] == "VALIDATED"
    assert result.json()["candidate_invoice"]["line_items"][0]["line_number"] == 2


def test_duplicate_resolution_requires_complete_current_group_and_keeps_copies(client, workflow_engine):
    canonical, _ = new_candidate(workflow_engine)
    copies = [new_candidate(workflow_engine)[0] for _ in range(2)]
    post_validation(client, copies[0])
    assert_error(resolve(client, canonical, copies[:1]), 409, "DUPLICATE_GROUP_CHANGED")
    assert_error(submit(client, canonical), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    response = resolve(client, canonical, copies)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "VALIDATED" and response.json()["remaining_issue_codes"] == []
    assert_error(resolve(client, canonical, copies, version=1), 409, "DUPLICATE_GROUP_CHANGED")
    for doc_id in copies:
        detail = client.get(f"{URL}/{doc_id}/review?include_resolved=true").json()
        assert detail["document"]["status"] == "DUPLICATE" and detail["duplicate_of_document_id"] == str(canonical)
        assert detail["candidate_invoice"]["header"]["invoice_number"] == "INV-01/5"
        assert all(issue["resolved_at"] for issue in detail["issues"])
        assert_error(submit(client, doc_id), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
        assert_error(review_patch(client, doc_id, version=1, fields={"total_amount": "10.50"}), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    assert submit(client, canonical).status_code == 200
    assert decide(client, canonical).status_code == 200
    with Session(workflow_engine) as session:
        assert session.scalar(select(func.count()).select_from(ExtractionAttempt)) == 3
        audit = list(session.scalars(select(AuditEvent).where(AuditEvent.event_type == "BUSINESS_DUPLICATE_RESOLVED")))
        assert len(audit) == 3
        assert {event.event_metadata["new_status"] for event in audit} == {"VALIDATED", "DUPLICATE"}


def test_already_approved_invoice_can_be_canonical_for_new_copy(client, workflow_engine):
    canonical, _ = new_candidate(workflow_engine)
    post_validation(client, canonical)
    assert submit(client, canonical).status_code == decide(client, canonical).status_code == 200
    duplicate, _ = new_candidate(workflow_engine)
    assert post_validation(client, duplicate)["status"] == "NEEDS_REVIEW"
    assert_error(resolve(client, duplicate, [canonical]), 409, "DUPLICATE_CANONICAL_CONFLICT")
    result = resolve(client, canonical, [duplicate])
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "APPROVED"
    assert len(client.get(f"{URL}/{canonical}/approvals").json()["decisions"]) == 1


def test_approval_rechecks_duplicates_at_both_transitions(client, workflow_engine):
    canonical, _ = new_candidate(workflow_engine)
    post_validation(client, canonical)
    duplicate, _ = new_candidate(workflow_engine)
    assert_error(submit(client, canonical), 409, "UNRESOLVED_BUSINESS_DUPLICATE")
    post_validation(client, canonical, revalidate=True)
    assert resolve(client, canonical, [duplicate]).status_code == 200
    assert submit(client, canonical).status_code == 200
    late, _ = new_candidate(workflow_engine)
    assert_error(decide(client, canonical), 409, "UNRESOLVED_BUSINESS_DUPLICATE")
    assert resolve(client, canonical, [late], version=1).json()["status"] == "PENDING_APPROVAL"
    assert decide(client, canonical).status_code == 200


def test_readiness_rechecks_arithmetic_and_pending_rejection_is_available(client, workflow_engine):
    doc_id, _ = new_candidate(workflow_engine)
    post_validation(client, doc_id)
    with Session(workflow_engine) as session, session.begin():
        session.execute(update(Invoice).values(total_amount=Decimal("100")))
    assert_error(submit(client, doc_id), 409, "APPROVAL_VALIDATION_FAILED")
    with Session(workflow_engine) as session, session.begin():
        session.execute(update(Invoice).values(total_amount=Decimal("10.50")))
    assert submit(client, doc_id).status_code == 200
    with Session(workflow_engine) as session, session.begin():
        session.execute(update(Invoice).values(total_amount=Decimal("100")))
    assert_error(decide(client, doc_id), 409, "APPROVAL_VALIDATION_FAILED")
    assert decide(client, doc_id, "REJECTED").json()["status"] == "REJECTED"


def test_submission_and_decision_errors_and_complete_audit(client, workflow_engine):
    doc_id, _ = new_candidate(workflow_engine)
    assert_error(submit(client, doc_id), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    post_validation(client, doc_id)
    assert_error(decide(client, doc_id), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    submission = submit(client, doc_id).json()
    assert submission["status"] == "PENDING_APPROVAL" and submission["submission"]["submitter"] == ACTORS["submitter"]
    assert_error(submit(client, doc_id), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    assert_error(decide(client, doc_id, approver="  Ｆinance\tPLANNER  "), 409, "SELF_APPROVAL_FORBIDDEN")
    assert_error(decide(client, doc_id, comment=" "), 422, "INVALID_REQUEST")
    result = decide(client, doc_id, "REJECTED")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "REJECTED"
    assert client.get(f"{URL}/{doc_id}/approvals").json() == result.json()
    assert_error(decide(client, doc_id), 409, "INCOMPATIBLE_DOCUMENT_STATUS")
    with Session(workflow_engine) as session:
        request, final = list(session.scalars(select(AuditEvent).where(
            AuditEvent.event_type.in_(("APPROVAL_REQUESTED", "INVOICE_REJECTED")),
        ).order_by(AuditEvent.created_at)))
        assert request.actor == ACTORS["submitter"] and final.actor == ACTORS["approver"]
        assert request.event_metadata["previous_status"] == "VALIDATED"
        assert final.event_metadata["previous_status"] == "PENDING_APPROVAL"
        assert final.event_metadata["new_status"] == "REJECTED"
        assert final.event_metadata["decision_id"] == result.json()["decisions"][0]["id"]


def test_concurrent_reviews_check_versions_and_conflicting_decisions_are_serialized(client, workflow_engine):
    doc_id, _ = new_candidate(workflow_engine, total_amount=Decimal("12.00"))
    post_validation(client, doc_id)
    gate = Barrier(2, timeout=10)

    def edit(_):
        gate.wait()
        return review_patch(client, doc_id, fields={"total_amount": "10.50"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(edit, range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert_error(next(response for response in responses if response.status_code == 409), 409, "STALE_REVIEW_VERSION")
    assert submit(client, doc_id).status_code == 200

    def decision(outcome):
        gate.wait()
        return decide(client, doc_id, outcome)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(decision, ("APPROVED", "REJECTED")))
    assert sorted(response.status_code for response in responses) == [200, 409]
    with Session(workflow_engine) as session:
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 1


def test_concurrent_approvals_of_same_identity_are_blocked(client, workflow_engine):
    first, _ = new_candidate(workflow_engine, invoice_number="INV-1")
    second, _ = new_candidate(workflow_engine, invoice_number="INV-2")
    for doc_id in (first, second):
        post_validation(client, doc_id)
        assert submit(client, doc_id).status_code == 200
    # Simulate a stale upstream write between submission and the final decision in the isolated test schema.
    with Session(workflow_engine) as session, session.begin():
        session.execute(update(Invoice).where(Invoice.document_id == second).values(
            invoice_number="inv-1", normalized_invoice_number="inv-1"))
    gate = Barrier(2, timeout=10)

    def approve(doc_id):
        gate.wait()
        return decide(client, doc_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        for response in executor.map(approve, (first, second)):
            assert_error(response, 409, "UNRESOLVED_BUSINESS_DUPLICATE")
    assert resolve(client, first, [second]).status_code == 200
    assert decide(client, first).status_code == 200
    assert_error(decide(client, second), 409, "INCOMPATIBLE_DOCUMENT_STATUS")


def test_failed_audit_rolls_back_final_decision_and_failed_revalidation_rolls_back_copy_links(client, workflow_engine, monkeypatch):
    canonical, _ = new_candidate(workflow_engine)
    copy, _ = new_candidate(workflow_engine)
    post_validation(client, canonical)
    with monkeypatch.context() as section:
        def fail(*args, **kwargs):
            raise SQLAlchemyError("simulated workflow storage failure")

        section.setattr(review_service, "validate_document", fail)
        assert_error(resolve(client, canonical, [copy]), 503, "DATABASE_UNAVAILABLE")
    assert client.get(f"{URL}/{copy}/review").json()["duplicate_of_document_id"] is None
    assert resolve(client, canonical, [copy]).status_code == 200
    assert submit(client, canonical).status_code == 200
    monkeypatch.setattr(approval_service, "record_workflow", fail)
    assert_error(decide(client, canonical), 503, "DATABASE_UNAVAILABLE")
    assert client.get(f"{URL}/{canonical}/approvals").json()["status"] == "PENDING_APPROVAL"
    with Session(workflow_engine) as session:
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 0


def test_demo_repeats_without_altering_unrelated_decisions_and_verifier_checks_final_status(client, workflow_engine, storage_root):
    with workflow_engine.begin() as connection:
        seed_vendors(connection, TEST_DB)
    records = make_records(Random(SEED))[:3]
    document_ids = []
    for row in records:
        doc_id = extract_upload(client, render_digital(row), row["relative_filename"].split("/")[-1])
        assert post_validation(client, doc_id)["status"] == "VALIDATED"
        document_ids.append(doc_id)
    unrelated = document_ids[0]
    assert submit(client, unrelated).status_code == 200
    existing = decide(client, unrelated, "REJECTED").json()
    first = run_demo(client, "http://testserver")
    again = run_demo(client, "http://testserver")
    assert first["complete"] and again["complete"] and again["reused"]
    assert {row["document_id"] for row in again["documents"]} == set(document_ids[1:])
    assert {row["status"] for row in again["documents"]} == {"APPROVED", "REJECTED"}
    assert client.get(f"{URL}/{unrelated}/approvals").json() == existing
    with Session(workflow_engine) as session:
        report = verify(session, DocumentStorage(storage_root), TEST_DB)
        assert session.scalar(select(func.count()).select_from(ApprovalRequest)) == 3
    assert report["passed"], report
    assert report["approval_decision_counts"] == {"APPROVED": 1, "REJECTED": 2}


def test_partial_demo_stops_without_claiming_a_new_invoice(client, workflow_engine):
    first, _ = new_candidate(workflow_engine, invoice_number="DEMO-1")
    second, _ = new_candidate(workflow_engine, invoice_number="DEMO-2")
    post_validation(client, first)
    post_validation(client, second)
    assert submit(client, first, submitter=SUBMITTER, demo_slot="APPROVED").status_code == 200
    result = run_demo(client, "http://testserver")
    assert result["reused"] and not result["complete"] and len(result["documents"]) == 1
    assert client.get(f"{URL}/{second}/approvals").json()["submission"] is None
