"""Persist the local invoice notification outbox."""

import sqlalchemy as sa
from alembic import op

revision = "20261228_0005"
down_revision = "20261228_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source_event_id", sa.Uuid(), sa.ForeignKey("audit_events.id"), nullable=False, unique=True),
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("notification_type", sa.Enum("REVIEW_REQUIRED", "APPROVAL_REQUESTED", "INVOICE_APPROVED",
                                               "INVOICE_REJECTED", "PROCESSING_FAILED", native_enum=False,
                                               create_constraint=True, name="ck_notifications_type"), nullable=False),
        sa.Column("recipient", sa.String(254), nullable=False),
        sa.Column("state", sa.Enum("PENDING", "SENDING", "RETRY", "SENT", "FAILED", native_enum=False,
                                   create_constraint=True, name="ck_notifications_state"), nullable=False, server_default="PENDING"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_code", sa.String(64)),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("attempt_count >= 0", name="ck_notifications_attempt_count"),
        sa.CheckConstraint("(state = 'SENT') = (sent_at IS NOT NULL)", name="ck_notifications_sent_at"),
        sa.CheckConstraint("(state = 'SENDING' AND claim_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
                           "(state <> 'SENDING' AND claim_token IS NULL AND lease_expires_at IS NULL)",
                           name="ck_notifications_claim"),
        sa.CheckConstraint("recipient IN ('review@example.invalid', 'approvals@example.invalid', "
                           "'finance@example.invalid', 'operations@example.invalid')", name="ck_notifications_recipient"),
    )
    op.create_index("ix_notifications_document_id", "notifications", ["document_id"])
    op.create_index("ix_notifications_due", "notifications", ["state", "next_attempt_at"])
    op.create_index("ix_notifications_lease", "notifications", ["state", "lease_expires_at"])


def downgrade() -> None:
    op.drop_table("notifications")
