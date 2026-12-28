from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.automation_context import AUTOMATION_ACTOR, execution_metadata
from app.config import Settings
from app.document_errors import DocumentError
from app.invoice_normalization import normalize_invoice_number, normalize_name
from app.models import ApprovalDecision, ApprovalRequest, Document, DocumentStatus
from app.review_schemas import ApprovalHistory, DecisionDetails, MakeDecision, SubmissionDetails, SubmitApproval
from app.review_service import require_candidate
from app.validation_rules import REVIEW_SEVERITIES, match_vendor
from app.validation_service import (
    document_issues, invoice_findings, latest_validation, matching_documents, require_document, vendor_catalog,
)
from app.workflow_audit import APPROVAL_REQUESTED, INVOICE_APPROVED, INVOICE_REJECTED, record_workflow
from app.workflow_lock import lock_workflow


def approval_history(session: Session, document: Document) -> ApprovalHistory:
    submission = session.get(ApprovalRequest, document.id)
    decisions = session.scalars(select(ApprovalDecision).where(
        ApprovalDecision.document_id == document.id,
    ).order_by(ApprovalDecision.created_at, ApprovalDecision.id))
    return ApprovalHistory(
        document_id=document.id, status=document.status,
        submission=SubmissionDetails.model_validate(submission) if submission else None,
        decisions=[DecisionDetails.model_validate(decision) for decision in decisions],
    )


def check_approval_readiness(session: Session, document: Document, settings: Settings) -> tuple[UUID, str]:
    invoice = require_candidate(session, document.id)
    catalog = vendor_catalog(session)
    match = match_vendor(invoice.extracted_vendor_name, catalog)
    number = normalize_invoice_number(invoice.invoice_number)
    if match.vendor is None or number is None:
        raise DocumentError(409, "APPROVAL_VALIDATION_FAILED", "Approval requires an exact vendor match and an invoice number.")
    peers = matching_documents(session, number, match.vendor.id, catalog) - {document.id}
    if peers:
        raise DocumentError(409, "UNRESOLVED_BUSINESS_DUPLICATE", "Resolve the current business duplicate group before approval.")
    findings = invoice_findings(session, invoice, match, peers, settings)
    if any(issue.severity in REVIEW_SEVERITIES for issue in [*findings, *document_issues(session, document.id)]):
        raise DocumentError(409, "APPROVAL_VALIDATION_FAILED", "The invoice still has findings that require review.")
    if invoice.vendor_id != match.vendor.id or invoice.normalized_invoice_number != number:
        raise DocumentError(409, "APPROVAL_IDENTITY_CHANGED", "The current invoice identity differs from the validated identity.")
    return match.vendor.id, number


def submit_for_approval(session: Session, document_id: UUID, payload: SubmitApproval, settings: Settings,
                        *, execution_id: str | None = None) -> ApprovalHistory:
    lock_workflow(session)
    document = require_document(session, document_id, lock=True)
    if document.status != DocumentStatus.VALIDATED or session.get(ApprovalRequest, document.id) is not None:
        raise DocumentError(409, "INCOMPATIBLE_DOCUMENT_STATUS", "Only validated invoices can be submitted once for approval.")
    validation = latest_validation(session, document.id)
    if validation is None or validation.event_metadata.get("outcome") != DocumentStatus.VALIDATED:
        raise DocumentError(409, "APPROVAL_VALIDATION_FAILED", "The invoice has no successful business validation.")
    vendor_id, number = check_approval_readiness(session, document, settings)
    if execution_id and payload.demo_slot is not None:
        raise DocumentError(409, "AUTOMATION_DEMO_SLOT_FORBIDDEN", "Automation cannot reserve an approval demonstration slot.")
    if payload.demo_slot is not None:
        if session.scalar(select(ApprovalRequest.document_id).where(ApprovalRequest.demo_slot == payload.demo_slot)) is not None:
            raise DocumentError(409, "DEMO_SLOT_TAKEN", "This synthetic demo outcome already has a designated invoice.")
    submitter = AUTOMATION_ACTOR if execution_id else payload.submitter
    session.add(ApprovalRequest(document_id=document.id, submitter=submitter, vendor_id=vendor_id,
                                normalized_invoice_number=number, demo_slot=payload.demo_slot,
                                created_at=func.clock_timestamp()))
    document.status = DocumentStatus.PENDING_APPROVAL
    record_workflow(session, document, APPROVAL_REQUESTED, submitter, DocumentStatus.VALIDATED,
                    vendor_id=str(vendor_id), normalized_invoice_number=number, demo_slot=payload.demo_slot,
                    **execution_metadata(execution_id))
    session.flush()
    return approval_history(session, document)


def decide_approval(session: Session, document_id: UUID, payload: MakeDecision, settings: Settings) -> ApprovalHistory:
    lock_workflow(session)
    document = require_document(session, document_id, lock=True)
    if document.status != DocumentStatus.PENDING_APPROVAL:
        raise DocumentError(409, "INCOMPATIBLE_DOCUMENT_STATUS", "Only pending approval requests can receive a decision.")
    submission = session.get(ApprovalRequest, document.id)
    if submission is None:
        raise DocumentError(409, "APPROVAL_REQUEST_NOT_FOUND", "The document has no recorded submission.")
    if session.scalar(select(ApprovalDecision.id).where(ApprovalDecision.document_id == document.id)) is not None:
        raise DocumentError(409, "APPROVAL_ALREADY_DECIDED", "The invoice already has a final decision.")
    if submission.demo_slot is not None and submission.demo_slot != payload.decision:
        raise DocumentError(409, "DEMO_OUTCOME_MISMATCH", "This synthetic demo submission has a different designated outcome.")
    if payload.decision == "APPROVED":
        if normalize_name(submission.submitter) == normalize_name(payload.approver):
            raise DocumentError(409, "SELF_APPROVAL_FORBIDDEN", "The submitter and approver must have different identities.")
        identity = check_approval_readiness(session, document, settings)
        if identity != (submission.vendor_id, submission.normalized_invoice_number):
            raise DocumentError(409, "APPROVAL_IDENTITY_CHANGED", "The invoice identity has changed since submission.")

    decision = ApprovalDecision(document_id=document.id, decision=payload.decision, actor=payload.approver,
                                comments=payload.comment, created_at=func.clock_timestamp())
    session.add(decision)
    document.status = DocumentStatus(payload.decision)
    session.flush()
    event = INVOICE_APPROVED if document.status == DocumentStatus.APPROVED else INVOICE_REJECTED
    record_workflow(session, document, event, payload.approver, DocumentStatus.PENDING_APPROVAL,
                    comment=payload.comment, decision_id=str(decision.id), submitter=submission.submitter,
                    vendor_id=str(submission.vendor_id), normalized_invoice_number=submission.normalized_invoice_number,
                    demo_slot=submission.demo_slot)
    return approval_history(session, document)
