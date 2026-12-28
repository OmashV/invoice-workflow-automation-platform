from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.approval_service import approval_history, decide_approval, submit_for_approval
from app.config import Settings
from app.db import get_engine
from app.document_routes import READ_ERRORS, DocumentRoute
from app.document_schemas import DocumentMetadata, ErrorResponse
from app.models import Document, DocumentStatus, ValidationIssue
from app.review_schemas import (
    ApprovalHistory, DuplicateResolution, DuplicateResult, MakeDecision, ReviewDetails, ReviewPatch, ReviewQueuePage,
    SubmitApproval,
)
from app.review_service import correct_invoice, resolve_duplicate, review_details
from app.validation_service import require_document

router = APIRouter(prefix="/api/v1", tags=["Review and approval"], route_class=DocumentRoute)
WRITE_ERRORS = {**READ_ERRORS, 409: {"model": ErrorResponse}}


@router.get("/review/queue", responses=READ_ERRORS)
def review_queue(
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    issue_code: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    severity: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
) -> ReviewQueuePage:
    query = select(Document).where(Document.status == DocumentStatus.NEEDS_REVIEW)
    if issue_code is not None or severity is not None:
        issues = select(ValidationIssue.id).where(
            ValidationIssue.document_id == Document.id, ValidationIssue.resolved_at.is_(None),
        )
        if issue_code is not None:
            issues = issues.where(ValidationIssue.issue_code == issue_code)
        if severity is not None:
            issues = issues.where(ValidationIssue.severity == severity)
        query = query.where(issues.exists())
    query = query.order_by(Document.created_at, Document.id).limit(limit).offset(offset)
    with Session(get_engine()) as session:
        return ReviewQueuePage(items=[DocumentMetadata.model_validate(doc) for doc in session.scalars(query)],
                               limit=limit, offset=offset)


@router.get("/documents/{document_id}/review", responses=READ_ERRORS)
def read_review(document_id: UUID, include_resolved: bool = False) -> ReviewDetails:
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        return review_details(session, require_document(session, document_id), include_resolved=include_resolved)


@router.patch("/documents/{document_id}/review", responses=WRITE_ERRORS)
def patch_review(document_id: UUID, payload: ReviewPatch) -> ReviewDetails:
    with Session(get_engine()) as session, session.begin():
        return correct_invoice(session, document_id, payload, Settings())


@router.post("/documents/{document_id}/resolve-duplicate", responses=WRITE_ERRORS)
def mark_canonical(document_id: UUID, payload: DuplicateResolution) -> DuplicateResult:
    with Session(get_engine()) as session, session.begin():
        return resolve_duplicate(session, document_id, payload, Settings())


@router.post("/documents/{document_id}/submit-for-approval", responses=WRITE_ERRORS)
def submit_reviewed_invoice(document_id: UUID, payload: SubmitApproval) -> ApprovalHistory:
    with Session(get_engine()) as session, session.begin():
        return submit_for_approval(session, document_id, payload, Settings())


@router.post("/documents/{document_id}/decision", responses=WRITE_ERRORS)
def record_decision(document_id: UUID, payload: MakeDecision) -> ApprovalHistory:
    with Session(get_engine()) as session, session.begin():
        return decide_approval(session, document_id, payload, Settings())


@router.get("/documents/{document_id}/approvals", responses=READ_ERRORS)
def read_approvals(document_id: UUID) -> ApprovalHistory:
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        return approval_history(session, require_document(session, document_id))
