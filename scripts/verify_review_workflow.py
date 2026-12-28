import argparse
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_engine
from app.document_errors import StorageIntegrityError
from app.document_storage import DocumentStorage, storage_key
from app.extraction_schemas import CandidateInvoice, ExtractionPayload
from app.extraction_service import candidate_details, invoice_items
from app.file_validation import CANONICAL_EXTENSIONS
from app.invoice_normalization import normalize_invoice_number, normalize_name
from app.models import (
    ApprovalDecision, ApprovalRequest, AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice, ValidationIssue,
)
from app.validation_rules import REVIEW_SEVERITIES
from app.validation_service import DUPLICATE_STATUSES
from app.workflow_audit import (
    APPROVAL_REQUESTED, BUSINESS_DUPLICATE_RESOLVED, INVOICE_APPROVED, INVOICE_CORRECTED, INVOICE_REJECTED, INVOICE_REVIEWED,
)
from scripts.verify_validation import extraction_digests, original_candidate_values

FINAL_EVENTS = {DocumentStatus.APPROVED: INVOICE_APPROVED, DocumentStatus.REJECTED: INVOICE_REJECTED}
ATTEMPT_EVENTS = {"EXTRACTION_STARTED", "EXTRACTION_COMPLETED", "EXTRACTION_FAILED", INVOICE_REVIEWED}
WORKFLOW_EVENTS = {APPROVAL_REQUESTED, *FINAL_EVENTS.values(), INVOICE_CORRECTED, BUSINESS_DUPLICATE_RESOLVED, *ATTEMPT_EVENTS}


@dataclass
class IntegrityReport:
    statuses: Counter = field(default_factory=Counter)
    decisions: Counter = field(default_factory=Counter)
    failures: dict[str, list] = field(default_factory=lambda: defaultdict(list))

    def fail(self, check: str, document: Document) -> None:
        self.failures[check].append(str(document.id))


def check_database(session: Session, expected_db: str) -> None:
    actual = session.scalar(text("SELECT current_database()"))
    if actual != expected_db:
        raise ValueError(f"Expected database {expected_db!r}, connected to {actual!r}.")


def capture_baseline(session: Session, expected_db: str, documents: list[Document]) -> dict:
    return {
        "database": expected_db,
        "storage_references": {str(doc.id): [doc.sha256, doc.storage_key, doc.file_size_bytes,
                                              doc.original_filename, doc.mime_type] for doc in documents},
        "extraction_digests": extraction_digests(session, [doc.sha256 for doc in documents]),
    }


def candidate_values(candidate: CandidateInvoice) -> tuple[dict, list[dict]]:
    return candidate.header.model_dump(), [line.model_dump() for line in candidate.line_items]


def check_extraction(session: Session, report: IntegrityReport, doc: Document, invoice: Invoice | None,
                     attempts: list[ExtractionAttempt], events: list[AuditEvent]) -> None:
    attempt_ids = {str(attempt.id) for attempt in attempts}
    if any(event.event_metadata.get("extraction_attempt_id") not in attempt_ids
           for event in events if event.event_type in ATTEMPT_EVENTS):
        report.fail("missing_audited_extraction_attempt", doc)
    if doc.status not in DUPLICATE_STATUSES and doc.status != DocumentStatus.DUPLICATE:
        if invoice is not None:
            report.fail("candidate_in_unextracted_status", doc)
        return
    successful = [attempt for attempt in attempts if attempt.completed_at is not None
                  and not attempt.execution_metadata.get("error_code")]
    if (invoice is None or len(successful) != 1 or successful[0].raw_text is None
            or not isinstance(successful[0].structured_output, dict)
            or not {"header", "line_items", "parser_version"} <= successful[0].structured_output.keys()):
        report.fail("missing_original_extraction", doc)
        return
    try:
        original = ExtractionPayload.model_validate(successful[0].structured_output)
        expected = original_candidate_values(original)
        for event in events:
            if event.event_type == INVOICE_CORRECTED:
                if candidate_values(CandidateInvoice.model_validate(event.event_metadata["before"])) != expected:
                    report.fail("correction_audit_chain", doc)
                    return
                expected = candidate_values(CandidateInvoice.model_validate(event.event_metadata["after"]))
        current = candidate_details(invoice, invoice_items(session, invoice.id))
        if candidate_values(current) != expected or normalize_invoice_number(invoice.invoice_number) != invoice.normalized_invoice_number:
            report.fail("candidate_differs_from_extraction_or_audit", doc)
    except (ValidationError, KeyError, TypeError):
        report.fail("invalid_extraction_or_correction_payload", doc)


