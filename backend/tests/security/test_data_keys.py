"""Tenant data keys against the real database: lazy creation, races, rotation, binding."""

import asyncio
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.config import Settings
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.security.crypto import DecryptionError
from agentops_server.security.data_keys import TenantCipher, load_cipher
from tests.conftest import wait_for_lock_waiter

SECRET = {"prompt": "the launch code is 4815162342", "nested": ["é", 1, None]}
ROW = uuid7()


async def _tenant(admin: AsyncConnection, slug: str) -> UUID:
    tenant_id = uuid7()
    await admin.execute(
        text("INSERT INTO tenants (id, name, slug) VALUES (:id, :s, :s)"),
        {"id": tenant_id, "s": slug},
    )
    await admin.commit()
    return tenant_id


@pytest.fixture
async def acme(admin: AsyncConnection) -> UUID:
    return await _tenant(admin, "acme")


@pytest.fixture
async def globex(admin: AsyncConnection) -> UUID:
    return await _tenant(admin, "globex")


async def _key_rows(admin: AsyncConnection, tenant_id: UUID) -> list[tuple[int, str, bool]]:
    rows = await admin.execute(
        text(
            "SELECT version, master_key_id, retired_at IS NOT NULL AS retired "
            "FROM tenant_data_keys WHERE tenant_id = :t ORDER BY version"
        ),
        {"t": tenant_id},
    )
    await admin.rollback()
    return [(row.version, row.master_key_id, row.retired) for row in rows]


async def _cipher(
    database: Database, settings: Settings, tenant_id: UUID, *, for_write: bool = False
) -> TenantCipher:
    async with database.tenant_session(tenant_id) as session:
        cipher = await load_cipher(session, settings, tenant_id, for_write=for_write)
        await session.commit()
    return cipher


async def test_first_write_creates_the_key_and_reads_never_do(
    database: Database, test_settings: Settings, admin: AsyncConnection, acme: UUID
) -> None:
    reader = await _cipher(database, test_settings, acme)
    assert reader.current_version is None
    with pytest.raises(RuntimeError):
        reader.encrypt("executions", "input_enc", ROW, SECRET)
    assert await _key_rows(admin, acme) == []

    writer = await _cipher(database, test_settings, acme, for_write=True)
    assert writer.current_version == 1
    assert await _key_rows(admin, acme) == [(1, test_settings.master_key_id, False)]
    again = await _cipher(database, test_settings, acme, for_write=True)
    assert again.current_version == 1
    assert len(await _key_rows(admin, acme)) == 1

    wrapped = await admin.scalar(
        text("SELECT wrapped_key FROM tenant_data_keys WHERE tenant_id = :t"), {"t": acme}
    )
    await admin.rollback()
    assert test_settings.master_key_bytes() not in wrapped
    assert test_settings.master_key.get_secret_value() not in repr(writer)


async def test_round_trip_and_ciphertext_hides_the_plaintext(
    database: Database, test_settings: Settings, acme: UUID
) -> None:
    writer = await _cipher(database, test_settings, acme, for_write=True)
    blob = writer.encrypt("executions", "input_enc", ROW, SECRET)
    assert b"4815162342" not in blob
    assert writer.encrypt("executions", "input_enc", ROW, SECRET) != blob
    reader = await _cipher(database, test_settings, acme)
    assert reader.decrypt("executions", "input_enc", ROW, blob) == SECRET


async def test_concurrent_first_writes_agree_on_one_key(
    database: Database, test_settings: Settings, admin: AsyncConnection, acme: UUID
) -> None:
    async def first_write(index: int) -> bytes:
        async with database.tenant_session(acme) as session:
            cipher = await load_cipher(session, test_settings, acme, for_write=True)
            await session.commit()
        return cipher.encrypt("spans", "input_enc", ROW, index)

    blobs = await asyncio.gather(*(first_write(i) for i in range(8)))
    assert await _key_rows(admin, acme) == [(1, test_settings.master_key_id, False)]
    reader = await _cipher(database, test_settings, acme)
    assert [reader.decrypt("spans", "input_enc", ROW, b) for b in blobs] == list(range(8))


