"""SQLAlchemy Core tables for runtime queries.

Core tables, not ORM classes: column grants hide users.password_hash,
api_keys.secret_hash and invitations.token_hash from agentops_app, so every
select must list its columns.
The migrations own the DDL; these definitions only describe it.
"""

from sqlalchemy import (
    CHAR,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    SmallInteger,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, INET, JSONB

metadata = MetaData()

tenants = Table(
    "tenants",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("slug", Text, nullable=False),
    Column("is_demo", Boolean, nullable=False),
    Column("retention_days", Integer, nullable=False),
    Column("redaction_config", JSONB, nullable=False),
    Column("allowed_providers", ARRAY(Text), nullable=False),
    Column("quotas", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("deleted_at", DateTime(timezone=True)),
)

users = Table(
    "users",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("email", CITEXT, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("display_name", Text),
    Column("is_active", Boolean, nullable=False),
    Column("token_version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_login_at", DateTime(timezone=True)),
)

memberships = Table(
    "memberships",
    metadata,
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), primary_key=True),
    Column("user_id", Uuid, ForeignKey("users.id"), primary_key=True),
    Column("role", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

refresh_tokens = Table(
    "refresh_tokens",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("user_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("family_id", Uuid, nullable=False),
    Column("token_hash", LargeBinary, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("rotated_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("replaced_by", Uuid),
    Column("ip", INET),
    Column("user_agent", Text),
)

api_keys = Table(
    "api_keys",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("prefix", CHAR(8), nullable=False),
    Column("secret_hash", LargeBinary, nullable=False),
    Column("pepper_version", SmallInteger, nullable=False),
    Column("scopes", ARRAY(Text), nullable=False),
    Column("created_by", Uuid, ForeignKey("users.id")),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("last_used_at", DateTime(timezone=True)),
    Column("creator_removed_at", DateTime(timezone=True)),
)

invitations = Table(
    "invitations",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("email", CITEXT, nullable=False),
    Column("role", Text, nullable=False),
    Column("token_hash", LargeBinary, nullable=False),
    Column("invited_by", Uuid, ForeignKey("users.id")),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("accepted_at", DateTime(timezone=True)),
    Column("accepted_by", Uuid, ForeignKey("users.id")),
    Column("revoked_at", DateTime(timezone=True)),
)

audit_logs = Table(
    "audit_logs",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id")),
    Column("actor_user_id", Uuid),
    Column("actor_api_key_id", Uuid),
    Column("action", Text, nullable=False),
    Column("target_type", Text),
    Column("target_id", Text),
    Column("ip", INET),
    Column("user_agent", Text),
    Column("details", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

agents = Table(
    "agents",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("source", Text, nullable=False),
    Column("provider", Text),
    Column("model", Text),
    Column("status", Text, nullable=False),
    Column("config", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

workflows = Table(
    "workflows",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("agent_id", Uuid, nullable=False),
    Column("name", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("definition", JSONB, nullable=False),
    Column("created_by", Uuid, ForeignKey("users.id")),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

tenant_data_keys = Table(
    "tenant_data_keys",
    metadata,
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("wrapped_key", LargeBinary, nullable=False),
    Column("master_key_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("retired_at", DateTime(timezone=True)),
)

executions = Table(
    "executions",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("agent_id", Uuid, nullable=False),
    Column("workflow_id", Uuid),
    Column("trace_id", CHAR(32), nullable=False),
    Column("origin", Text, nullable=False),
    Column("name", Text),
    Column("status", Text, nullable=False),
    Column("input_enc", LargeBinary),
    Column("output_enc", LargeBinary),
    Column("metadata", JSONB, nullable=False),
    Column("started_at", DateTime(timezone=True)),
    Column("ended_at", DateTime(timezone=True)),
    Column("last_event_at", DateTime(timezone=True)),
    Column("duration_ms", Integer),
    Column("input_tokens", Integer, nullable=False),
    Column("output_tokens", Integer, nullable=False),
    Column("total_tokens", Integer, nullable=False),
    Column("cost_usd", Numeric(14, 6)),
    Column("cost_complete", Boolean, nullable=False),
    Column("span_count", Integer, nullable=False),
    Column("error_type", Text),
    Column("error_message_enc", LargeBinary),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

model_prices = Table(
    "model_prices",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("input_usd_per_mtok", Numeric(12, 6), nullable=False),
    Column("output_usd_per_mtok", Numeric(12, 6), nullable=False),
    Column("effective_from", Date, nullable=False),
    Column("source_note", Text, nullable=False),
)

spans = Table(
    "spans",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("execution_id", Uuid, nullable=False),
    Column("span_id", CHAR(16), nullable=False),
    Column("parent_span_id", CHAR(16)),
    Column("kind", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("duration_ms", Integer),
    Column("attempt", SmallInteger, nullable=False),
    Column("input_enc", LargeBinary),
    Column("output_enc", LargeBinary),
    Column("attributes", JSONB, nullable=False),
    Column("provider", Text),
    Column("model", Text),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cost_usd", Numeric(14, 6)),
    Column("price_id", Uuid, ForeignKey("model_prices.id")),
    Column("cost_source", Text),
    Column("error_type", Text),
    Column("error_message_enc", LargeBinary),
    Column("stack_trace_enc", LargeBinary),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
