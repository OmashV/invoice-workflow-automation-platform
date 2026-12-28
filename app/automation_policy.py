from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import ExtractionAttempt

RETRYABLE_EXTRACTION_ERRORS = frozenset({
    "OCR_ERROR", "OCR_TIMEOUT", "EXTRACTION_PERSISTENCE_ERROR", "EXTRACTION_STALE_RECOVERED",
})
RETRYABLE_HTTP_STATUSES = frozenset({0, 408, 429, 500, 502, 503, 504})


def can_retry_extraction(session: Session, document_id: UUID, attempt: ExtractionAttempt | None, settings: Settings) -> bool:
    if attempt is None or attempt.completed_at is None or attempt.execution_metadata.get("error_code") not in RETRYABLE_EXTRACTION_ERRORS:
        return False
    attempts = session.scalar(select(func.count()).select_from(ExtractionAttempt).where(ExtractionAttempt.document_id == document_id))
    now = session.scalar(select(func.clock_timestamp()))
    return attempts <= settings.automation_retry_limit and now >= attempt.completed_at + timedelta(
        seconds=settings.automation_retry_delay_seconds,
    )
