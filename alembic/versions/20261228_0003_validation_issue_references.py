"""Store the related document IDs for validation findings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "20261228_0003"
down_revision = "20261222_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("validation_issues", sa.Column(
        "related_document_ids", ARRAY(sa.Uuid()), server_default=sa.text("'{}'::uuid[]"), nullable=False,
    ))


def downgrade() -> None:
    op.drop_column("validation_issues", "related_document_ids")
