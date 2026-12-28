from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger, CheckConstraint, Date, DateTime, Enum, ForeignKey, Index, MetaData,
    Numeric, String, Text, UniqueConstraint, Uuid, func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention={
        "pk": "pk_%(table_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
    })


class DocumentStatus(StrEnum):
    RECEIVED = "RECEIVED"
    PROCESSING = "PROCESSING"
    EXTRACTED = "EXTRACTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    VALIDATED = "VALIDATED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    DUPLICATE = "DUPLICATE"


class UUIDPrimaryKey:
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)


class CreatedAt:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UpdatedAt(CreatedAt):
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


class Vendor(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "vendors"

    vendor_code: Mapped[str] = mapped_column(String(32), unique=True)
    canonical_name: Mapped[str] = mapped_column(Text)
    normalized_name: Mapped[str] = mapped_column(Text, index=True)
    active: Mapped[bool] = mapped_column(server_default=text("true"))


class Document(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("file_size_bytes >= 0", name="ck_documents_file_size_bytes"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_documents_sha256_format"),
        CheckConstraint(
            "storage_key <> '' AND storage_key !~ '(^/|^[A-Za-z]:|(^|/)[.]{1,2}(/|$))' "
            "AND position(chr(92) in storage_key) = 0",
            name="ck_documents_relative_storage_key",
        ),
        CheckConstraint("review_version >= 0", name="ck_documents_review_version"),
        CheckConstraint("duplicate_of_document_id IS NULL OR (duplicate_of_document_id <> id AND status = 'DUPLICATE')",
                        name="ck_documents_duplicate_link"),
    )

    original_filename: Mapped[str] = mapped_column(Text)
    mime_type: Mapped[str] = mapped_column(String(127))
    file_size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    storage_key: Mapped[str] = mapped_column(Text)
    review_version: Mapped[int] = mapped_column(server_default=text("0"))
    duplicate_of_document_id: Mapped[UUID | None] = mapped_column(ForeignKey("documents.id"), index=True)
    status: Mapped[DocumentStatus] = mapped_column(
        Enum(DocumentStatus, native_enum=False, create_constraint=True, name="ck_documents_status"),
        server_default=DocumentStatus.RECEIVED.value,
        index=True,
    )


class ExtractionAttempt(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "extraction_attempts"
    __table_args__ = (
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_extraction_attempts_confidence"),
    )

    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    method: Mapped[str] = mapped_column(String(64))
    raw_text: Mapped[str | None] = mapped_column(Text)
    structured_output: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_metadata: Mapped[dict] = mapped_column(JSONB(none_as_null=True), server_default=text("'{}'::jsonb"))


class Invoice(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        Index("ix_invoices_vendor_invoice_number", "vendor_id", "normalized_invoice_number"),
    )

    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), unique=True)
    invoice_number: Mapped[str | None] = mapped_column(Text)
    normalized_invoice_number: Mapped[str | None] = mapped_column(Text)
    extracted_vendor_name: Mapped[str | None] = mapped_column(Text)
    vendor_id: Mapped[UUID | None] = mapped_column(ForeignKey("vendors.id"))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str | None] = mapped_column(String(3))
    subtotal: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    tax_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))


class InvoiceLineItem(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "invoice_line_items"
    __table_args__ = (
        UniqueConstraint("invoice_id", "line_number", name="uq_invoice_line_items_invoice_line_number"),
        CheckConstraint("line_number > 0", name="ck_invoice_line_items_line_number"),
    )

    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("invoices.id"))
    line_number: Mapped[int]
    description: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    net_line_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    line_tax_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))


class ValidationIssue(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "validation_issues"

    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    issue_code: Mapped[str] = mapped_column(String(64))
    affected_field: Mapped[str | None] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    related_document_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid), server_default=text("'{}'::uuid[]"))


class ApprovalDecision(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "approval_decisions"
    __table_args__ = (UniqueConstraint("document_id"),)

    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    decision: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(Text)
    comments: Mapped[str | None] = mapped_column(Text)


class ApprovalRequest(CreatedAt, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (CheckConstraint("demo_slot IN ('APPROVED', 'REJECTED')", name="ck_approval_requests_demo_slot"),)

    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), primary_key=True)
    submitter: Mapped[str] = mapped_column(Text)
    vendor_id: Mapped[UUID] = mapped_column(ForeignKey("vendors.id"))
    normalized_invoice_number: Mapped[str] = mapped_column(Text)
    demo_slot: Mapped[str | None] = mapped_column(String(8), unique=True)


class AuditEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_document_created_at", "document_id", "created_at"),)

    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"))
    event_type: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(Text)
    event_metadata: Mapped[dict] = mapped_column(
        "metadata", JSONB(none_as_null=True), server_default=text("'{}'::jsonb"),
    )


class NotificationType(StrEnum):
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
    INVOICE_APPROVED = "INVOICE_APPROVED"
    INVOICE_REJECTED = "INVOICE_REJECTED"
    PROCESSING_FAILED = "PROCESSING_FAILED"


class NotificationState(StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    RETRY = "RETRY"
    SENT = "SENT"
    FAILED = "FAILED"


class Notification(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_due", "state", "next_attempt_at"),
        Index("ix_notifications_lease", "state", "lease_expires_at"),
        CheckConstraint("attempt_count >= 0", name="ck_notifications_attempt_count"),
        CheckConstraint("(state = 'SENT') = (sent_at IS NOT NULL)", name="ck_notifications_sent_at"),
        CheckConstraint("(state = 'SENDING' AND claim_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
                        "(state <> 'SENDING' AND claim_token IS NULL AND lease_expires_at IS NULL)",
                        name="ck_notifications_claim"),
        CheckConstraint("recipient IN ('review@example.invalid', 'approvals@example.invalid', "
                        "'finance@example.invalid', 'operations@example.invalid')", name="ck_notifications_recipient"),
    )

    source_event_id: Mapped[UUID] = mapped_column(ForeignKey("audit_events.id"), unique=True)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    notification_type: Mapped[NotificationType] = mapped_column(
        Enum(NotificationType, native_enum=False, create_constraint=True, name="ck_notifications_type"),
    )
    recipient: Mapped[str] = mapped_column(String(254))
    state: Mapped[NotificationState] = mapped_column(
        Enum(NotificationState, native_enum=False, create_constraint=True, name="ck_notifications_state"),
        server_default=NotificationState.PENDING.value,
    )
    attempt_count: Mapped[int] = mapped_column(server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    claim_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
