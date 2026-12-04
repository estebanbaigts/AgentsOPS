"""Grants and RLS of the identity and audit tables, run as the real runtime roles."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database

type SessionFactory = Callable[[], AsyncSession]


@dataclass(frozen=True)
class Identity:
    acme: UUID
    globex: UUID
    alice: UUID
    bob: UUID
    carol: UUID
    acme_key: UUID
    globex_key: UUID


async def _insert(admin: AsyncConnection, sql: str, **params: Any) -> None:
    await admin.execute(text(sql), params)


@pytest.fixture
async def identity(admin: AsyncConnection) -> Identity:
    """acme has alice, globex has bob, carol has no membership; one API key per tenant."""
    ids = Identity(*(uuid7() for _ in range(7)))
    for tenant, slug in ((ids.acme, "acme"), (ids.globex, "globex")):
        await _insert(
            admin, "INSERT INTO tenants (id, name, slug) VALUES (:id, :s, :s)", id=tenant, s=slug
        )
    for user, email in ((ids.alice, "alice"), (ids.bob, "bob"), (ids.carol, "carol")):
        await _insert(
            admin,
            "INSERT INTO users (id, email, password_hash) VALUES (:id, :email, 'hash')",
            id=user,
            email=f"{email}@example.com",
        )
    for tenant, user in ((ids.acme, ids.alice), (ids.globex, ids.bob)):
        await _insert(
            admin,
            "INSERT INTO memberships (tenant_id, user_id, role) VALUES (:t, :u, 'owner')",
            t=tenant,
            u=user,
        )
    for key, tenant, user, prefix in (
        (ids.acme_key, ids.acme, ids.alice, "acmekey1"),
        (ids.globex_key, ids.globex, ids.bob, "globkey1"),
    ):
        await _insert(
            admin,
            "INSERT INTO api_keys (id, tenant_id, name, prefix, secret_hash, pepper_version, "
            "scopes, created_by) VALUES (:id, :t, 'k', :p, 'h'::bytea, 1, ARRAY['read'], :u)",
            id=key,
            t=tenant,
            p=prefix,
            u=user,
        )
    await _insert(
        admin,
        "INSERT INTO refresh_tokens (id, user_id, tenant_id, family_id, token_hash, expires_at) "
        "VALUES (:id, :u, :t, :id, 'tok'::bytea, now() + interval '1 day')",
        id=uuid7(),
        u=ids.alice,
        t=ids.acme,
    )
    for audit_tenant in (ids.acme, ids.globex, None):
        await _insert(
            admin,
            "INSERT INTO audit_logs (id, tenant_id, action, created_at) "
            "VALUES (:id, :t, 'x', now())",
            id=uuid7(),
            t=audit_tenant,
        )
    await admin.commit()
    return ids


def _app(database: Database, identity: Identity) -> SessionFactory:
    return lambda: database.tenant_session(identity.acme)


async def _rows(factory: SessionFactory, sql: str, **params: Any) -> list[Any]:
    async with factory() as session:
        rows = list((await session.execute(text(sql), params)).all())
        await session.commit()
    return rows


async def _rowcount(factory: SessionFactory, sql: str, **params: Any) -> int:
    async with factory() as session:
        result = await session.execute(text(sql), params)
        await session.commit()
    return int(result.rowcount)  # type: ignore[attr-defined]


async def _rejected(factory: SessionFactory, sql: str, match: str, **params: Any) -> None:
    async with factory() as session:
        with pytest.raises(DBAPIError, match=match):
            await session.execute(text(sql), params)


APP_FORBIDDEN = [
    "SELECT password_hash FROM users",
    "SELECT * FROM users",
    "INSERT INTO users (id, email, password_hash) VALUES (gen_random_uuid(), 'x@y.z', 'h')",
    "UPDATE users SET display_name = 'x'",
    "UPDATE users SET token_version = 9",
    "DELETE FROM users",
    "INSERT INTO memberships (tenant_id, user_id, role) "
    "VALUES (gen_random_uuid(), gen_random_uuid(), 'owner')",
    "UPDATE memberships SET role = 'owner'",
    "DELETE FROM memberships",
    "SELECT id FROM refresh_tokens",
    "INSERT INTO refresh_tokens (id) VALUES (gen_random_uuid())",
    "UPDATE refresh_tokens SET revoked_at = now()",
    "DELETE FROM refresh_tokens",
    "SELECT secret_hash FROM api_keys",
    "SELECT pepper_version FROM api_keys",
    "SELECT * FROM api_keys",
    "UPDATE api_keys SET name = 'x'",
    "UPDATE api_keys SET secret_hash = 'x'::bytea",
    "UPDATE api_keys SET last_used_at = now()",
    "DELETE FROM api_keys",
    "UPDATE audit_logs SET action = 'x'",
    "DELETE FROM audit_logs",
]

AUTH_FORBIDDEN = [
    "SELECT id FROM audit_logs",
    "UPDATE audit_logs SET action = 'x'",
    "DELETE FROM audit_logs",
    "UPDATE users SET email = 'x@y.z'",
    "UPDATE users SET display_name = 'x'",
    "DELETE FROM users",
    "UPDATE memberships SET role = 'owner'",
    "DELETE FROM memberships",
    "UPDATE refresh_tokens SET token_hash = 'x'::bytea",
    "UPDATE refresh_tokens SET expires_at = now()",
    "DELETE FROM refresh_tokens",
    "INSERT INTO api_keys (id) VALUES (gen_random_uuid())",
    "UPDATE api_keys SET revoked_at = now()",
    "UPDATE api_keys SET scopes = ARRAY['ingest']",
    "DELETE FROM api_keys",
    "SELECT redaction_config FROM tenants",
    "INSERT INTO tenants (id, name, slug, is_demo) VALUES (gen_random_uuid(), 'x', 'xyz', true)",
    "UPDATE tenants SET name = 'x'",
    "DELETE FROM tenants",
]


@pytest.mark.parametrize("sql", APP_FORBIDDEN)
async def test_app_role_forbidden(database: Database, identity: Identity, sql: str) -> None:
    await _rejected(_app(database, identity), sql, "permission denied")


@pytest.mark.parametrize("sql", AUTH_FORBIDDEN)
async def test_auth_role_forbidden(database: Database, identity: Identity, sql: str) -> None:
    await _rejected(database.auth_session, sql, "permission denied")


async def test_app_sees_users_of_its_tenant_only(database: Database, identity: Identity) -> None:
    rows = await _rows(
        _app(database, identity),
        "SELECT id, email, display_name, is_active, created_at FROM users",
    )
    assert [row.id for row in rows] == [identity.alice]
    async with database.app_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM users")) == 0


async def test_app_sees_its_own_user_through_app_user_id(
    database: Database, identity: Identity
) -> None:
    async with database.tenant_session(identity.acme) as session:
        await session.execute(
            text("SELECT set_config('app.user_id', :u, true)"), {"u": str(identity.carol)}
        )
        ids = set((await session.execute(text("SELECT id FROM users"))).scalars())
    assert ids == {identity.alice, identity.carol}


async def test_app_sees_memberships_of_its_tenant_only(
    database: Database, identity: Identity
) -> None:
    rows = await _rows(_app(database, identity), "SELECT tenant_id, user_id, role FROM memberships")
    assert [(row.tenant_id, row.user_id) for row in rows] == [(identity.acme, identity.alice)]


async def test_app_api_keys_are_tenant_scoped(database: Database, identity: Identity) -> None:
    app = _app(database, identity)
    rows = await _rows(
        app,
        "SELECT id, tenant_id, name, prefix, scopes, created_by, created_at, expires_at, "
        "revoked_at, last_used_at FROM api_keys",
    )
    assert [row.id for row in rows] == [identity.acme_key]

    revoke = "UPDATE api_keys SET revoked_at = now() WHERE id = :id"
    assert await _rowcount(app, revoke, id=identity.globex_key) == 0
    assert await _rowcount(app, revoke, id=identity.acme_key) == 1

    insert = (
        "INSERT INTO api_keys (id, tenant_id, name, prefix, secret_hash, pepper_version, scopes) "
        "VALUES (gen_random_uuid(), :t, 'new', :p, 'h'::bytea, 1, ARRAY['ingest', 'read'])"
    )
    assert await _rowcount(app, insert, t=identity.acme, p="newkey01") == 1
    await _rejected(app, insert, "row-level security", t=identity.globex, p="newkey02")


async def test_api_key_constraints(database: Database, identity: Identity) -> None:
    app = _app(database, identity)
    insert = (
        "INSERT INTO api_keys (id, tenant_id, name, prefix, secret_hash, pepper_version, scopes) "
        "VALUES (gen_random_uuid(), :t, 'k', :p, 'h'::bytea, 1, CAST(:s AS text[]))"
    )
    await _rejected(
        app, insert, "api_keys_scopes_valid", t=identity.acme, p="abcdefgh", s=["admin"]
    )
    await _rejected(app, insert, "api_keys_scopes_valid", t=identity.acme, p="abcdefgh", s=[])
    await _rejected(
        app, insert, "api_keys_prefix_format", t=identity.acme, p="ABCDEFGH", s=["read"]
    )
    await _rejected(app, insert, "api_keys_prefix_key", t=identity.acme, p="globkey1", s=["read"])


async def test_audit_rows_are_tenant_scoped_for_app(database: Database, identity: Identity) -> None:
    app = _app(database, identity)
    insert = (
        "INSERT INTO audit_logs (id, tenant_id, action, created_at) VALUES (:id, :t, 'a', now())"
    )
    assert await _rowcount(app, insert, id=uuid7(), t=identity.acme) == 1
    await _rejected(app, insert, "row-level security", id=uuid7(), t=identity.globex)
    await _rejected(app, insert, "row-level security", id=uuid7(), t=None)
    tenants = {row.tenant_id for row in await _rows(app, "SELECT tenant_id FROM audit_logs")}
    assert tenants == {identity.acme}


async def test_auth_role_allowed_statements(database: Database, identity: Identity) -> None:
    auth = database.auth_session
    assert len(await _rows(auth, "SELECT id, password_hash, token_version FROM users")) == 3
    assert len(await _rows(auth, "SELECT tenant_id, user_id, role FROM memberships")) == 2
    assert len(await _rows(auth, "SELECT id, secret_hash, pepper_version FROM api_keys")) == 2
    assert len(await _rows(auth, "SELECT id, token_hash FROM refresh_tokens")) == 1
    assert len(await _rows(auth, "SELECT id, name, slug, deleted_at FROM tenants")) == 2

    new_user, new_tenant = uuid7(), uuid7()
    statements: list[tuple[str, dict[str, Any]]] = [
        (
            "INSERT INTO tenants (id, name, slug) VALUES (:id, 'New', 'new-abc123')",
            {"id": new_tenant},
        ),
        (
            "INSERT INTO users (id, email, password_hash) VALUES (:id, 'dan@example.com', 'h')",
            {"id": new_user},
        ),
        (
            "INSERT INTO memberships (tenant_id, user_id, role) VALUES (:t, :u, 'owner')",
            {"t": new_tenant, "u": new_user},
        ),
        (
            "UPDATE users SET password_hash = 'h2', token_version = token_version + 1, "
            "last_login_at = now(), is_active = false WHERE id = :id",
            {"id": new_user},
        ),
        (
            "INSERT INTO refresh_tokens (id, user_id, tenant_id, family_id, token_hash, expires_at)"
            " VALUES (:id, :u, :t, :id, 'new'::bytea, now())",
            {"id": uuid7(), "u": new_user, "t": new_tenant},
        ),
        (
            "UPDATE refresh_tokens SET rotated_at = now(), revoked_at = now(), "
            "replaced_by = gen_random_uuid() WHERE user_id = :u",
            {"u": new_user},
        ),
        (
            "UPDATE api_keys SET last_used_at = now(), secret_hash = 'h2'::bytea, "
            "pepper_version = 2 WHERE id = :id",
            {"id": identity.globex_key},
        ),
        (
            "INSERT INTO audit_logs (id, tenant_id, action, created_at) "
            "VALUES (:id, NULL, 'auth.login.failed', now())",
            {"id": uuid7()},
        ),
    ]
    for sql, params in statements:
        assert await _rowcount(auth, sql, **params) == 1


async def test_constraints_and_cascades(
    database: Database, admin: AsyncConnection, identity: Identity
) -> None:
    async with database.auth_session() as session:
        with pytest.raises(IntegrityError, match="memberships_role_valid"):
            await session.execute(
                text("INSERT INTO memberships (tenant_id, user_id, role) VALUES (:t, :u, 'god')"),
                {"t": identity.globex, "u": identity.carol},
            )
    async with database.auth_session() as session:
        with pytest.raises(IntegrityError, match="users_email_key"):
            await session.execute(
                text("INSERT INTO users (id, email, password_hash) VALUES (:id, :e, 'h')"),
                {"id": uuid7(), "e": "ALICE@example.com"},
            )

    await admin.execute(text("DELETE FROM users WHERE id = :id"), {"id": identity.bob})
    await admin.commit()
    assert (
        await admin.scalar(
            text("SELECT count(*) FROM memberships WHERE user_id = :id"), {"id": identity.bob}
        )
        == 0
    )
    created_by = await admin.scalar(
        text("SELECT created_by FROM api_keys WHERE id = :id"), {"id": identity.globex_key}
    )
    assert created_by is None

    await admin.execute(text("DELETE FROM tenants WHERE id = :id"), {"id": identity.acme})
    await admin.commit()
    for table in ("memberships", "api_keys", "refresh_tokens", "audit_logs"):
        count = await admin.scalar(
            text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),  # noqa: S608
            {"t": identity.acme},
        )
        assert count == 0, table


async def test_rls_is_forced_and_refresh_tokens_have_no_policy(admin: AsyncConnection) -> None:
    rows = await admin.execute(
        text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname IN "
            "('users', 'memberships', 'refresh_tokens', 'api_keys', 'audit_logs')"
        )
    )
    assert {(r.relname, r.relrowsecurity, r.relforcerowsecurity) for r in rows} == {
        (name, True, True)
        for name in ("users", "memberships", "refresh_tokens", "api_keys", "audit_logs")
    }
    policies = await admin.scalar(
        text("SELECT count(*) FROM pg_policies WHERE tablename = 'refresh_tokens'")
    )
    assert policies == 0
