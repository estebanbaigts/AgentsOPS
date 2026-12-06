"""Agents.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agentops_server.db.rls import tenant_rls_statements

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text()),
        sa.Column("model", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "id", name="agents_tenant_id_id"),
        sa.UniqueConstraint("tenant_id", "name", name="agents_tenant_name"),
        sa.CheckConstraint("source IN ('ui', 'sdk')", name="agents_source_valid"),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="agents_status_valid"),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name="agents_name_length"),
        sa.CheckConstraint("char_length(description) <= 2000", name="agents_description_length"),
        sa.CheckConstraint("char_length(provider) BETWEEN 1 AND 64", name="agents_provider_length"),
        sa.CheckConstraint("char_length(model) BETWEEN 1 AND 128", name="agents_model_length"),
        sa.CheckConstraint("jsonb_typeof(config) = 'object'", name="agents_config_object"),
    )
    op.create_index(
        "agents_tenant_created",
        "agents",
        ["tenant_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "agents_tenant_name_prefix",
        "agents",
        ["tenant_id", sa.text("name text_pattern_ops")],
    )
    for statement in (
        *tenant_rls_statements("agents"),
        "GRANT SELECT, INSERT, UPDATE (name, description, provider, model, status, config, "
        "updated_at) ON agents TO agentops_app",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("agents")
