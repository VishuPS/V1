"""Keep the first observed successful lookup after analytics rows expire."""

import sqlalchemy as sa
from alembic import op

revision = "20261231_0031"
down_revision = "20261214_0030"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("first_successful_lookup_at", sa.DateTime(timezone=True)))
    op.execute(sa.text("""
        UPDATE users SET first_successful_lookup_at = first_hits.occurred_at
        FROM (
            SELECT owner_user_id, MIN(occurred_at) AS occurred_at
            FROM lookup_analytics
            WHERE found AND endpoint_type IN ('single', 'batch') AND owner_user_id IS NOT NULL
            GROUP BY owner_user_id
        ) AS first_hits
        WHERE users.id = first_hits.owner_user_id
    """))
    op.create_index("ix_users_first_successful_lookup_at", "users", ["first_successful_lookup_at"])


def downgrade():
    op.drop_index("ix_users_first_successful_lookup_at", table_name="users")
    op.drop_column("users", "first_successful_lookup_at")
