"""Persist webhook response snapshots without inventing historical outcomes."""
from alembic import op
import sqlalchemy as sa

revision = "0015_webhook_response"
down_revision = "0014_b07_d1b_quarantine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("github_webhook_deliveries", sa.Column("response_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("github_webhook_deliveries", "response_json")
