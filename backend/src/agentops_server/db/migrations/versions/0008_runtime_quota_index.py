"""Partial index for the runtime quota query, so it never scans the tenant's sdk executions.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "executions_runtime_ended",
        "executions",
        ["tenant_id", "ended_at"],
        postgresql_where=sa.text("origin = 'runtime'"),
    )


def downgrade() -> None:
    op.drop_index("executions_runtime_ended", table_name="executions")
