from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, computed_field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.automation_context import ExecutionId
from app.config import Settings
from app.db import get_engine
from app.document_routes import READ_ERRORS, DocumentRoute
from app.models import Notification, NotificationState, NotificationType
from app.notification_service import dispatch, materialize

router = APIRouter(prefix="/api/v1/notifications", tags=["Notifications"], route_class=DocumentRoute)


class NotificationDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_event_id: UUID
    document_id: UUID
    notification_type: NotificationType
    recipient: str
    state: NotificationState
    attempt_count: int
    created_at: datetime
    updated_at: datetime
    next_attempt_at: datetime | None
    last_attempt_at: datetime | None
    sent_at: datetime | None
    last_error_code: str | None

    @computed_field
    @property
    def retry_count(self) -> int:
        return max(0, self.attempt_count - 1)


class NotificationPage(BaseModel):
    items: list[NotificationDetails]
    limit: int
    offset: int


class MaterializationResult(BaseModel):
    created: int


class DispatchResult(BaseModel):
    attempted: int
    sent: int
    retry: int
    failed: int
    recovered: int
    claim_lost: int


@router.get("", responses=READ_ERRORS)
def notifications(
    notification_type: NotificationType | None = None,
    state: NotificationState | None = None,
    recipient: Annotated[str | None, Query(min_length=1, max_length=254)] = None,
    document_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> NotificationPage:
    statement = select(Notification)
    for field, value in ((Notification.notification_type, notification_type), (Notification.state, state),
                         (Notification.recipient, recipient), (Notification.document_id, document_id)):
        if value is not None:
            statement = statement.where(field == value)
    statement = statement.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).offset(offset)
    with Session(get_engine()) as session:
        return NotificationPage(items=[NotificationDetails.model_validate(row) for row in session.scalars(statement)],
                                limit=limit, offset=offset)


@router.post("/materialize", responses=READ_ERRORS)
def materialize_notifications(limit: Annotated[int, Query(ge=1, le=100)] = 100) -> MaterializationResult:
    with Session(get_engine()) as session, session.begin():
        return MaterializationResult(created=materialize(session, Settings(), limit))


@router.post("/dispatch", responses=READ_ERRORS)
def dispatch_notifications(limit: Annotated[int, Query(ge=1, le=25)] = 25, execution_id: ExecutionId = None) -> DispatchResult:
    return DispatchResult(**dispatch(get_engine(), Settings(), limit, execution_id))
