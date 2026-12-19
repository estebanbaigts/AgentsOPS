"""Engines and sessions for the two runtime database roles.

agentops_app sessions are always tenant scoped: app.tenant_id is set with a bound
parameter at the start of every transaction, so a service that commits twice stays
scoped. agentops_auth sessions serve pre-tenant lookups only.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.pool import Pool, PoolResetState

from agentops_server.core.config import Settings

_SET_TENANT = text("SELECT set_config('app.tenant_id', :tenant_id, true)")


class TenantScopedSession(Session):
    """Sync session class behind tenant AsyncSessions; see the after_begin hook."""


@event.listens_for(TenantScopedSession, "after_begin")
def _scope_transaction(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    tenant_id = session.info.get("tenant_id")
    if not isinstance(tenant_id, UUID):
        raise RuntimeError("tenant session opened without a tenant_id")
    connection.execute(_SET_TENANT, {"tenant_id": str(tenant_id)})


def _reset_connection(
    dbapi_connection: Any, connection_record: Any, reset_state: PoolResetState
) -> None:
    """Clears session level settings (an accidental SET app.tenant_id) before reuse."""
    if reset_state.terminate_only or not reset_state.asyncio_safe:
        return
    # Roll back pending work first; RESET ALL must then be committed, or the pool's own
    # rollback would undo it.
    dbapi_connection.rollback()
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("RESET ALL")
    finally:
        cursor.close()
    dbapi_connection.commit()


def _create_engine(url: str, poolclass: type[Pool] | None) -> AsyncEngine:
    engine = create_async_engine(url, pool_pre_ping=True, hide_parameters=True, poolclass=poolclass)
    event.listen(engine.sync_engine.pool, "reset", _reset_connection)
    return engine


class Database:
    def __init__(self, settings: Settings, poolclass: type[Pool] | None = None) -> None:
        # Worker tasks pass NullPool: a pooled connection cannot outlive its event loop.
        self.app_engine = _create_engine(settings.database_url.get_secret_value(), poolclass)
        self.auth_engine = _create_engine(settings.database_auth_url.get_secret_value(), poolclass)
        self._tenant_sessions = async_sessionmaker(
            self.app_engine, sync_session_class=TenantScopedSession, expire_on_commit=False
        )
        self._auth_sessions = async_sessionmaker(self.auth_engine, expire_on_commit=False)

    def tenant_session(self, tenant_id: UUID) -> AsyncSession:
        return self._tenant_sessions(info={"tenant_id": tenant_id})

    def auth_session(self) -> AsyncSession:
        return self._auth_sessions()

    async def ping(self) -> None:
        async with self.app_engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self.app_engine.dispose()
        await self.auth_engine.dispose()
