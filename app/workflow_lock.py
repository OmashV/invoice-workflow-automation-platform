from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session


def lock_workflow(session: Session) -> None:
    # Take this transaction lock before any document row lock on paths that can change an invoice group.
    session.execute(select(func.pg_advisory_xact_lock(0x494E564F, 5)))


def try_extraction_lease(connection: Connection | Session, document_id: UUID) -> bool:
    # The single-bigint advisory lock namespace is separate from the two-key workflow lock.
    key = int.from_bytes(document_id.bytes[:8], byteorder="big", signed=True)
    return bool(connection.scalar(select(func.pg_try_advisory_xact_lock(key))))
