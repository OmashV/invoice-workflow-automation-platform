"""Persist review versions, duplicate links, and approval submissions."""

import sqlalchemy as sa
from alembic import op

revision = "20261228_0004"
down_revision = "20261228_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("review_version", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column("documents", sa.Column("duplicate_of_document_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_documents_duplicate_of_document_id_documents", "documents", "documents",
                          ["duplicate_of_document_id"], ["id"])
    op.create_index("ix_documents_duplicate_of_document_id", "documents", ["duplicate_of_document_id"])
    op.create_check_constraint("ck_documents_review_version", "documents", "review_version >= 0")
    op.create_check_constraint("ck_documents_duplicate_link", "documents",
                               "duplicate_of_document_id IS NULL OR (duplicate_of_document_id <> id AND status = 'DUPLICATE')")
    op.create_unique_constraint("uq_approval_decisions_document_id", "approval_decisions", ["document_id"])
    op.create_table(
        "approval_requests",
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("documents.id"), primary_key=True),
        sa.Column("submitter", sa.Text(), nullable=False),
        sa.Column("vendor_id", sa.Uuid(), sa.ForeignKey("vendors.id"), nullable=False),
        sa.Column("normalized_invoice_number", sa.Text(), nullable=False),
        sa.Column("demo_slot", sa.String(8), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("demo_slot IN ('APPROVED', 'REJECTED')", name="ck_approval_requests_demo_slot"),
    )


def downgrade() -> None:
    op.drop_table("approval_requests")
    op.drop_constraint("uq_approval_decisions_document_id", "approval_decisions", type_="unique")
    op.drop_constraint("ck_documents_duplicate_link", "documents", type_="check")
    op.drop_constraint("ck_documents_review_version", "documents", type_="check")
    op.drop_index("ix_documents_duplicate_of_document_id", table_name="documents")
    op.drop_constraint("fk_documents_duplicate_of_document_id_documents", "documents", type_="foreignkey")
    op.drop_column("documents", "duplicate_of_document_id")
    op.drop_column("documents", "review_version")
