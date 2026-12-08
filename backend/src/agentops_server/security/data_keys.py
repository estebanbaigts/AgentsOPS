"""Per tenant data keys (DEKs) wrapped by the master key, and the cipher for *_enc columns.

DEKs are never cached: every request reads its tenant's rows through RLS, so deleting
them (crypto-shredding) takes effect at once.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.config import Settings
from agentops_server.db.tables import tenant_data_keys
from agentops_server.security.crypto import (
    decrypt_json,
    encrypt_json,
    new_data_key,
    unwrap_data_key,
    wrap_data_key,
)


@dataclass(frozen=True, slots=True)
class _WrappedKey:
    wrapped: bytes = field(repr=False)
    master_key_id: str
    retired: bool


@dataclass(frozen=True, slots=True)
class TenantCipher:
    """Encrypts JSON values bound to (tenant, table, column, row id)."""

    tenant_id: UUID
    current_version: int | None
    _master_key: bytes = field(repr=False)
    _keys: dict[int, _WrappedKey] = field(repr=False)

    def _dek(self, version: int) -> bytes:
        key = self._keys[version]
        return unwrap_data_key(
            self._master_key, key.master_key_id, self.tenant_id, version, key.wrapped
        )

    def encrypt(self, table: str, column: str, row_id: UUID, value: Any) -> bytes:
        version = self.current_version
        if version is None:
            raise RuntimeError("cipher was loaded without a current data key")
        return encrypt_json(
            self._dek(version), version, self.tenant_id, table, column, row_id, value
        )

    def decrypt(self, table: str, column: str, row_id: UUID, blob: bytes) -> Any:
        """Raises DecryptionError for a tampered blob or one of another tenant, column or row."""
        return decrypt_json(self._dek, self.tenant_id, table, column, row_id, blob)


async def _load_keys(session: AsyncSession, tenant_id: UUID) -> dict[int, _WrappedKey]:
    rows = await session.execute(
        select(
            tenant_data_keys.c.version,
            tenant_data_keys.c.wrapped_key,
            tenant_data_keys.c.master_key_id,
            tenant_data_keys.c.retired_at,
        ).where(tenant_data_keys.c.tenant_id == tenant_id)
    )
    return {
        row.version: _WrappedKey(row.wrapped_key, row.master_key_id, row.retired_at is not None)
        for row in rows
    }


def _current_version(keys: dict[int, _WrappedKey]) -> int | None:
    return max((version for version, key in keys.items() if not key.retired), default=None)


async def load_cipher(
    session: AsyncSession, settings: Settings, tenant_id: UUID, *, for_write: bool
) -> TenantCipher:
    """for_write creates the tenant's first DEK when it has no current one."""
    keys = await _load_keys(session, tenant_id)
    if for_write and _current_version(keys) is None:
        version = max(keys, default=0) + 1
        wrapped = wrap_data_key(
            settings.master_key_bytes(), settings.master_key_id, tenant_id, version, new_data_key()
        )
        # A concurrent first write wins the conflict; the re-read then returns its key.
        await session.execute(
            insert(tenant_data_keys)
            .values(
                tenant_id=tenant_id,
                version=version,
                wrapped_key=wrapped,
                master_key_id=settings.master_key_id,
            )
            .on_conflict_do_nothing()
        )
        keys = await _load_keys(session, tenant_id)
    return TenantCipher(tenant_id, _current_version(keys), settings.master_key_bytes(), keys)
