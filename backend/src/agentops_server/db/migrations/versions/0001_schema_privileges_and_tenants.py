"""Schema privileges and the tenants table.

Revision ID: 0001
Revises:
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agentops_server.db.rls import tenant_rls_statements

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    op.execute("GRANT USAGE ON SCHEMA public TO agentops_app, agentops_auth")

    op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False, unique=True),
        sa.Column("is_demo", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("retention_days", sa.Integer(), nullable=False, server_default="30"),
        sa.Column(
            "redaction_config",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "allowed_providers",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("ARRAY['mock']::text[]"),
        ),
        sa.Column(
            "quotas", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("retention_days BETWEEN 1 AND 3650", name="tenants_retention_range"),
        sa.CheckConstraint("slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'", name="tenants_slug_format"),
    )
    for statement in tenant_rls_statements("tenants", column="id"):
        op.execute(statement)
    op.execute(
        "GRANT SELECT, UPDATE (name, retention_days, redaction_config, allowed_providers, quotas) "
        "ON tenants TO agentops_app"
    )
    op.execute("GRANT SELECT (id, is_demo, retention_days, deleted_at) ON tenants TO agentops_auth")


def downgrade() -> None:
    op.drop_table("tenants")
    op.execute("REVOKE USAGE ON SCHEMA public FROM agentops_app, agentops_auth")
    op.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
