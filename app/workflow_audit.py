from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import AuditEvent, Document, DocumentStatus

INVOICE_CORRECTED = "INVOICE_CORRECTED"
INVOICE_REVIEWED = "INVOICE_REVIEWED"
BUSINESS_DUPLICATE_RESOLVED = "BUSINESS_DUPLICATE_RESOLVED"
APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
INVOICE_APPROVED = "INVOICE_APPROVED"
INVOICE_REJECTED = "INVOICE_REJECTED"


def record_workflow(session: Session, document: Document, event_type: str, actor: str,
                    previous: DocumentStatus, **details) -> AuditEvent:
    event = AuditEvent(document_id=document.id, event_type=event_type, actor=actor, event_metadata={
        "previous_status": previous.value, "new_status": document.status.value, **details,
    }, created_at=func.clock_timestamp())
    session.add(event)
    return event
