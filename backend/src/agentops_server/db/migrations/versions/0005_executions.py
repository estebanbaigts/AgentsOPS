"""Tenant data keys, executions and spans.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agentops_server.db.rls import tenant_rls_statements

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_EXECUTION_MUTABLE = (
    "status, started_at, ended_at, last_event_at, duration_ms, output_enc, input_tokens, "
    "output_tokens, total_tokens, cost_usd, cost_complete, span_count, error_type, "
    "error_message_enc"
)
_SPAN_MUTABLE = (
    "parent_span_id, kind, name, status, started_at, ended_at, duration_ms, attempt, input_enc, "
    "output_enc, attributes, provider, model, input_tokens, output_tokens, cost_usd, price_id, "
    "cost_source, error_type, error_message_enc, stack_trace_enc"
)


def _tenant_column() -> sa.Column[object]:
    return sa.Column(
        "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )


def _timestamp(name: str, *, nullable: bool = True) -> sa.Column[object]:
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True))
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def _jsonb_object(name: str) -> sa.Column[object]:
    return sa.Column(
        name, postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
    )


def upgrade() -> None:
    op.create_table(
        "tenant_data_keys",
        _tenant_column(),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
        sa.Column("master_key_id", sa.Text(), nullable=False),
        _timestamp("created_at", nullable=False),
        _timestamp("retired_at"),
        sa.PrimaryKeyConstraint("tenant_id", "version", name="tenant_data_keys_pkey"),
        sa.CheckConstraint("version >= 1", name="tenant_data_keys_version_positive"),
    )

    op.create_table(
        "executions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _tenant_column(),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_id", sa.Uuid()),
        sa.Column("trace_id", sa.CHAR(32), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("name", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("input_enc", sa.LargeBinary()),
        sa.Column("output_enc", sa.LargeBinary()),
        _jsonb_object("metadata"),
        _timestamp("started_at"),
        _timestamp("ended_at"),
        _timestamp("last_event_at"),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Numeric(14, 6)),
        sa.Column("cost_complete", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("span_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_type", sa.Text()),
        sa.Column("error_message_enc", sa.LargeBinary()),
        _timestamp("created_at", nullable=False),
        sa.UniqueConstraint("tenant_id", "id", name="executions_tenant_id_id"),
        sa.UniqueConstraint("tenant_id", "trace_id", name="executions_tenant_trace"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="executions_agent_fkey",
        ),
        sa.CheckConstraint("trace_id ~ '^[0-9a-f]{32}$'", name="executions_trace_id_hex"),
        sa.CheckConstraint("origin IN ('sdk', 'runtime', 'demo')", name="executions_origin_valid"),
        sa.CheckConstraint(
            "(origin = 'runtime') = (workflow_id IS NOT NULL)", name="executions_runtime_workflow"
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name="executions_status_valid",
        ),
        sa.CheckConstraint("jsonb_typeof(metadata) = 'object'", name="executions_metadata_object"),
    )
    op.create_index(
        "executions_tenant_created",
        "executions",
        ["tenant_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "executions_tenant_agent_created",
        "executions",
        ["tenant_id", "agent_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "executions_tenant_status_created",
        "executions",
        ["tenant_id", "status", sa.text("created_at DESC")],
    )
    op.create_index(
        "executions_open_last_event",
        "executions",
        ["tenant_id", "status", "last_event_at"],
        postgresql_where=sa.text("status IN ('PENDING', 'RUNNING')"),
    )
    op.create_index(
        "executions_metadata",
        "executions",
        ["metadata"],
        postgresql_using="gin",
        postgresql_ops={"metadata": "jsonb_path_ops"},
    )

    op.create_table(
        "spans",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _tenant_column(),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("span_id", sa.CHAR(16), nullable=False),
        sa.Column("parent_span_id", sa.CHAR(16)),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        _timestamp("ended_at"),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("attempt", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("input_enc", sa.LargeBinary()),
        sa.Column("output_enc", sa.LargeBinary()),
        _jsonb_object("attributes"),
        sa.Column("provider", sa.Text()),
        sa.Column("model", sa.Text()),
        sa.Column("input_tokens", sa.Integer()),
        sa.Column("output_tokens", sa.Integer()),
        sa.Column("cost_usd", sa.Numeric(14, 6)),
        sa.Column("price_id", sa.Uuid()),
        sa.Column("cost_source", sa.Text()),
        sa.Column("error_type", sa.Text()),
        sa.Column("error_message_enc", sa.LargeBinary()),
        sa.Column("stack_trace_enc", sa.LargeBinary()),
        _timestamp("created_at", nullable=False),
        sa.UniqueConstraint("tenant_id", "execution_id", "span_id", name="spans_tenant_span"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "execution_id"],
            ["executions.tenant_id", "executions.id"],
            ondelete="CASCADE",
            name="spans_execution_fkey",
        ),
        sa.CheckConstraint("span_id ~ '^[0-9a-f]{16}$'", name="spans_span_id_hex"),
        sa.CheckConstraint("parent_span_id ~ '^[0-9a-f]{16}$'", name="spans_parent_span_id_hex"),
        sa.CheckConstraint(
            "kind IN ('llm_call', 'tool_call', 'agent_decision', 'retry', 'error', 'custom')",
            name="spans_kind_valid",
        ),
        sa.CheckConstraint("status IN ('ok', 'error', 'unset')", name="spans_status_valid"),
        sa.CheckConstraint(
            "cost_source IN ('computed', 'client_reported', 'unknown_model')",
            name="spans_cost_source_valid",
        ),
        sa.CheckConstraint("jsonb_typeof(attributes) = 'object'", name="spans_attributes_object"),
    )
    op.create_index(
        "spans_tenant_execution_started", "spans", ["tenant_id", "execution_id", "started_at"]
    )
    op.create_index(
        "spans_tenant_kind_started", "spans", ["tenant_id", "kind", sa.text("started_at DESC")]
    )
    op.create_index(
        "spans_tenant_llm_model_started",
        "spans",
        ["tenant_id", "provider", "model", sa.text("started_at DESC")],
        postgresql_where=sa.text("kind = 'llm_call'"),
    )

    for statement in (
        *tenant_rls_statements("tenant_data_keys"),
        *tenant_rls_statements("executions"),
        *tenant_rls_statements("spans"),
        "GRANT SELECT, INSERT ON tenant_data_keys TO agentops_app",
        f"GRANT SELECT, INSERT, UPDATE ({_EXECUTION_MUTABLE}), DELETE ON executions "
        "TO agentops_app",
        f"GRANT SELECT, INSERT, UPDATE ({_SPAN_MUTABLE}), DELETE ON spans TO agentops_app",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("spans")
    op.drop_table("executions")
    op.drop_table("tenant_data_keys")
