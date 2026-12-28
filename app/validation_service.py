from collections import defaultdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.automation_context import AUTOMATION_ACTOR, execution_metadata
from app.config import Settings
from app.document_errors import DocumentError
from app.extraction_service import invoice_for, invoice_items, latest_attempt
from app.invoice_normalization import normalize_invoice_number
from app.models import AuditEvent, Document, DocumentStatus, Invoice, ValidationIssue, Vendor
from app.validation_rules import REVIEW_SEVERITIES, Finding, Severity, VendorMatch, evaluate, match_vendor
from app.validation_schemas import IssueDetails, MatchedVendor, ValidationResult
from app.workflow_audit import INVOICE_REVIEWED
from app.workflow_lock import lock_workflow

MUTABLE_STATUSES = frozenset({DocumentStatus.EXTRACTED, DocumentStatus.VALIDATED, DocumentStatus.NEEDS_REVIEW})
DUPLICATE_STATUSES = MUTABLE_STATUSES | {DocumentStatus.PENDING_APPROVAL, DocumentStatus.APPROVED, DocumentStatus.REJECTED}
DUPLICATE_CODE = "BUSINESS_DUPLICATE"
COMPLETED_EVENT = "VALIDATION_COMPLETED"
REVIEW_EVENT = "VALIDATION_REQUIRES_REVIEW"
ACKNOWLEDGEABLE_CODES = frozenset({"LOW_OCR_CONFIDENCE", "AMBIGUOUS_EXTRACTION"})


def issue_query():
    return select(ValidationIssue).order_by(ValidationIssue.created_at, ValidationIssue.id)


def document_issues(session: Session, document_id: UUID, include_resolved: bool = False) -> list[ValidationIssue]:
    query = issue_query().where(ValidationIssue.document_id == document_id)
    if not include_resolved:
        query = query.where(ValidationIssue.resolved_at.is_(None))
    return list(session.scalars(query))


def require_document(session: Session, document_id: UUID, *, lock: bool = False) -> Document:
    document = session.get(Document, document_id, with_for_update=lock)
    if document is None:
        raise DocumentError(404, "DOCUMENT_NOT_FOUND", "The document was not found.")
    return document


