"""Per tenant runtime quotas: they guard the server's own provider keys, so only runtime
executions count."""

from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import AppError
from agentops_server.db.tables import executions
from agentops_server.modules.executions.service import OPEN

MAX_CONCURRENT_RUNS: Final = 5
MAX_TOKENS_PER_DAY: Final = 1_000_000
MAX_COST_USD_PER_DAY: Final = Decimal(10)


class QuotaExceededError(AppError):
    status, code, title = 429, "quota_exceeded", "A runtime quota is exhausted"


@dataclass(frozen=True)
class Quotas:
    concurrent_runs: int
    tokens_per_day: int
    cost_usd_per_day: Decimal

    @classmethod
    def of(cls, stored: dict[str, Any] | None) -> "Quotas":
        """tenants.quotas, a missing or null key taking the module default."""
        stored = stored or {}
        runs, tokens, cost = (
            stored.get(key)
            for key in ("max_concurrent_runs", "max_tokens_per_day", "max_cost_usd_per_day")
        )
        return cls(
            MAX_CONCURRENT_RUNS if runs is None else int(runs),
            MAX_TOKENS_PER_DAY if tokens is None else int(tokens),
            # PATCH /tenant stores the cost as a JSON string.
            MAX_COST_USD_PER_DAY if cost is None else Decimal(str(cost)),
        )


@dataclass(frozen=True)
class Usage:
    open_runs: int
    tokens_today: int
    cost_today: Decimal


def day_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(UTC).date(), time(), UTC)


async def usage(session: AsyncSession, tenant_id: UUID, now: datetime) -> Usage:
    """Today's spend: every open run, and every run that ended today, counted whole.

    A run that crosses midnight counts in full on the day it ends, so no spend escapes the
    window; the price is counting its spend from before midnight a second time.
    """
    c = executions.c
    row = (
        await session.execute(
            select(
                func.count().filter(c.status.in_(OPEN)),
                func.coalesce(func.sum(c.total_tokens), 0),
                func.coalesce(func.sum(c.cost_usd), 0),
            ).where(
                c.tenant_id == tenant_id,
                c.origin == "runtime",
                or_(c.status.in_(OPEN), c.ended_at >= day_start(now)),
            )
        )
    ).one()
    return Usage(int(row[0]), int(row[1]), Decimal(row[2]))


def exhausted(quotas: Quotas, used: Usage, *, starting: bool) -> str | None:
    """The first quota used up, by its API name; concurrency only counts for a new run."""
    if starting and used.open_runs >= quotas.concurrent_runs:
        return "concurrent_runs"
    if used.tokens_today >= quotas.tokens_per_day:
        return "tokens_per_day"
    if used.cost_today >= quotas.cost_usd_per_day:
        return "cost_usd_per_day"
    return None
