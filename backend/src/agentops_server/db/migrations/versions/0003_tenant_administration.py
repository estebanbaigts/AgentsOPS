"""Invitations, member management and tenant settings grants.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agentops_server.db.rls import tenant_rls_statements

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_INVITATION_PUBLIC_COLUMNS = (
    "id, tenant_id, email, role, invited_by, created_at, expires_at, accepted_at, accepted_by, "
    "revoked_at"
)


def upgrade() -> None:
    op.create_table(
        "invitations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("invited_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.Column("accepted_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "id", name="invitations_tenant_id_id"),
        sa.CheckConstraint("role IN ('admin', 'member', 'viewer')", name="invitations_role_valid"),
    )
    op.create_index(
        "invitations_pending_email",
        "invitations",
        ["tenant_id", "email"],
        unique=True,
        postgresql_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
    )
    op.create_index(
        "invitations_tenant_created",
        "invitations",
        ["tenant_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.add_column(
        "api_keys", sa.Column("creator_removed_at", sa.DateTime(timezone=True), nullable=True)
    )

    for statement in (
        *tenant_rls_statements("invitations"),
        f"GRANT SELECT ({_INVITATION_PUBLIC_COLUMNS}), INSERT, UPDATE (revoked_at) "
        "ON invitations TO agentops_app",
        "GRANT SELECT, UPDATE (accepted_at, accepted_by) ON invitations TO agentops_auth",
        "GRANT SELECT (creator_removed_at), UPDATE (creator_removed_at) "
        "ON api_keys TO agentops_app",
        # Memberships are still created only through invitations, by the auth role.
        "GRANT UPDATE (role), DELETE ON memberships TO agentops_app",
        "GRANT UPDATE (deleted_at) ON tenants TO agentops_app",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.execute("REVOKE UPDATE (deleted_at) ON tenants FROM agentops_app")
    op.execute("REVOKE UPDATE (role), DELETE ON memberships FROM agentops_app")
    op.execute(
        "REVOKE SELECT (creator_removed_at), UPDATE (creator_removed_at) "
        "ON api_keys FROM agentops_app"
    )
    op.drop_column("api_keys", "creator_removed_at")
    op.drop_table("invitations")
