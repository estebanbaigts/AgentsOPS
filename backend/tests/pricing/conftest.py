"""Seed file access and dated test prices under a provider the seed never uses."""

import json
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from importlib.resources import files
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7

MODEL_PRICES = "/api/v1/model-prices"
TEST_PROVIDER = "acme-llm"
# (key, model, input, output, effective_from)
DATED = (
    ("early", "m1", "1.000000", "2.000000", "2026-01-01"),
    ("late", "m1", "3.000000", "4.000000", "2026-06-01"),
)


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Tests here write users and tenants; the admin fixture truncates them afterwards."""


def seed_rows() -> list[dict[str, Any]]:
    seed = files("agentops_server.db") / "seed" / "model_prices_2026_12.json"
    rows: list[dict[str, Any]] = json.loads(seed.read_text())
    return rows


@pytest.fixture
async def dated_prices(admin: AsyncConnection) -> AsyncIterator[dict[str, str]]:
    """Two dated prices of one model; spans referencing them go before the rows themselves."""
    ids = {key: str(uuid7()) for key, *_ in DATED}
    for key, model, input_price, output_price, day in DATED:
        await admin.execute(
            text(
                "INSERT INTO model_prices (id, provider, model, input_usd_per_mtok,"
                " output_usd_per_mtok, effective_from, source_note)"
                " VALUES (:id, :p, :m, :i, :o, :d, 'test price')"
            ),
            {
                "id": ids[key],
                "p": TEST_PROVIDER,
                "m": model,
                "i": Decimal(input_price),
                "o": Decimal(output_price),
                "d": date.fromisoformat(day),
            },
        )
    await admin.commit()
    yield ids
    await admin.rollback()
    await admin.execute(text("TRUNCATE users, audit_logs, tenants CASCADE"))
    await admin.execute(text("DELETE FROM model_prices WHERE provider = :p"), {"p": TEST_PROVIDER})
    await admin.commit()
