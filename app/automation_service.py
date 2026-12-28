import json
import logging
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import String, and_, case, cast, func, select, true
from sqlalchemy.orm import Session

from app.automation_context import AUTOMATION_ACTOR, execution_metadata
from app.automation_policy import RETRYABLE_EXTRACTION_ERRORS, RETRYABLE_HTTP_STATUSES
from app.config import Settings
from app.extraction_service import audit, invoice_for, latest_attempt
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt
from app.validation_service import COMPLETED_EVENT, require_document
from app.workflow_lock import try_extraction_lease

logger = logging.getLogger(__name__)
ACTION_FAILED = "AUTOMATION_ACTION_FAILED"
RECOVERED = "EXTRACTION_RECOVERED"
RECOVERED_CODE = "EXTRACTION_STALE_RECOVERED"
AUDITED_STAGES = {
    "EXTRACTION_STARTED", "EXTRACTION_COMPLETED", "EXTRACTION_FAILED", "EXTRACTION_RETRIED", RECOVERED,
    COMPLETED_EVENT, "VALIDATION_REQUIRES_REVIEW", "APPROVAL_REQUESTED", ACTION_FAILED,
}
ACTION_STATES = {DocumentStatus.RECEIVED, DocumentStatus.FAILED, DocumentStatus.EXTRACTED, DocumentStatus.VALIDATED}
Action = Literal["extract", "retry_extraction", "validate", "submit"]


class WorkRequest(BaseModel):
    document_ids: list[UUID] | None = Field(default=None, max_length=25)


class WorkItem(BaseModel):
    document_id: UUID
    status: DocumentStatus
    action: Action | None
    revision: datetime


class WorkPage(BaseModel):
    items: list[WorkItem]
    recovered: int


class StageEvent(BaseModel):
    event_type: str
    execution_id: str
    error_code: str | None = None
    created_at: datetime


class AutomationStatus(WorkItem):
    events: list[StageEvent]


class FailedAction(BaseModel):
    expected_status: DocumentStatus
    revision: datetime
    http_status: int = Field(ge=0, le=599)
    error_code: Annotated[str, Field(pattern=r"^[A-Z0-9_]{1,64}$")]


def work_query(settings: Settings, *, only_eligible: bool = False):
    delay = timedelta(seconds=settings.automation_retry_delay_seconds)
    last_validation = select(func.max(AuditEvent.created_at)).where(
        AuditEvent.document_id == Document.id, AuditEvent.event_type == COMPLETED_EVENT,
    ).correlate(Document).scalar_subquery()
    revision = func.greatest(Document.updated_at, last_validation)
    reports = select(
        func.count().label("count"), func.max(AuditEvent.created_at).label("last"),
        func.bool_or(AuditEvent.event_metadata["retryable"].as_boolean().is_(False)).label("blocked"),
    ).where(
        AuditEvent.document_id == Document.id, AuditEvent.event_type == ACTION_FAILED,
        AuditEvent.event_metadata["status"].as_string() == cast(Document.status, String),
        AuditEvent.created_at >= revision,
    ).correlate(Document).lateral()
    latest = select(ExtractionAttempt.completed_at, ExtractionAttempt.execution_metadata["error_code"].as_string().label("error")).where(
        ExtractionAttempt.document_id == Document.id,
    ).order_by(ExtractionAttempt.created_at.desc(), ExtractionAttempt.id.desc()).limit(1).correlate(Document).lateral()
    attempt_count = select(func.count()).select_from(ExtractionAttempt).where(
        ExtractionAttempt.document_id == Document.id,
    ).correlate(Document).scalar_subquery()
    now = func.statement_timestamp()
    retry = and_(Document.status == DocumentStatus.FAILED, latest.c.error.in_(RETRYABLE_EXTRACTION_ERRORS),
                 latest.c.completed_at <= now - delay, attempt_count <= settings.automation_retry_limit)
    stage = case(
        (Document.status == DocumentStatus.RECEIVED, "extract"), (retry, "retry_extraction"),
        (Document.status == DocumentStatus.EXTRACTED, "validate"), (Document.status == DocumentStatus.VALIDATED, "submit"),
    )
    action = case((and_(func.coalesce(reports.c.blocked, False).is_(False), reports.c.count <= settings.automation_retry_limit,
                        func.coalesce(reports.c.last <= now - delay, True)), stage))
    query = select(Document.id.label("document_id"), Document.status, action.label("action"), revision.label("revision")).select_from(
        Document,
    ).outerjoin(latest, true()).join(reports, true())
    return query.where(Document.status.in_(ACTION_STATES), action.is_not(None)) if only_eligible else query


