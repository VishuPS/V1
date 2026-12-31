"""Queue welcome emails and day-three reminders for new verified accounts."""

import sqlalchemy as sa
from alembic import op

revision = "20261231_0032"
down_revision = "20261231_0031"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "onboarding_emails",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("kind", sa.String(24), primary_key=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_onboarding_emails_pending", "onboarding_emails", ["completed_at", "due_at"])


def downgrade():
    op.drop_index("ix_onboarding_emails_pending", table_name="onboarding_emails")
    op.drop_table("onboarding_emails")
