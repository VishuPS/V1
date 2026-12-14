"""Track the two Free upgrade emails independently of monthly emails."""

import sqlalchemy as sa
from alembic import op

revision = "20261214_0030"
down_revision = "20261125_0029"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("subscriptions", sa.Column("free_warning_notice_at", sa.DateTime(timezone=True)))
    op.add_column("subscriptions", sa.Column("free_limit_notice_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("subscriptions", "free_limit_notice_at")
    op.drop_column("subscriptions", "free_warning_notice_at")
