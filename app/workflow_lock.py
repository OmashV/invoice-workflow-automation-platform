from sqlalchemy import func, select
from sqlalchemy.orm import Session


def lock_workflow(session: Session) -> None:
    # Take this transaction lock before any document row lock on paths that can change an invoice group.
    session.execute(select(func.pg_advisory_xact_lock(0x494E564F, 5)))
