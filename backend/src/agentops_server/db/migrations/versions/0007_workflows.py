"""Workflows, immutable versioned definitions, and the executions.workflow_id foreign key.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agentops_server.db.rls import tenant_rls_statements

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflows",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("definition", postgresql.JSONB(), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "id", name="workflows_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id", "agent_id", "name", "version", name="workflows_tenant_agent_name_version"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="workflows_agent_fkey",
        ),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name="workflows_name_length"),
        sa.CheckConstraint(
            r"name ~ '^[^\x01-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]+$'",
            name="workflows_name_printable",
        ),
        sa.CheckConstraint("version >= 1", name="workflows_version_positive"),
        sa.CheckConstraint(
            "jsonb_typeof(definition) = 'object'", name="workflows_definition_object"
        ),
        sa.CheckConstraint(
            "octet_length(definition::text) <= 65536", name="workflows_definition_size"
        ),
    )
    op.create_index(
        "workflows_tenant_agent_created",
        "workflows",
        ["tenant_id", "agent_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    for statement in (
        *tenant_rls_statements("workflows"),
        # Definitions are immutable: a change is a new version.
        "GRANT SELECT, INSERT ON workflows TO agentops_app",
    ):
        op.execute(statement)
    op.create_foreign_key(
        "executions_workflow_fkey",
        "executions",
        "workflows",
        ["tenant_id", "workflow_id"],
        ["tenant_id", "id"],
    )


def downgrade() -> None:
    # Runtime executions cannot outlive their workflow (CHECK), and orphans would block re-upgrade.
    op.execute("DELETE FROM executions WHERE workflow_id IS NOT NULL")
    op.drop_constraint("executions_workflow_fkey", "executions", type_="foreignkey")
    op.drop_table("workflows")
