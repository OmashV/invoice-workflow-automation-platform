"""Create the eight invoice workflow tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261220_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'documents',
        sa.Column('original_filename', sa.Text(), nullable=False),
        sa.Column('mime_type', sa.String(length=127), nullable=False),
        sa.Column('file_size_bytes', sa.BigInteger(), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('storage_key', sa.Text(), nullable=False),
        sa.Column(
            'status',
            sa.Enum(
                'RECEIVED', 'PROCESSING', 'NEEDS_REVIEW', 'VALIDATED', 'PENDING_APPROVAL', 'APPROVED',
                'REJECTED', 'FAILED', 'DUPLICATE', name='ck_documents_status', native_enum=False,
                create_constraint=True,
            ),
            server_default='RECEIVED',
            nullable=False,
        ),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name='ck_documents_sha256_format'),
        sa.CheckConstraint(
            "storage_key <> '' AND storage_key !~ '(^/|^[A-Za-z]:|(^|/)[.]{1,2}(/|$))' "
            "AND position(chr(92) in storage_key) = 0",
            name='ck_documents_relative_storage_key',
        ),
        sa.CheckConstraint('file_size_bytes >= 0', name='ck_documents_file_size_bytes'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_documents')),
        sa.UniqueConstraint('sha256', name=op.f('uq_documents_sha256')),
    )
    op.create_index(op.f('ix_documents_status'), 'documents', ['status'], unique=False)
    op.create_table(
        'vendors',
        sa.Column('vendor_code', sa.String(length=32), nullable=False),
        sa.Column('canonical_name', sa.Text(), nullable=False),
        sa.Column('normalized_name', sa.Text(), nullable=False),
        sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_vendors')),
        sa.UniqueConstraint('vendor_code', name=op.f('uq_vendors_vendor_code')),
    )
    op.create_index(op.f('ix_vendors_normalized_name'), 'vendors', ['normalized_name'], unique=False)
    op.create_table(
        'approval_decisions',
        sa.Column('document_id', sa.Uuid(), nullable=False),
        sa.Column('decision', sa.String(length=32), nullable=False),
        sa.Column('actor', sa.Text(), nullable=False),
        sa.Column('comments', sa.Text(), nullable=True),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['document_id'], ['documents.id'], name=op.f('fk_approval_decisions_document_id_documents')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_approval_decisions')),
    )
    op.create_index(op.f('ix_approval_decisions_document_id'), 'approval_decisions', ['document_id'], unique=False)
    op.create_table(
        'audit_events',
        sa.Column('document_id', sa.Uuid(), nullable=False),
        sa.Column('event_type', sa.String(length=64), nullable=False),
        sa.Column('actor', sa.Text(), nullable=False),
        sa.Column('metadata', postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['document_id'], ['documents.id'], name=op.f('fk_audit_events_document_id_documents')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_events')),
    )
    op.create_index('ix_audit_events_document_created_at', 'audit_events', ['document_id', 'created_at'], unique=False)
    op.create_table(
        'extraction_attempts',
        sa.Column('document_id', sa.Uuid(), nullable=False),
        sa.Column('method', sa.String(length=64), nullable=False),
        sa.Column('raw_text', sa.Text(), nullable=True),
        sa.Column('structured_output', postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
        sa.Column('confidence', sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('execution_metadata', postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('confidence BETWEEN 0 AND 1', name='ck_extraction_attempts_confidence'),
        sa.ForeignKeyConstraint(['document_id'], ['documents.id'], name=op.f('fk_extraction_attempts_document_id_documents')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_extraction_attempts')),
    )
    op.create_index(op.f('ix_extraction_attempts_document_id'), 'extraction_attempts', ['document_id'], unique=False)
    op.create_table(
        'invoices',
        sa.Column('document_id', sa.Uuid(), nullable=False),
        sa.Column('invoice_number', sa.Text(), nullable=True),
        sa.Column('normalized_invoice_number', sa.Text(), nullable=True),
        sa.Column('extracted_vendor_name', sa.Text(), nullable=True),
        sa.Column('vendor_id', sa.Uuid(), nullable=True),
        sa.Column('invoice_date', sa.Date(), nullable=True),
        sa.Column('due_date', sa.Date(), nullable=True),
        sa.Column('currency', sa.String(length=3), nullable=True),
        sa.Column('subtotal', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('tax_amount', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('total_amount', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['document_id'], ['documents.id'], name=op.f('fk_invoices_document_id_documents')),
        sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_invoices_vendor_id_vendors')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_invoices')),
        sa.UniqueConstraint('document_id', name=op.f('uq_invoices_document_id')),
    )
    op.create_index('ix_invoices_vendor_invoice_number', 'invoices', ['vendor_id', 'normalized_invoice_number'], unique=False)
    op.create_table(
        'validation_issues',
        sa.Column('document_id', sa.Uuid(), nullable=False),
        sa.Column('issue_code', sa.String(length=64), nullable=False),
        sa.Column('affected_field', sa.Text(), nullable=True),
        sa.Column('severity', sa.String(length=32), nullable=False),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['document_id'], ['documents.id'], name=op.f('fk_validation_issues_document_id_documents')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_validation_issues')),
    )
    op.create_index(op.f('ix_validation_issues_document_id'), 'validation_issues', ['document_id'], unique=False)
    op.create_table(
        'invoice_line_items',
        sa.Column('invoice_id', sa.Uuid(), nullable=False),
        sa.Column('line_number', sa.Integer(), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('quantity', sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column('unit_price', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('net_line_amount', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('line_tax_amount', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('line_number > 0', name='ck_invoice_line_items_line_number'),
        sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], name=op.f('fk_invoice_line_items_invoice_id_invoices')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_invoice_line_items')),
        sa.UniqueConstraint('invoice_id', 'line_number', name='uq_invoice_line_items_invoice_line_number'),
    )


def downgrade() -> None:
    op.drop_table('invoice_line_items')
    op.drop_table('validation_issues')
    op.drop_table('invoices')
    op.drop_table('extraction_attempts')
    op.drop_table('audit_events')
    op.drop_table('approval_decisions')
    op.drop_table('vendors')
    op.drop_table('documents')
