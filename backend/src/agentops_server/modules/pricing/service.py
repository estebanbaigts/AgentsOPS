"""Model prices: the read only list and the cost lookup used at ingestion."""

import base64
import binascii
import json
import re
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Final

from sqlalchemy import Row, and_, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import ValidationFailedError
from agentops_server.db.tables import model_prices
from agentops_server.modules.context import RequestContext
from agentops_server.modules.executions.schemas import COST_SCALE
from agentops_server.modules.executions.service import MAX_COST
from agentops_server.security.principal import Principal

type Price = Row[*tuple[Any, ...]]
type Prices = dict[str, list[Price]]

MTOK: Final = Decimal(1_000_000)
# A dated or alias suffix only, so gpt-4o-2024-08-06 prices as gpt-4o but gpt-4o-mini does not.
_SUFFIX: Final = re.compile(r"[-@]([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}|latest)")
_COLUMNS: Final = (
    model_prices.c.id,
    model_prices.c.provider,
    model_prices.c.model,
    model_prices.c.input_usd_per_mtok,
    model_prices.c.output_usd_per_mtok,
    model_prices.c.effective_from,
    model_prices.c.source_note,
)


async def load(session: AsyncSession) -> Prices:
    """The whole table, latest effective_from first per provider.

    shortcut: one query of every row per batch, fine for hundreds of rows; filter by the
    batch's providers once the table grows past that.
    """
    rows = (
        await session.execute(
            select(*_COLUMNS).order_by(
                model_prices.c.provider, model_prices.c.effective_from.desc()
            )
        )
    ).all()
    prices: Prices = {}
    for row in rows:
        prices.setdefault(row.provider, []).append(row)
    return prices


def find(rows: Sequence[Price], model: str, day: date) -> Price | None:
    """rows are one provider's prices, latest first: an exact model beats the longest prefix."""
    best: Price | None = None
    for row in rows:
        if row.effective_from > day:
            continue
        if row.model == model:
            return row
        prefix = model.startswith(row.model) and _SUFFIX.fullmatch(model[len(row.model) :])
        if prefix and (best is None or len(row.model) > len(best.model)):
            best = row
    return best


def cost(price: Price, input_tokens: int | None, output_tokens: int | None) -> Decimal:
    raw: Decimal = (
        Decimal(input_tokens or 0) * price.input_usd_per_mtok
        + Decimal(output_tokens or 0) * price.output_usd_per_mtok
    ) / MTOK
    return min(raw.quantize(COST_SCALE, ROUND_HALF_EVEN), MAX_COST)


def _encode_cursor(row: dict[str, Any]) -> str:
    values = [row["provider"], row["model"], row["effective_from"].isoformat()]
    return base64.urlsafe_b64encode(json.dumps(values).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, str, date]:
    invalid = ValidationFailedError("invalid cursor")
    try:
        values: Any = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if not isinstance(values, list) or len(values) != 3:
            raise invalid
        if not all(isinstance(value, str) for value in values):
            raise invalid
        provider, model, day = values
        # Postgres text refuses NUL and surrogates, which would fail the query instead.
        if "\x00" in provider + model:
            raise invalid
        (provider + model).encode()
        return provider, model, date.fromisoformat(day)
    except (binascii.Error, ValueError, TypeError, UnicodeError):
        raise invalid from None


async def list_prices(
    ctx: RequestContext,
    principal: Principal,
    *,
    limit: int,
    cursor: str | None,
    provider: str | None,
    model: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    c = model_prices.c
    query = (
        select(*_COLUMNS).order_by(c.provider, c.model, c.effective_from.desc()).limit(limit + 1)
    )
    if provider is not None:
        query = query.where(c.provider == provider)
    if model is not None:
        query = query.where(c.model == model)
    if cursor is not None:
        last_provider, last_model, last_day = _decode_cursor(cursor)
        pair, last = tuple_(c.provider, c.model), tuple_(last_provider, last_model)
        query = query.where(or_(pair > last, and_(pair == last, c.effective_from < last_day)))
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(query)).all()
    items = [dict(row._mapping) for row in rows[:limit]]
    return items, _encode_cursor(items[-1]) if len(rows) > limit else None