def check_storage(report: IntegrityReport, doc: Document, storage: DocumentStorage) -> None:
    extension = CANONICAL_EXTENSIONS.get(doc.mime_type)
    if extension is None or doc.storage_key != storage_key(doc.sha256, extension):
        report.fail("invalid_storage_reference", doc)
        return
    try:
        storage.verify_file(doc.storage_key, doc.file_size_bytes, doc.sha256)
    except (StorageIntegrityError, OSError, RuntimeError):
        report.fail("missing_or_changed_original_file", doc)


def check_approval(report: IntegrityReport, doc: Document, submission: ApprovalRequest | None,
                   decisions: list[ApprovalDecision], events: list[AuditEvent]) -> None:
    request_events = [event for event in events if event.event_type == APPROVAL_REQUESTED]
    final_events = [event for event in events if event.event_type in FINAL_EVENTS.values()]
    if submission is None:
        if request_events or decisions or final_events or doc.status in {DocumentStatus.PENDING_APPROVAL, *FINAL_EVENTS}:
            report.fail("missing_approval_request", doc)
        return

    identity_metadata = {"vendor_id": str(submission.vendor_id), "normalized_invoice_number": submission.normalized_invoice_number,
                         "demo_slot": submission.demo_slot}
    request_metadata = {**identity_metadata, "previous_status": "VALIDATED", "new_status": "PENDING_APPROVAL"}
    if (len(request_events) != 1 or request_events[0].actor != submission.submitter
            or any(request_events[0].event_metadata.get(key) != value for key, value in request_metadata.items())):
        report.fail("approval_request_audit_incomplete", doc)

    if doc.status not in FINAL_EVENTS:
        if decisions or final_events or doc.status not in {DocumentStatus.PENDING_APPROVAL, DocumentStatus.DUPLICATE}:
            report.fail("approval_decision_status_mismatch", doc)
        return
    if len(decisions) != 1 or decisions[0].decision != doc.status:
        report.fail("approval_decision_status_mismatch", doc)
        return
    decision = decisions[0]
    if not decision.comments or not decision.comments.strip() or not decision.actor.strip() or decision.created_at < submission.created_at:
        report.fail("invalid_approval_decision", doc)
    if doc.status == DocumentStatus.APPROVED and normalize_name(decision.actor) == normalize_name(submission.submitter):
        report.fail("self_approval", doc)
    if submission.demo_slot is not None and submission.demo_slot != decision.decision:
        report.fail("demo_outcome_mismatch", doc)
    decision_metadata = {**identity_metadata, "previous_status": "PENDING_APPROVAL", "new_status": doc.status.value,
                         "decision_id": str(decision.id), "comment": decision.comments, "submitter": submission.submitter}
    if (len(final_events) != 1 or final_events[0].event_type != FINAL_EVENTS[doc.status]
            or final_events[0].actor != decision.actor or final_events[0].created_at < decision.created_at
            or any(final_events[0].event_metadata.get(key) != value for key, value in decision_metadata.items())):
        report.fail("final_decision_audit_incomplete", doc)


