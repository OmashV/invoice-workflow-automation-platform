from uuid import UUID

from sqlalchemy import String, cast, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Document, DocumentStatus, Invoice


def insert_document(
    session: Session, *, filename: str, mime_type: str, size: int, digest: str, storage_key: str,
) -> Document | None:
    statement = insert(Document).values(
        original_filename=filename,
        mime_type=mime_type,
        file_size_bytes=size,
        sha256=digest,
        storage_key=storage_key,
        status=DocumentStatus.RECEIVED,
    ).on_conflict_do_nothing(constraint="uq_documents_sha256").returning(Document)
    return session.scalar(statement)


def find_by_digest(session: Session, digest: str) -> Document | None:
    return session.scalar(select(Document).where(Document.sha256 == digest))


def get_document(session: Session, document_id: UUID) -> Document | None:
    return session.get(Document, document_id)


def list_documents(
    session: Session, *, limit: int, offset: int, status: DocumentStatus | None, search: str | None = None,
) -> list[Document]:
    statement = select(Document).order_by(Document.created_at.desc(), Document.id.desc())
    if status is not None:
        statement = statement.where(Document.status == status)
    if search and (term := search.strip()):
        invoice = select(Invoice.id).where(Invoice.document_id == Document.id, or_(
            Invoice.invoice_number.icontains(term, autoescape=True),
            Invoice.extracted_vendor_name.icontains(term, autoescape=True),
        )).exists()
        statement = statement.where(or_(Document.original_filename.icontains(term, autoescape=True),
                                        Document.sha256.icontains(term, autoescape=True),
                                        cast(Document.id, String).icontains(term, autoescape=True), invoice))
    return list(session.scalars(statement.limit(limit).offset(offset)))