def latest_validation(session: Session, document_id: UUID) -> AuditEvent | None:
    return session.scalar(select(AuditEvent).where(
        AuditEvent.document_id == document_id, AuditEvent.event_type == COMPLETED_EVENT,
    ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(1))


def validation_result(session: Session, document: Document, *, include_resolved: bool = False) -> ValidationResult:
    event = latest_validation(session, document.id)
    if event is None:
        raise DocumentError(404, "VALIDATION_NOT_FOUND", "The document has no completed validation.")
    return ValidationResult(
        document_id=document.id, status=document.status, outcome=event.event_metadata["outcome"],
        matched_vendor=event.event_metadata["matched_vendor"], validated_at=event.created_at,
        issues=[IssueDetails.model_validate(issue) for issue in document_issues(session, document.id, include_resolved)],
    )


def vendor_catalog(session: Session) -> dict[str, list[Vendor]]:
    catalog = defaultdict(list)
    for vendor in session.scalars(select(Vendor)):
        catalog[vendor.normalized_name].append(vendor)
    return catalog


def matching_documents(session: Session, number: str, vendor_id: UUID, catalog: dict[str, list[Vendor]]) -> set[UUID]:
    candidates = session.execute(select(
        Invoice.document_id, Invoice.extracted_vendor_name, Invoice.vendor_id, Document.status,
    ).join(
        Document, Document.id == Invoice.document_id,
    ).where(Invoice.normalized_invoice_number == number, Document.status.in_(DUPLICATE_STATUSES)))
    matches = set()
    for candidate_id, name, stored_vendor_id, status in candidates:
        if status == DocumentStatus.APPROVED and stored_vendor_id is not None:
            if stored_vendor_id == vendor_id:
                matches.add(candidate_id)
            continue
        vendor = match_vendor(name, catalog).vendor
        if vendor is not None and vendor.id == vendor_id:
            matches.add(candidate_id)
    return matches


def invoice_findings(session: Session, invoice: Invoice, match: VendorMatch, peers: set[UUID], settings: Settings) -> list[Finding]:
    attempt = latest_attempt(session, invoice.document_id)
    findings = evaluate(invoice, invoice_items(session, invoice.id), match, attempt, settings)
    if attempt is not None and any(finding.code in ACKNOWLEDGEABLE_CODES for finding in findings):
        events = session.scalars(select(AuditEvent.event_metadata).where(
            AuditEvent.document_id == invoice.document_id, AuditEvent.event_type == INVOICE_REVIEWED,
        ))
        acknowledged = {(item["code"], item["field"], item["message"]) for event in events
                        if event.get("extraction_attempt_id") == str(attempt.id) for item in event.get("acknowledged", [])}
        findings = [finding for finding in findings if not (
            finding.code in ACKNOWLEDGEABLE_CODES and finding.severity == Severity.WARNING
            and (finding.code, finding.field, finding.message) in acknowledged
        )]
    if peers:
        related = tuple(sorted(peers))
        references = ", ".join(map(str, related))
        findings.append(Finding(DUPLICATE_CODE, "invoice_number",
                                f"The vendor and invoice number match other documents ({references}).",
                                related_document_ids=related))
    return findings


def persist_findings(session: Session, document_id: UUID, active: list[ValidationIssue], findings: list[Finding],
                     timestamp: datetime) -> None:
    desired = {(finding.code, finding.field): finding for finding in findings}
    for issue in active:
        key = issue.issue_code, issue.affected_field
        finding = desired.get(key)
        if (finding and issue.severity == finding.severity and issue.message == finding.message
                and tuple(issue.related_document_ids) == finding.related_document_ids):
            del desired[key]
        else:
            issue.resolved_at = timestamp
    for finding in desired.values():
        session.add(ValidationIssue(
            document_id=document_id, issue_code=finding.code, affected_field=finding.field, severity=finding.severity,
            message=finding.message, related_document_ids=list(finding.related_document_ids), created_at=timestamp,
        ))


def apply_validation(session: Session, document: Document, invoice: Invoice, vendor: Vendor | None,
                     active: list[ValidationIssue], findings: list[Finding], *, trigger: UUID, timestamp: datetime,
                     execution_id: str | None) -> None:
    invoice.vendor_id = vendor.id if vendor is not None else None
    persist_findings(session, document.id, active, findings, timestamp)
    requires_review = any(finding.severity in REVIEW_SEVERITIES for finding in findings)
    previous_status = document.status
    document.status = DocumentStatus.NEEDS_REVIEW if requires_review else DocumentStatus.VALIDATED
    details = {
        "previous_status": previous_status.value, "outcome": document.status.value, "trigger_document_id": str(trigger),
        "issue_codes": sorted({finding.code for finding in findings}), "issue_count": len(findings),
        "matched_vendor": MatchedVendor.model_validate(vendor).model_dump(mode="json") if vendor is not None else None,
        **execution_metadata(execution_id),
    }
    kinds = (COMPLETED_EVENT, REVIEW_EVENT) if requires_review else (COMPLETED_EVENT,)
    for kind in kinds:
        session.add(AuditEvent(document_id=document.id, actor=AUTOMATION_ACTOR if execution_id else "local-validation", event_type=kind,
                               event_metadata=details, created_at=timestamp))


def validate_document(session: Session, document_id: UUID, *, revalidate: bool, settings: Settings,
                      execution_id: str | None = None) -> ValidationResult:
    # A run can update several documents, even if their vendor links have not been assigned yet.
    # Serialize validation transactions before taking any document row locks.
    lock_workflow(session)
    target = require_document(session, document_id, lock=True)
    if target.status not in MUTABLE_STATUSES:
        raise DocumentError(409, "INCOMPATIBLE_DOCUMENT_STATUS", "The document cannot be validated in its current state.")
    if target.status != DocumentStatus.EXTRACTED and not revalidate:
        if latest_validation(session, document_id) is None:
            raise DocumentError(409, "REVALIDATION_REQUIRED", "Set revalidate=true to validate this document again.")
        return validation_result(session, target)

    catalog = vendor_catalog(session)
    timestamp = session.scalar(select(func.clock_timestamp()))
    pending = {document_id}
    visited = set()
    groups: dict[tuple[str, UUID], set[UUID]] = {}
    while pending:
        current_id = min(pending)
        pending.remove(current_id)
        visited.add(current_id)
        document = session.get(Document, current_id, with_for_update=True)
        if document is None or document.status not in MUTABLE_STATUSES:
            continue
        invoice = invoice_for(session, current_id)
        if invoice is None:
            raise DocumentError(409, "INVOICE_CANDIDATE_NOT_FOUND", "The document has no extracted invoice candidate.")

        active = document_issues(session, current_id)
        former_peers = {peer for issue in active if issue.issue_code == DUPLICATE_CODE for peer in issue.related_document_ids}
        match = match_vendor(invoice.extracted_vendor_name, catalog)
        peers = set()
        number = normalize_invoice_number(invoice.invoice_number)
        if number is not None and match.vendor is not None:
            key = number, match.vendor.id
            if key not in groups:
                groups[key] = matching_documents(session, number, match.vendor.id, catalog)
            peers = groups[key] - {current_id}
        pending.update((peers | former_peers) - visited)

        findings = invoice_findings(session, invoice, match, peers, settings)
        apply_validation(session, document, invoice, match.vendor, active, findings,
                         trigger=document_id, timestamp=timestamp, execution_id=execution_id)

    session.flush()
    return validation_result(session, target)