def verify(session: Session, storage: DocumentStorage, expected_db: str, baseline: dict | None = None) -> dict:
    check_database(session, expected_db)
    report = IntegrityReport()
    documents = {doc.id: doc for doc in session.scalars(select(Document).order_by(Document.id))}
    invoices = {invoice.document_id: invoice for invoice in session.scalars(select(Invoice))}
    submissions = {request.document_id: request for request in session.scalars(select(ApprovalRequest))}
    decisions, events, attempts = defaultdict(list), defaultdict(list), defaultdict(list)
    approved_by_key = defaultdict(list)
    open_reviews = set(session.scalars(select(ValidationIssue.document_id).where(
        ValidationIssue.resolved_at.is_(None), ValidationIssue.severity.in_(REVIEW_SEVERITIES),
    )))
    for decision in session.scalars(select(ApprovalDecision)):
        report.decisions[decision.decision] += 1
        decisions[decision.document_id].append(decision)
    for event in session.scalars(select(AuditEvent).where(AuditEvent.event_type.in_(WORKFLOW_EVENTS)).order_by(
        AuditEvent.created_at, AuditEvent.id,
    )):
        events[event.document_id].append(event)
    for attempt in session.scalars(select(ExtractionAttempt).order_by(ExtractionAttempt.created_at, ExtractionAttempt.id)):
        attempts[attempt.document_id].append(attempt)

    for doc in documents.values():
        report.statuses[doc.status.value] += 1
        invoice = invoices.get(doc.id)
        submission = submissions.get(doc.id)
        audit = events[doc.id]
        check_storage(report, doc, storage)
        check_extraction(session, report, doc, invoice, attempts[doc.id], audit)
        check_approval(report, doc, submission, decisions[doc.id], audit)
        if ((doc.status == DocumentStatus.NEEDS_REVIEW and doc.id not in open_reviews)
                or (doc.status in {DocumentStatus.VALIDATED, DocumentStatus.DUPLICATE} and doc.id in open_reviews)):
            report.fail("review_issue_status_mismatch", doc)
        if doc.status == DocumentStatus.APPROVED:
            if doc.id in open_reviews:
                report.fail("approved_with_open_review_issues", doc)
            if invoice is None or invoice.vendor_id is None or not invoice.normalized_invoice_number:
                report.fail("missing_approved_business_identity", doc)
            else:
                key = invoice.vendor_id, invoice.normalized_invoice_number
                approved_by_key[key].append(str(doc.id))
                if submission is not None and key != (submission.vendor_id, submission.normalized_invoice_number):
                    report.fail("approved_identity_changed", doc)
        if doc.status == DocumentStatus.DUPLICATE:
            canonical = documents.get(doc.duplicate_of_document_id)
            parent_invoice = invoices.get(doc.duplicate_of_document_id)
            if (canonical is None or canonical.id == doc.id or canonical.status == DocumentStatus.DUPLICATE
                    or parent_invoice is None or invoice is None
                    or parent_invoice.normalized_invoice_number != invoice.normalized_invoice_number):
                report.fail("invalid_duplicate_link", doc)
            if not any(event.event_type == BUSINESS_DUPLICATE_RESOLVED and event.event_metadata.get("new_status") == "DUPLICATE"
                       and event.event_metadata.get("canonical_document_id") == str(doc.duplicate_of_document_id)
                       for event in audit):
                report.fail("missing_duplicate_resolution_audit", doc)

    for ids in approved_by_key.values():
        if len(ids) > 1:
            report.failures["duplicate_approved_identity"].append(ids)
    if baseline is not None:
        if baseline["database"] != expected_db:
            raise ValueError("The baseline belongs to a different database")
        current = capture_baseline(session, expected_db, list(documents.values()))
        for key in ("storage_references", "extraction_digests"):
            for identifier, value in baseline[key].items():
                if current[key].get(identifier) != value:
                    report.failures[f"changed_{key}_since_baseline"].append(identifier)

    return {"passed": not report.failures, "database": expected_db, "status_counts": dict(report.statuses),
            "approval_decision_counts": dict(report.decisions), "documents_checked": len(documents),
            "extraction_attempts_checked": sum(map(len, attempts.values())), "baseline_compared": baseline is not None,
            "integrity_failures": dict(report.failures)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify the synthetic review workflow using a read-only database snapshot.")
    parser.add_argument("--expected-db", required=True)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--baseline", type=Path, help="Before-workflow extraction and storage snapshot to compare")
    options.add_argument("--capture-baseline", type=Path, help="Write a before-workflow extraction and storage snapshot")
    args = parser.parse_args()
    try:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
        with get_engine().connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as connection, Session(connection) as session:
            if args.capture_baseline:
                check_database(session, args.expected_db)
                baseline = capture_baseline(session, args.expected_db, list(session.scalars(select(Document))))
                with args.capture_baseline.open("x", encoding="utf-8") as output:
                    output.write(json.dumps(baseline, indent=2) + "\n")
                print(f"Wrote {args.capture_baseline}")
                return
            report = verify(session, DocumentStorage(Settings().document_storage_root), args.expected_db, baseline)
    except (SQLAlchemyError, OSError, ValueError, TypeError, KeyError) as error:
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Workflow verification failed ({message}).\n")
    print(json.dumps(report, indent=2))
    if not report["passed"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