def recover_stale(session: Session, settings: Settings, execution_id: str, ids: list[UUID] | None) -> int:
    cutoff = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=settings.automation_stale_processing_seconds)
    query = select(Document.id).where(Document.status == DocumentStatus.PROCESSING, Document.updated_at < cutoff)
    if ids is not None:
        query = query.where(Document.id.in_(ids))
    candidates = list(session.scalars(query.order_by(Document.updated_at, Document.id).limit(settings.automation_batch_size)))
    recovered = 0
    for document_id in candidates:
        if not try_extraction_lease(session, document_id):
            continue
        document = session.get(Document, document_id, with_for_update=True)
        if document is None or document.status != DocumentStatus.PROCESSING or document.updated_at >= cutoff:
            continue
        attempt = latest_attempt(session, document_id)
        if attempt is None or attempt.completed_at is not None or attempt.started_at >= cutoff or invoice_for(session, document_id):
            continue
        attempt.completed_at = session.scalar(select(func.clock_timestamp()))
        attempt.execution_metadata = {**attempt.execution_metadata, "error_code": RECOVERED_CODE}
        document.status = DocumentStatus.FAILED
        audit(session, document_id, attempt.id, RECOVERED, execution_id=execution_id, error_code=RECOVERED_CODE,
              previous_status="PROCESSING", new_status="FAILED")
        recovered += 1
    return recovered


def select_work(session: Session, request: WorkRequest, settings: Settings, execution_id: str) -> WorkPage:
    recovered = recover_stale(session, settings, execution_id, request.document_ids)
    query = work_query(settings, only_eligible=True)
    if request.document_ids is not None:
        query = query.where(Document.id.in_(request.document_ids))
    rows = session.execute(query.order_by(Document.updated_at, Document.id).limit(settings.automation_batch_size)).mappings()
    page = WorkPage(items=[WorkItem.model_validate(row) for row in rows], recovered=recovered)
    logger.info(json.dumps({"event": "automation_work_selected", "selected": len(page.items), "recovered": recovered,
                            **execution_metadata(execution_id)}))
    return page


def automation_status(session: Session, document_id: UUID, settings: Settings) -> AutomationStatus:
    require_document(session, document_id)
    item = session.execute(work_query(settings).where(Document.id == document_id)).mappings().one()
    events = session.scalars(select(AuditEvent).where(
        AuditEvent.document_id == document_id, AuditEvent.actor == AUTOMATION_ACTOR, AuditEvent.event_type.in_(AUDITED_STAGES),
        AuditEvent.event_metadata["automation_execution_id"].as_string().is_not(None),
    ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(30))
    return AutomationStatus(**item, events=[StageEvent(
        event_type=event.event_type, execution_id=event.event_metadata["automation_execution_id"],
        error_code=event.event_metadata.get("error_code"), created_at=event.created_at,
    ) for event in events])


def record_failed_action(session: Session, document_id: UUID, failure: FailedAction, settings: Settings, execution_id: str) -> bool:
    document = require_document(session, document_id, lock=True)
    if (failure.http_status != 0 and failure.http_status < 400) or document.status not in ACTION_STATES:
        return False
    if document.status != failure.expected_status or failure.error_code in {
        "EXTRACTION_IN_PROGRESS", "EXTRACTION_CLAIM_LOST", "AUTOMATION_RETRY_NOT_ELIGIBLE",
    }:
        return False
    item = session.execute(work_query(settings).where(Document.id == document_id)).mappings().one()
    if failure.revision != item["revision"]:
        return False
    recorded = session.scalar(select(AuditEvent.id).where(
        AuditEvent.document_id == document_id, AuditEvent.event_type == ACTION_FAILED, AuditEvent.created_at >= failure.revision,
        AuditEvent.event_metadata["automation_execution_id"].as_string() == execution_id,
        AuditEvent.event_metadata["status"].as_string() == document.status.value,
    ).limit(1))
    if recorded is not None:
        return False
    details = {"status": document.status.value, "http_status": failure.http_status, "error_code": failure.error_code,
               "retryable": failure.http_status in RETRYABLE_HTTP_STATUSES, **execution_metadata(execution_id)}
    session.add(AuditEvent(document_id=document_id, actor=AUTOMATION_ACTOR, event_type=ACTION_FAILED,
                           event_metadata=details, created_at=func.clock_timestamp()))
    logger.info(json.dumps({"event": "automation_action_failed", "document_id": str(document.id), **details}))
    return True
