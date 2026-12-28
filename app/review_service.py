from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.document_errors import DocumentError
from app.document_schemas import DocumentMetadata
from app.extraction_service import candidate_details, invoice_for, invoice_items, latest_attempt, result_for
from app.invoice_normalization import normalize_invoice_number, normalize_name
from app.models import Document, DocumentStatus, Invoice, InvoiceLineItem
from app.review_schemas import DuplicateResolution, DuplicateResult, LineEdit, ReviewDetails, ReviewPatch
from app.validation_rules import Severity, match_vendor
from app.validation_schemas import IssueDetails
from app.validation_service import (
    ACKNOWLEDGEABLE_CODES, DUPLICATE_STATUSES, MUTABLE_STATUSES, document_issues, invoice_findings,
    matching_documents, require_document, validate_document, vendor_catalog,
)
from app.workflow_audit import BUSINESS_DUPLICATE_RESOLVED, INVOICE_CORRECTED, INVOICE_REVIEWED, record_workflow
from app.workflow_lock import lock_workflow

FINAL_DECISIONS = {DocumentStatus.APPROVED, DocumentStatus.REJECTED}


def require_candidate(session: Session, document_id: UUID) -> Invoice:
    invoice = invoice_for(session, document_id)
    if invoice is None:
        raise DocumentError(404, "INVOICE_CANDIDATE_NOT_FOUND", "The document has no extracted invoice candidate.")
    return invoice


def check_version(document: Document, expected_version: int) -> None:
    if document.review_version != expected_version:
        raise DocumentError(409, "STALE_REVIEW_VERSION", "The review has changed. Read the current version before retrying.")


def review_details(session: Session, document: Document, *, include_resolved: bool = False) -> ReviewDetails:
    attempt = latest_attempt(session, document.id)
    if attempt is None:
        raise DocumentError(404, "EXTRACTION_NOT_FOUND", "The document has no extraction attempt.")
    invoice = require_candidate(session, document.id)
    return ReviewDetails(
        document=DocumentMetadata.model_validate(document), review_version=document.review_version,
        duplicate_of_document_id=document.duplicate_of_document_id, extraction=result_for(document, attempt),
        candidate_invoice=candidate_details(invoice, invoice_items(session, invoice.id)),
        issues=[IssueDetails.model_validate(issue) for issue in document_issues(session, document.id, include_resolved)],
    )


def replace_lines(session: Session, invoice: Invoice, existing: list[InvoiceLineItem], edits: list[LineEdit]) -> None:
    by_number = {item.line_number: item for item in existing}
    for edit in edits:
        values = edit.model_dump()
        item = by_number.pop(edit.line_number, None)
        if item is None:
            session.add(InvoiceLineItem(invoice_id=invoice.id, **values))
        else:
            for field, value in values.items():
                setattr(item, field, value)
    for obsolete in by_number.values():
        session.delete(obsolete)


def has_duplicate_copies(session: Session, document_id: UUID) -> bool:
    return session.scalar(select(Document.id).where(Document.duplicate_of_document_id == document_id).limit(1)) is not None


def correct_invoice(session: Session, document_id: UUID, patch: ReviewPatch, settings: Settings) -> ReviewDetails:
    lock_workflow(session)
    document = require_document(session, document_id, lock=True)
    check_version(document, patch.expected_version)
    previous = document.status
    if previous != DocumentStatus.NEEDS_REVIEW:
        raise DocumentError(409, "INCOMPATIBLE_DOCUMENT_STATUS", "Only documents in NEEDS_REVIEW can be corrected.")
    invoice = require_candidate(session, document.id)
    original = latest_attempt(session, document.id)
    if original is None or original.completed_at is None or original.execution_metadata.get("error_code"):
        raise DocumentError(409, "EXTRACTION_NOT_COMPLETE", "The document has no successful extraction to review.")

    open_issues = {issue.id: issue for issue in document_issues(session, document.id)}
    acknowledgments = []
    for issue_id in patch.acknowledge_issue_ids:
        issue = open_issues.get(issue_id)
        if issue is None or issue.issue_code not in ACKNOWLEDGEABLE_CODES or issue.severity != Severity.WARNING:
            raise DocumentError(409, "ISSUE_NOT_ACKNOWLEDGEABLE", "Only active extraction uncertainty warnings can be acknowledged.")
        acknowledgments.append({"issue_id": str(issue.id), "code": issue.issue_code,
                                "field": issue.affected_field, "message": issue.message})

    items = invoice_items(session, invoice.id)
    before = candidate_details(invoice, items)
    if patch.fields is not None:
        for field, value in patch.fields.model_dump(exclude_unset=True).items():
            setattr(invoice, field, value)
    number = normalize_invoice_number(invoice.invoice_number)
    vendor_name = normalize_name(invoice.extracted_vendor_name or "")
    if (number, vendor_name) != (invoice.normalized_invoice_number, normalize_name(before.header.extracted_vendor_name or "")):
        if has_duplicate_copies(session, document.id):
            raise DocumentError(409, "CANONICAL_IDENTITY_LOCKED", "The identity is linked to confirmed duplicate copies.")
    invoice.normalized_invoice_number = number
    if patch.line_items is not None:
        replace_lines(session, invoice, items, patch.line_items)
    document.review_version += 1

    reviewed = record_workflow(session, document, INVOICE_REVIEWED, patch.reviewer, previous,
                               reason=patch.reason, review_version=document.review_version, acknowledged=acknowledgments,
                               extraction_attempt_id=str(original.id))
    # Revalidation reads the acknowledgment in this transaction before deciding the new status.
    session.flush()
    validate_document(session, document.id, revalidate=True, settings=settings)
    reviewed.event_metadata = {**reviewed.event_metadata, "new_status": document.status.value}
    after = candidate_details(invoice, invoice_items(session, invoice.id))
    if (before.header, before.line_items) != (after.header, after.line_items):
        record_workflow(session, document, INVOICE_CORRECTED, patch.reviewer, previous, reason=patch.reason,
                        review_version=document.review_version, before=before.model_dump(mode="json"),
                        after=after.model_dump(mode="json"))
    return review_details(session, document)


