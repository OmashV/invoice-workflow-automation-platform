from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from app.db import get_engine
from app.document_routes import READ_ERRORS, DocumentRoute
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt

router = APIRouter(prefix="/api/v1", tags=["Business application"], route_class=DocumentRoute)


class Overview(BaseModel):
    total_documents: int
    status_counts: dict[DocumentStatus, int]
    successful_extractions: int


class AuditEntry(BaseModel):
    id: UUID
    document_id: UUID
    event_type: str
    actor: str
    created_at: datetime
    previous_status: str | None
    new_status: str | None
    error_code: str | None
    execution_id: str | None


class AuditPage(BaseModel):
    items: list[AuditEntry]
    limit: int
    offset: int


@router.get("/overview", responses=READ_ERRORS)
def overview() -> Overview:
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        counts = dict(session.execute(select(Document.status, func.count()).group_by(Document.status)).all())
        extracted = session.scalar(select(func.count(func.distinct(ExtractionAttempt.document_id))).where(
            ExtractionAttempt.completed_at.is_not(None), ExtractionAttempt.structured_output.is_not(None),
            ExtractionAttempt.execution_metadata["error_code"].as_string().is_(None),
        ))
        return Overview(total_documents=sum(counts.values()), status_counts=counts, successful_extractions=extracted)


@router.get("/audit/events", responses=READ_ERRORS)
def audit_history(
    q: Annotated[str | None, Query(min_length=1, max_length=160)] = None,
    event_type: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    actor: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    document_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> AuditPage:
    statement = select(AuditEvent)
    if q:
        term = q.strip()
        if term:
            statement = statement.where(or_(AuditEvent.event_type.icontains(term, autoescape=True),
                                            AuditEvent.actor.icontains(term, autoescape=True),
                                            cast(AuditEvent.document_id, String).icontains(term, autoescape=True)))
    if event_type:
        statement = statement.where(AuditEvent.event_type == event_type)
    if actor:
        statement = statement.where(AuditEvent.actor.icontains(actor, autoescape=True))
    if document_id:
        statement = statement.where(AuditEvent.document_id == document_id)
    statement = statement.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(limit).offset(offset)
    with Session(get_engine()) as session:
        items = []
        for event in session.scalars(statement):
            details = event.event_metadata
            items.append(AuditEntry(id=event.id, document_id=event.document_id, event_type=event.event_type, actor=event.actor,
                                    created_at=event.created_at, previous_status=details.get("previous_status"),
                                    new_status=details.get("new_status") or details.get("outcome"),
                                    error_code=details.get("error_code"), execution_id=details.get("automation_execution_id")))
        return AuditPage(items=items, limit=limit, offset=offset)
