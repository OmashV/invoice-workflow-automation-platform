from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy.orm import Session

from app.automation_context import AutomationActionResult, ExecutionId
from app.config import Settings
from app.db import get_engine
from app.document_routes import READ_ERRORS, DocumentRoute
from app.document_errors import DocumentError
from app.document_schemas import ErrorResponse
from app.models import ValidationIssue
from app.validation_schemas import IssueDetails, IssuePage, ValidationResult
from app.validation_service import issue_query, require_document, validate_document, validation_result

router = APIRouter(prefix="/api/v1", tags=["Validation"], route_class=DocumentRoute)


@router.post("/documents/{document_id}/validate", responses={**READ_ERRORS, 409: {"model": ErrorResponse}})
def validate(document_id: UUID, revalidate: bool = False, execution_id: ExecutionId = None) -> ValidationResult | AutomationActionResult:
    if execution_id and revalidate:
        raise DocumentError(409, "AUTOMATION_REVALIDATION_FORBIDDEN", "Automation can run initial validation only.")
    with Session(get_engine()) as session, session.begin():
        result = validate_document(session, document_id, revalidate=revalidate, settings=Settings(), execution_id=execution_id)
        return AutomationActionResult(document_id=document_id, status=result.status) if execution_id else result


@router.get("/documents/{document_id}/validation", responses=READ_ERRORS)
def read_validation(document_id: UUID, include_resolved: bool = False) -> ValidationResult:
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        return validation_result(session, require_document(session, document_id), include_resolved=include_resolved)


@router.get("/validation/issues", responses=READ_ERRORS)
def list_issues(
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    document_id: UUID | None = None,
    issue_code: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    severity: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    resolved: bool = False,
) -> IssuePage:
    query = issue_query().where(ValidationIssue.resolved_at.is_not(None) if resolved else ValidationIssue.resolved_at.is_(None))
    if document_id is not None:
        query = query.where(ValidationIssue.document_id == document_id)
    if issue_code is not None:
        query = query.where(ValidationIssue.issue_code == issue_code)
    if severity is not None:
        query = query.where(ValidationIssue.severity == severity)
    with Session(get_engine()) as session:
        items = session.scalars(query.limit(limit).offset(offset))
        return IssuePage(items=[IssueDetails.model_validate(issue) for issue in items], limit=limit, offset=offset)
