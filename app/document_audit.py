from sqlalchemy.orm import Session

from app.models import AuditEvent, Document


def record_upload(session: Session, document: Document, filename: str, *, duplicate: bool) -> None:
    session.add(AuditEvent(
        document_id=document.id,
        event_type="DOCUMENT_DUPLICATE_UPLOAD" if duplicate else "DOCUMENT_RECEIVED",
        actor="local-upload",
        event_metadata={"original_filename": filename},
    ))
