"""Identity tables (users, memberships, refresh tokens, API keys) and the audit log.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agentops_server.db.rls import TENANT_EXPR, tenant_rls_statements

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _created_at() -> sa.Column[datetime]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def _tenant_fk() -> sa.Column[UUID]:
    return sa.Column(
        "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS citext")

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("email", postgresql.CITEXT(), nullable=False, unique=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"),
        _created_at(),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
    )

    op.create_table(
        "memberships",
        _tenant_fk(),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("role", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("tenant_id", "user_id"),
        sa.CheckConstraint(
            "role IN ('owner', 'admin', 'member', 'viewer')", name="memberships_role_valid"
        ),
    )
    op.create_index("memberships_user_id", "memberships", ["user_id"])

    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        _tenant_fk(),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False, unique=True),
        _created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("replaced_by", sa.Uuid()),
        sa.Column("ip", postgresql.INET()),
        sa.Column("user_agent", sa.Text()),
    )
    op.create_index(
        "refresh_tokens_live_user_tenant",
        "refresh_tokens",
        ["user_id", "tenant_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index("refresh_tokens_family_id", "refresh_tokens", ["family_id"])

    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _tenant_fk(),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("prefix", sa.CHAR(8), nullable=False, unique=True),
        sa.Column("secret_hash", sa.LargeBinary(), nullable=False),
        sa.Column("pepper_version", sa.SmallInteger(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        _created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "id", name="api_keys_tenant_id_id"),
        sa.CheckConstraint("prefix ~ '^[a-z0-9]{8}$'", name="api_keys_prefix_format"),
        sa.CheckConstraint(
            "scopes <@ ARRAY['ingest', 'read']::text[] AND cardinality(scopes) > 0",
            name="api_keys_scopes_valid",
        ),
    )
    op.create_index(
        "api_keys_tenant_created",
        "api_keys",
        ["tenant_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE")),
        sa.Column("actor_user_id", sa.Uuid()),
        sa.Column("actor_api_key_id", sa.Uuid()),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text()),
        sa.Column("target_id", sa.Text()),
        sa.Column("ip", postgresql.INET()),
        sa.Column("user_agent", sa.Text()),
        sa.Column(
            "details", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "audit_logs_tenant_created", "audit_logs", ["tenant_id", sa.text("created_at DESC")]
    )

    for statement in (
        "ALTER TABLE users ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE users FORCE ROW LEVEL SECURITY",
        "CREATE POLICY users_visible ON users FOR SELECT TO agentops_app USING ("  # noqa: S608
        "id = NULLIF(current_setting('app.user_id', true), '')::uuid OR EXISTS ("
        "SELECT 1 FROM memberships m "
        f"WHERE m.user_id = users.id AND m.tenant_id = {TENANT_EXPR}))",
        "GRANT SELECT (id, email, display_name, is_active, created_at) ON users TO agentops_app",
        "GRANT SELECT, INSERT, UPDATE (password_hash, token_version, last_login_at, is_active) "
        "ON users TO agentops_auth",
        *tenant_rls_statements("memberships"),
        "GRANT SELECT ON memberships TO agentops_app",
        "GRANT SELECT, INSERT ON memberships TO agentops_auth",
        # No policy: only the BYPASSRLS auth role may ever read refresh tokens.
        "ALTER TABLE refresh_tokens ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE refresh_tokens FORCE ROW LEVEL SECURITY",
        "GRANT SELECT, INSERT, UPDATE (rotated_at, revoked_at, replaced_by) "
        "ON refresh_tokens TO agentops_auth",
        *tenant_rls_statements("api_keys"),
        "GRANT SELECT (id, tenant_id, name, prefix, scopes, created_by, created_at, expires_at, "
        "revoked_at, last_used_at), INSERT, UPDATE (revoked_at) ON api_keys TO agentops_app",
        "GRANT SELECT, UPDATE (last_used_at, secret_hash, pepper_version) "
        "ON api_keys TO agentops_auth",
        "ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE audit_logs FORCE ROW LEVEL SECURITY",
        "CREATE POLICY audit_logs_select ON audit_logs FOR SELECT TO agentops_app "
        f"USING (tenant_id = {TENANT_EXPR})",
        "CREATE POLICY audit_logs_insert ON audit_logs FOR INSERT TO agentops_app "
        f"WITH CHECK (tenant_id = {TENANT_EXPR})",
        "GRANT SELECT, INSERT ON audit_logs TO agentops_app",
        "GRANT INSERT ON audit_logs TO agentops_auth",
        # Register creates the tenant before any tenant scope exists; /auth/me lists names.
        "GRANT INSERT (id, name, slug), SELECT (name, slug) ON tenants TO agentops_auth",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.execute("REVOKE INSERT (id, name, slug), SELECT (name, slug) ON tenants FROM agentops_auth")
    # The users policy reads memberships and would block dropping it.
    op.execute("DROP POLICY users_visible ON users")
    for table in ("audit_logs", "api_keys", "refresh_tokens", "memberships", "users"):
        op.drop_table(table)
    op.execute("DROP EXTENSION IF EXISTS citext")
