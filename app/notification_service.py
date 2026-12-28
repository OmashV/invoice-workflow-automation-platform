import logging
import smtplib
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from uuid import UUID, uuid4

from sqlalchemy import Engine, String, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.automation_context import execution_metadata
from app.automation_policy import RETRYABLE_EXTRACTION_ERRORS
from app.automation_service import RECOVERED
from app.config import Settings
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt, Notification, NotificationState, NotificationType
from app.validation_service import REVIEW_EVENT
from app.workflow_audit import APPROVAL_REQUESTED, INVOICE_APPROVED, INVOICE_REJECTED

logger = logging.getLogger(__name__)
DELIVERED = "NOTIFICATION_DELIVERED"
DELIVERY_FAILED = "NOTIFICATION_DELIVERY_FAILED"
ACTOR = "local-notifications"
SENDER = "invoices@example.invalid"
LEASE = timedelta(minutes=5)
EVENT_TYPES = {
    REVIEW_EVENT: NotificationType.REVIEW_REQUIRED,
    APPROVAL_REQUESTED: NotificationType.APPROVAL_REQUESTED,
    INVOICE_APPROVED: NotificationType.INVOICE_APPROVED,
    INVOICE_REJECTED: NotificationType.INVOICE_REJECTED,
    "EXTRACTION_FAILED": NotificationType.PROCESSING_FAILED,
    RECOVERED: NotificationType.PROCESSING_FAILED,
}
MAIL = {
    NotificationType.REVIEW_REQUIRED: ("review@example.invalid", "Invoice requires review"),
    NotificationType.APPROVAL_REQUESTED: ("approvals@example.invalid", "Invoice submitted for approval"),
    NotificationType.INVOICE_APPROVED: ("finance@example.invalid", "Invoice approved"),
    NotificationType.INVOICE_REJECTED: ("finance@example.invalid", "Invoice rejected"),
    NotificationType.PROCESSING_FAILED: ("operations@example.invalid", "Invoice processing failed"),
}


def materialize(session: Session, settings: Settings, limit: int) -> int:
    details = AuditEvent.event_metadata
    extraction = select(ExtractionAttempt.id).where(ExtractionAttempt.document_id == AuditEvent.document_id).order_by(
        ExtractionAttempt.created_at.desc(), ExtractionAttempt.id.desc(),
    ).limit(1).correlate(AuditEvent).scalar_subquery()
    attempts = select(func.count()).select_from(ExtractionAttempt).where(
        ExtractionAttempt.document_id == AuditEvent.document_id,
    ).correlate(AuditEvent).scalar_subquery()
    terminal_failure = and_(
        AuditEvent.event_type.in_(("EXTRACTION_FAILED", RECOVERED)), Document.status == DocumentStatus.FAILED,
        details["extraction_attempt_id"].as_string() == cast(extraction, String),
        or_(details["error_code"].as_string().not_in(RETRYABLE_EXTRACTION_ERRORS), attempts > settings.automation_retry_limit),
    )
    entered_review = and_(AuditEvent.event_type == REVIEW_EVENT, details["outcome"].as_string() == "NEEDS_REVIEW",
                          details["previous_status"].as_string().in_(("EXTRACTED", "VALIDATED")))
    decision_events = or_(
        and_(AuditEvent.event_type == APPROVAL_REQUESTED, details["new_status"].as_string() == "PENDING_APPROVAL"),
        and_(AuditEvent.event_type == INVOICE_APPROVED, details["new_status"].as_string() == "APPROVED"),
        and_(AuditEvent.event_type == INVOICE_REJECTED, details["new_status"].as_string() == "REJECTED"),
    )
    already_materialized = select(Notification.id).where(Notification.source_event_id == AuditEvent.id).exists()
    events = list(session.scalars(select(AuditEvent).join(Document, Document.id == AuditEvent.document_id).where(
        ~already_materialized, or_(entered_review, decision_events, terminal_failure),
    ).order_by(AuditEvent.created_at, AuditEvent.id).limit(limit).with_for_update(of=AuditEvent, skip_locked=True)))
    if not events:
        return 0
    values = []
    for event in events:
        kind = EVENT_TYPES[event.event_type]
        values.append({"source_event_id": event.id, "document_id": event.document_id, "notification_type": kind,
                       "recipient": MAIL[kind][0]})
    statement = insert(Notification).values(values).on_conflict_do_nothing(index_elements=[Notification.source_event_id])
    return len(list(session.scalars(statement.returning(Notification.id))))


@dataclass(frozen=True)
class DeliveryClaim:
    id: UUID
    token: UUID
    document_id: UUID
    notification_type: NotificationType
    recipient: str


def message_id(notification_id: UUID) -> str:
    return f"invoice-notification-{notification_id}@example.invalid"