async def test_a_blocked_first_write_reuses_the_winners_key(
    database: Database, test_settings: Settings, admin: AsyncConnection, acme: UUID
) -> None:
    async with database.tenant_session(acme) as winner:
        first = await load_cipher(winner, test_settings, acme, for_write=True)

        async def loser() -> TenantCipher:
            return await _cipher(database, test_settings, acme, for_write=True)

        task = asyncio.create_task(loser())
        # The loser's insert waits on the winner's uncommitted key row.
        await wait_for_lock_waiter(admin)
        await winner.commit()
    second = await task
    blob = first.encrypt("executions", "output_enc", ROW, SECRET)
    assert second.current_version == 1
    assert second.decrypt("executions", "output_enc", ROW, blob) == SECRET


async def test_blob_is_bound_to_tenant_table_column_and_row(
    database: Database, test_settings: Settings, acme: UUID, globex: UUID
) -> None:
    blob = (await _cipher(database, test_settings, acme, for_write=True)).encrypt(
        "executions", "input_enc", ROW, SECRET
    )
    acme_reader = await _cipher(database, test_settings, acme)
    for table, column, row in (
        ("executions", "output_enc", ROW),
        ("executions", "error_message_enc", ROW),
        ("spans", "input_enc", ROW),
        ("executions", "input_enc", uuid7()),
    ):
        with pytest.raises(DecryptionError):
            acme_reader.decrypt(table, column, row, blob)
    globex_writer = await _cipher(database, test_settings, globex, for_write=True)
    with pytest.raises(DecryptionError):
        globex_writer.decrypt("executions", "input_enc", ROW, blob)


@pytest.mark.parametrize("position", [0, 1, 4, 5, 12, 17, 30, -1])
async def test_tampered_blob_fails_closed(
    database: Database, test_settings: Settings, acme: UUID, position: int
) -> None:
    cipher = await _cipher(database, test_settings, acme, for_write=True)
    blob = bytearray(cipher.encrypt("spans", "output_enc", ROW, SECRET))
    blob[position] ^= 0x01
    with pytest.raises(DecryptionError, match=r"^decryption failed$"):
        cipher.decrypt("spans", "output_enc", ROW, bytes(blob))
    with pytest.raises(DecryptionError):
        cipher.decrypt("spans", "output_enc", ROW, bytes(blob[:20]))


async def test_retired_key_still_decrypts_and_a_new_version_takes_over(
    database: Database, test_settings: Settings, admin: AsyncConnection, acme: UUID
) -> None:
    old_blob = (await _cipher(database, test_settings, acme, for_write=True)).encrypt(
        "executions", "input_enc", ROW, "old"
    )
    await admin.execute(text("UPDATE tenant_data_keys SET retired_at = now()"))
    await admin.commit()
    reader = await _cipher(database, test_settings, acme)
    assert reader.current_version is None
    writer = await _cipher(database, test_settings, acme, for_write=True)
    assert writer.current_version == 2
    new_blob = writer.encrypt("executions", "input_enc", ROW, "new")
    assert int.from_bytes(new_blob[1:5]) == 2
    assert writer.decrypt("executions", "input_enc", ROW, old_blob) == "old"
    assert writer.decrypt("executions", "input_enc", ROW, new_blob) == "new"
    assert [row[0] for row in await _key_rows(admin, acme)] == [1, 2]


async def test_wrong_master_key_or_shredded_keys_fail_closed(
    database: Database, test_settings: Settings, admin: AsyncConnection, acme: UUID
) -> None:
    blob = (await _cipher(database, test_settings, acme, for_write=True)).encrypt(
        "executions", "input_enc", ROW, SECRET
    )
    other_master = test_settings.model_copy(update={"master_key": SecretStr("A" * 43)})
    with pytest.raises(DecryptionError):
        (await _cipher(database, other_master, acme)).decrypt("executions", "input_enc", ROW, blob)
    await admin.execute(text("DELETE FROM tenant_data_keys"))
    await admin.commit()
    with pytest.raises(DecryptionError):
        (await _cipher(database, test_settings, acme)).decrypt("executions", "input_enc", ROW, blob)