def resolve_duplicate(session: Session, document_id: UUID, resolution: DuplicateResolution, settings: Settings) -> DuplicateResult:
    lock_workflow(session)
    canonical = require_document(session, document_id, lock=True)
    check_version(canonical, resolution.expected_version)
    previous_status = canonical.status
    if previous_status not in DUPLICATE_STATUSES:
        raise DocumentError(409, "INCOMPATIBLE_DOCUMENT_STATUS", "The document cannot be selected as canonical in its current state.")

    invoice = require_candidate(session, canonical.id)
    catalog = vendor_catalog(session)
    match = match_vendor(invoice.extracted_vendor_name, catalog)
    number = normalize_invoice_number(invoice.invoice_number)
    vendor_id = invoice.vendor_id if canonical.status == DocumentStatus.APPROVED else None
    if vendor_id is None and match.vendor is not None:
        vendor_id = match.vendor.id
    requested = set(resolution.duplicate_document_ids)
    if canonical.id in requested or number is None or vendor_id is None:
        raise DocumentError(409, "DUPLICATE_GROUP_CHANGED", "The supplied documents do not form the current business duplicate group.")
    actual = matching_documents(session, number, vendor_id, catalog) - {canonical.id}
    if not actual or requested != actual:
        raise DocumentError(409, "DUPLICATE_GROUP_CHANGED", "The supplied documents must match the complete current business duplicate group.")

    duplicates = [require_document(session, copy_id, lock=True) for copy_id in sorted(actual)]
    for copy in duplicates:
        if copy.status in FINAL_DECISIONS or has_duplicate_copies(session, copy.id):
            raise DocumentError(409, "DUPLICATE_CANONICAL_CONFLICT", "A finalized invoice or an existing canonical invoice cannot become a copy.")

    timestamp = session.scalar(select(func.clock_timestamp()))
    metadata = {"reason": resolution.reason, "canonical_document_id": str(canonical.id),
                "duplicate_document_ids": list(map(str, sorted(actual))), "vendor_id": str(vendor_id),
                "normalized_invoice_number": number}
    for copy in duplicates:
        previous = copy.status
        copy.duplicate_of_document_id = canonical.id
        copy.status = DocumentStatus.DUPLICATE
        copy.review_version += 1
        for issue in document_issues(session, copy.id):
            issue.resolved_at = timestamp
        record_workflow(session, copy, BUSINESS_DUPLICATE_RESOLVED, resolution.reviewer, previous, **metadata)

    if canonical.status in MUTABLE_STATUSES:
        canonical.review_version += 1
        result = validate_document(session, canonical.id, revalidate=True, settings=settings)
        codes = {issue.issue_code for issue in result.issues}
    else:
        # The surviving pending or decided document can be checked without changing its workflow state.
        codes = {finding.code for finding in invoice_findings(session, invoice, match, set(), settings)}
    record_workflow(session, canonical, BUSINESS_DUPLICATE_RESOLVED, resolution.reviewer, previous_status,
                    remaining_issue_codes=sorted(codes), **metadata)
    return DuplicateResult(canonical_document_id=canonical.id, duplicate_document_ids=sorted(actual),
                           status=canonical.status, review_version=canonical.review_version, remaining_issue_codes=sorted(codes))