def send_mail(claim: DeliveryClaim, timeout: float) -> None:
    recipient, subject = MAIL[claim.notification_type]
    if claim.recipient != recipient:
        raise ValueError("Invalid local notification recipient")
    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = recipient
    message["Subject"] = subject
    message["Message-ID"] = f"<{message_id(claim.id)}>"
    message.set_content(f"{subject}.\n\nDocument ID: {claim.document_id}\n\n"
                        "Synthetic invoice workflow. Open the local invoice application to view the record.\n")
    smtp = smtplib.SMTP("mailpit", 1025, timeout=timeout)
    try:
        smtp.send_message(message, from_addr=SENDER, to_addrs=[recipient])
    finally:
        # A failed QUIT does not undo Mailpit's acceptance of the DATA command.
        with suppress(smtplib.SMTPException, OSError):
            smtp.quit()
        with suppress(OSError):
            smtp.close()


def record_delivery(session: Session, row: Notification, event_type: str, execution_id: str | None) -> None:
    details = {"notification_id": str(row.id), "notification_type": row.notification_type.value,
               "state": row.state.value, "attempt_count": row.attempt_count, "error_code": row.last_error_code,
               **execution_metadata(execution_id)}
    session.add(AuditEvent(document_id=row.document_id, event_type=event_type, actor=ACTOR, event_metadata=details))


def mark_failure(session: Session, row: Notification, now: datetime, error: str, settings: Settings,
                 execution_id: str | None) -> NotificationState:
    row.last_error_code = error
    row.claim_token = row.lease_expires_at = None
    if row.attempt_count >= settings.notification_max_attempts:
        row.state = NotificationState.FAILED
        row.next_attempt_at = None
    else:
        row.state = NotificationState.RETRY
        row.next_attempt_at = now + timedelta(seconds=settings.notification_retry_delay_seconds)
    record_delivery(session, row, DELIVERY_FAILED, execution_id)
    logger.warning("notification_delivery_failed id=%s code=%s state=%s", row.id, error, row.state.value)
    return row.state


def recover_expired(engine: Engine, settings: Settings, execution_id: str | None, limit: int) -> int:
    with Session(engine) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        rows = list(session.scalars(select(Notification).where(or_(
            and_(Notification.state == NotificationState.SENDING, Notification.lease_expires_at <= now),
            and_(Notification.state == NotificationState.RETRY, Notification.attempt_count >= settings.notification_max_attempts),
        )).order_by(Notification.updated_at, Notification.id).limit(limit).with_for_update(skip_locked=True)))
        for row in rows:
            error = "DELIVERY_LEASE_EXPIRED" if row.state == NotificationState.SENDING else "RETRY_BUDGET_EXHAUSTED"
            mark_failure(session, row, now, error, settings, execution_id)
        return len(rows)


def claim_due(engine: Engine, settings: Settings, excluded: set[UUID]) -> DeliveryClaim | None:
    with Session(engine) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        row = session.scalar(select(Notification).where(
            Notification.state.in_((NotificationState.PENDING, NotificationState.RETRY)), Notification.next_attempt_at <= now,
            Notification.attempt_count < settings.notification_max_attempts, Notification.id.not_in(excluded),
        ).order_by(Notification.next_attempt_at, Notification.created_at, Notification.id).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        token = uuid4()
        row.state = NotificationState.SENDING
        row.attempt_count += 1
        row.last_attempt_at = now
        row.claim_token = token
        row.lease_expires_at = now + LEASE
        row.next_attempt_at = None
        return DeliveryClaim(row.id, token, row.document_id, row.notification_type, row.recipient)


def complete_delivery(engine: Engine, claim: DeliveryClaim, error: str | None, settings: Settings,
                      execution_id: str | None) -> NotificationState | None:
    with Session(engine) as session, session.begin():
        row = session.get(Notification, claim.id, with_for_update=True)
        if row is None or row.state != NotificationState.SENDING or row.claim_token != claim.token:
            return None
        now = session.scalar(select(func.clock_timestamp()))
        if error is not None:
            return mark_failure(session, row, now, error, settings, execution_id)
        row.state = NotificationState.SENT
        row.claim_token = row.lease_expires_at = None
        row.sent_at = now
        row.last_error_code = None
        record_delivery(session, row, DELIVERED, execution_id)
        return row.state


def dispatch(engine: Engine, settings: Settings, limit: int, execution_id: str | None) -> dict[str, int]:
    report = {"attempted": 0, "sent": 0, "retry": 0, "failed": 0, "claim_lost": 0,
              "recovered": recover_expired(engine, settings, execution_id, limit)}
    attempted = set()
    for _ in range(limit):
        claim = claim_due(engine, settings, attempted)
        if claim is None:
            break
        attempted.add(claim.id)
        error = None
        try:
            send_mail(claim, settings.notification_smtp_timeout_seconds)
        except TimeoutError:
            error = "SMTP_TIMEOUT"
        except smtplib.SMTPResponseException:
            error = "SMTP_REJECTED"
        except (smtplib.SMTPException, OSError):
            error = "SMTP_UNAVAILABLE"
        except ValueError:
            error = "INVALID_LOCAL_RECIPIENT"
        state = complete_delivery(engine, claim, error, settings, execution_id)
        report["attempted"] += 1
        report[state.value.lower() if state else "claim_lost"] += 1
    return report
