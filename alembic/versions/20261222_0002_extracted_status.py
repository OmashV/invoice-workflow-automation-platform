"""Permit EXTRACTED workflow status on stored documents."""

from alembic import op

revision = "20261222_0002"
down_revision = "20261220_0001"
branch_labels = None
depends_on = None

PREVIOUS = (
    "RECEIVED", "PROCESSING", "NEEDS_REVIEW", "VALIDATED", "PENDING_APPROVAL",
    "APPROVED", "REJECTED", "FAILED", "DUPLICATE",
)


def replace_status_check(statuses: tuple[str, ...]) -> None:
    op.drop_constraint("ck_documents_status", "documents", type_="check")
    values = ", ".join(f"'{status}'" for status in statuses)
    op.create_check_constraint("ck_documents_status", "documents", f"status IN ({values})")


def upgrade() -> None:
    replace_status_check((*PREVIOUS, "EXTRACTED"))


def downgrade() -> None:
    # PostgreSQL rejects this transaction if EXTRACTED rows still exist.
    replace_status_check(PREVIOUS)
