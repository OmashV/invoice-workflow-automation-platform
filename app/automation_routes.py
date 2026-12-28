from uuid import UUID

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.automation_context import RequiredExecutionId
from app.automation_service import (
    AutomationStatus, FailedAction, WorkPage, WorkRequest, automation_status, record_failed_action, select_work,
)
from app.config import Settings
from app.db import get_engine
from app.document_routes import READ_ERRORS, DocumentRoute

router = APIRouter(prefix="/api/v1/automation", tags=["Automation"], route_class=DocumentRoute)


@router.post("/work", responses=READ_ERRORS)
def get_work(request: WorkRequest, execution_id: RequiredExecutionId) -> WorkPage:
    with Session(get_engine()) as session, session.begin():
        return select_work(session, request, Settings(), execution_id)


@router.get("/documents/{document_id}", responses=READ_ERRORS)
def inspect_work(document_id: UUID) -> AutomationStatus:
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        return automation_status(session, document_id, Settings())


@router.post("/documents/{document_id}/failed-action", responses=READ_ERRORS)
def report_failure(document_id: UUID, failure: FailedAction, execution_id: RequiredExecutionId) -> dict[str, bool]:
    with Session(get_engine()) as session, session.begin():
        return {"recorded": record_failed_action(session, document_id, failure, Settings(), execution_id)}
