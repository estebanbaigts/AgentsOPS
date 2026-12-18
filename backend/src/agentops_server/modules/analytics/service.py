"""Aggregations over the caller's executions and spans, through the RLS bound app role.

Each request holds one of a few per tenant slots in Redis and one of a few per process slots,
and runs in one transaction under a short statement_timeout, so analytics cannot starve the
shared database or the connection pool.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Final, cast

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import (
    ColumnElement,
    DateTime,
    Float,
    FromClause,
    Interval,
    and_,
    func,
    literal,
    literal_column,
    select,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import (
    RateLimitedError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from agentops_server.db.tables import agents, executions, spans, tenants
from agentops_server.modules.analytics.schemas import (
    EXECUTION_RANGE,
    SPAN_RANGE,
    AnalyticsQuery,
    TimeseriesQuery,
)
from agentops_server.modules.context import RequestContext
from agentops_server.modules.executions.service import llm_filter, scope_filters
from agentops_server.security.principal import Principal

STATEMENT_TIMEOUT = "3s"
QUERY_CANCELED: Final = "57014"
BUSY_PREFIX: Final = "ao:analytics:"
BUSY_LIMIT: Final = 4
PROCESS_LIMIT: Final = 8
# Longer than any request can run, so the expiry only frees slots a crashed worker leaked;
# refused requests leave it alone, so a tenant whose slots all leaked is free within it.
BUSY_TTL_SECONDS: Final = 60
STATUSES: Final = ("PENDING", "RUNNING", "COMPLETED", "FAILED", "CANCELLED")
HISTOGRAM_BOUNDS: Final = (100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000, 300000, None)
MAX_BUCKETS: Final = 2000
STEPS: Final = {"hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1)}
TOP_AGENTS: Final = 5
TOP_ERRORS: Final = 10
TOP_COST_AGENTS: Final = 50
TOP_COST_MODELS: Final = 50
TOP_LLM_MODELS: Final = 100

logger = structlog.get_logger(__name__)


class AnalyticsBusyError(RateLimitedError):
    code, title = "analytics_busy", "Too many analytics requests in flight for this tenant"


class AnalyticsTimeoutError(ServiceUnavailableError):
    code, title = "analytics_timeout", "The analytics query took too long"


_TAKE_SLOT: Final = """
local count = redis.call('INCR', KEYS[1])
if count > tonumber(ARGV[1]) then
  redis.call('DECR', KEYS[1])
  return 0
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""
# Each request holds a pooled connection, so tenants together stay below the 15 a process has.
_process_slots: Final = asyncio.Semaphore(PROCESS_LIMIT)


async def _enter(redis: Redis, key: str) -> bool:
    """Takes a slot; False when Redis is down, which lets the request through uncounted."""
    # shortcut: a slot leaked by a crashed worker stays taken while the tenant keeps getting
    # through, move to a sorted set of request ids if that is ever seen.
    try:
        taken = await redis.register_script(_TAKE_SLOT)(
            keys=[key], args=[BUSY_LIMIT, BUSY_TTL_SECONDS]
        )
    except RedisError:
        logger.warning("analytics_limiter_unavailable")
        return False
    if not taken:
        raise AnalyticsBusyError(headers={"Retry-After": "1"})
    return True


async def _leave(redis: Redis, key: str) -> None:
    try:
        await redis.decr(key)
    except RedisError:
        logger.warning("analytics_limiter_unavailable")


async def _settle[T](task: asyncio.Task[T]) -> T:
    """Awaits task to its end even when the request is cancelled meanwhile, then cancels."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise


@asynccontextmanager
async def _guarded(ctx: RequestContext, principal: Principal) -> AsyncIterator[AsyncSession]:
    if _process_slots.locked():
        raise AnalyticsBusyError(headers={"Retry-After": "1"})
    await _process_slots.acquire()
    key = f"{BUSY_PREFIX}{principal.tenant_id}"
    # A task, so a cancel landing mid INCR still finds out whether the slot was taken.
    entering = asyncio.create_task(_enter(ctx.redis, key))
    try:
        await _settle(entering)
        async with ctx.db.tenant_session(principal.tenant_id) as session:
            await session.execute(
                select(func.set_config("statement_timeout", STATEMENT_TIMEOUT, True))
            )
            yield session
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == QUERY_CANCELED:
            raise AnalyticsTimeoutError(headers={"Retry-After": "5"}) from None
        raise
    finally:
        _process_slots.release()
        settled = entering.done() and not entering.cancelled() and not entering.exception()
        if settled and entering.result():
            await _settle(asyncio.create_task(_leave(ctx.redis, key)))


async def _scope(
    session: AsyncSession, principal: Principal, query: AnalyticsQuery
) -> list[ColumnElement[bool]]:
    """Execution conditions without provider and model; demo data only shows on its own."""
    conditions = scope_filters(principal, query)
    if query.origin is None:
        is_demo = await session.scalar(
            select(tenants.c.is_demo).where(tenants.c.id == principal.tenant_id)
        )
        origin = executions.c.origin
        conditions.append(origin == "demo" if is_demo else origin != "demo")
    return conditions


def _span_filters(
    principal: Principal, query: AnalyticsQuery, *, llm_only: bool
) -> list[ColumnElement[bool]]:
    s = spans.c
    conditions: list[ColumnElement[bool]] = [s.tenant_id == principal.tenant_id]
    if llm_only or query.provider is not None or query.model is not None:
        conditions.append(s.kind == "llm_call")
    for column in ("provider", "model"):
        if (value := getattr(query, column)) is not None:
            conditions.append(s[column] == value)
    return conditions


def _spans_with_executions() -> FromClause:
    return spans.join(
        executions,
        and_(executions.c.tenant_id == spans.c.tenant_id, executions.c.id == spans.c.execution_id),
    )


def _with_agents(source: FromClause = executions) -> FromClause:
    return source.join(
        agents,
        and_(agents.c.tenant_id == executions.c.tenant_id, agents.c.id == executions.c.agent_id),
    )


def _money(total: ColumnElement[Any]) -> ColumnElement[Any]:
    """Six decimals even for zero, so every amount renders like a stored cost."""
    return func.round(func.coalesce(total, 0), 6)


def _percentile(fraction: float, column: ColumnElement[Any]) -> ColumnElement[Any]:
    return func.percentile_cont(fraction).within_group(column)


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


async def overview(ctx: RequestContext, principal: Principal, query: AnalyticsQuery) -> Any:
    query = query.resolved(ctx.now, EXECUTION_RANGE)
    c = executions.c
    timed = and_(c.status.in_(("COMPLETED", "FAILED")), c.duration_ms.is_not(None))
    async with _guarded(ctx, principal) as session:
        where = await _scope(session, principal, query) + llm_filter(query)
        totals = (
            await session.execute(
                select(
                    func.count().label("executions"),
                    *[func.count().filter(c.status == status).label(status) for status in STATUSES],
                    sql_cast(func.avg(c.duration_ms).filter(timed), Float).label("avg"),
                    _percentile(0.95, c.duration_ms).filter(timed).label("p95"),
                    func.coalesce(func.sum(c.input_tokens), 0).label("input_tokens"),
                    func.coalesce(func.sum(c.output_tokens), 0).label("output_tokens"),
                    func.coalesce(func.sum(c.total_tokens), 0).label("total_tokens"),
                    _money(func.sum(c.cost_usd)).label("cost_usd"),
                    func.count().filter(c.cost_complete.is_(False)).label("unknown"),
                ).where(*where)
            )
        ).one()
        count = func.count().label("executions")
        top_agents = await session.execute(
            select(c.agent_id, agents.c.name, count)
            .select_from(_with_agents())
            .where(*where)
            .group_by(c.agent_id, agents.c.name)
            .order_by(count.desc(), c.agent_id)
            .limit(TOP_AGENTS)
        )
        errors = func.count().label("count")
        top_errors = await session.execute(
            select(c.error_type, errors)
            .where(*where, c.status == "FAILED")
            .group_by(c.error_type)
            .order_by(errors.desc(), c.error_type)
            .limit(TOP_ERRORS)
        )
    by_status = {status: totals._mapping[status] for status in STATUSES}
    return {
        "executions": totals.executions,
        "by_status": by_status,
        "success_rate": _ratio(
            by_status["COMPLETED"], by_status["COMPLETED"] + by_status["FAILED"]
        ),
        "avg_duration_ms": totals.avg,
        "p95_duration_ms": totals.p95,
        "input_tokens": totals.input_tokens,
        "output_tokens": totals.output_tokens,
        "total_tokens": totals.total_tokens,
        "cost_usd": totals.cost_usd,
        "unknown_cost_executions": totals.unknown,
        "top_agents": [dict(row._mapping) for row in top_agents],
        "errors": [dict(row._mapping) for row in top_errors],
    }


def _truncate(value: datetime, unit: str) -> datetime:
    value = value.replace(minute=0, second=0, microsecond=0)
    if unit == "hour":
        return value
    value = value.replace(hour=0)
    return value if unit == "day" else value - timedelta(days=value.weekday())


def _bucket(query: TimeseriesQuery, span: timedelta) -> str:
    if query.bucket is not None:
        return query.bucket
    if span <= timedelta(days=2):
        return "hour"
    return "day" if span <= timedelta(days=90) else "week"


async def timeseries(ctx: RequestContext, principal: Principal, query: TimeseriesQuery) -> Any:
    query = query.resolved(ctx.now, EXECUTION_RANGE)
    start, end = cast(datetime, query.from_), cast(datetime, query.to)
    unit = _bucket(query, end - start)
    step = STEPS[unit]
    # Naive UTC throughout, so a day step never meets a daylight saving shift.
    first = _truncate(start, unit).replace(tzinfo=None)
    last = _truncate(end - timedelta(microseconds=1), unit).replace(tzinfo=None)
    if (last - first) // step + 1 > MAX_BUCKETS:
        raise ValidationFailedError(f"the range holds more than {MAX_BUCKETS} {unit} buckets")
    c = executions.c
    async with _guarded(ctx, principal) as session:
        where = await _scope(session, principal, query) + llm_filter(query)
        # Inline constants: bound parameters would make GROUP BY differ from the select list.
        utc = func.timezone(literal_column("'UTC'"), c.created_at)
        bucket = func.date_trunc(literal_column(f"'{unit}'"), utc).label("bucket")
        totals = (
            select(
                bucket,
                func.count().label("executions"),
                func.count().filter(c.status == "FAILED").label("failed"),
                func.sum(c.cost_usd).label("cost"),
                func.count().filter(c.cost_complete.is_(False)).label("unknown"),
                func.sum(c.total_tokens).label("tokens"),
            )
            .where(*where)
            .group_by(bucket)
            .subquery()
        )
        grid = select(
            func.generate_series(
                literal(first, DateTime()), literal(last, DateTime()), literal(step, Interval())
            ).label("bucket")
        ).subquery()
        rows = await session.execute(
            select(
                func.timezone("UTC", grid.c.bucket).label("bucket_start"),
                func.coalesce(totals.c.executions, 0).label("executions"),
                func.coalesce(totals.c.failed, 0).label("failed"),
                _money(totals.c.cost).label("cost_usd"),
                func.coalesce(totals.c.unknown, 0).label("unknown_cost_executions"),
                func.coalesce(totals.c.tokens, 0).label("total_tokens"),
            )
            .select_from(grid.outerjoin(totals, totals.c.bucket == grid.c.bucket))
            .order_by(grid.c.bucket)
        )
    return [dict(row._mapping) for row in rows]


async def costs(ctx: RequestContext, principal: Principal, query: AnalyticsQuery) -> Any:
    query = query.resolved(ctx.now, SPAN_RANGE)
    c, s = executions.c, spans.c
    async with _guarded(ctx, principal) as session:
        scope = await _scope(session, principal, query)
        span_where = scope + _span_filters(principal, query, llm_only=True)
        source: FromClause = executions
        if query.provider is None and query.model is None:
            money, where = c.cost_usd, scope
        else:
            # Only the filtered calls' cost, as by_provider: their executions also paid others.
            money, where = s.cost_usd, span_where
            source = _spans_with_executions()
        runs = func.count(c.id.distinct())
        totals = (
            await session.execute(
                select(
                    _money(func.sum(money)).label("cost_usd"),
                    runs.filter(c.cost_complete.is_(False)).label("unknown"),
                )
                .select_from(source)
                .where(*where)
            )
        ).one()
        agent_cost = _money(func.sum(money)).label("cost_usd")
        by_agent = await session.execute(
            select(c.agent_id, agents.c.name, agent_cost, runs.label("executions"))
            .select_from(_with_agents(source))
            .where(*where)
            .group_by(c.agent_id, agents.c.name)
            .order_by(agent_cost.desc(), c.agent_id)
            .limit(TOP_COST_AGENTS)
        )
        span_cost = _money(func.sum(s.cost_usd)).label("cost_usd")
        calls = func.count().label("calls")
        by_provider = await session.execute(
            select(s.provider, span_cost, calls)
            .select_from(_spans_with_executions())
            .where(*span_where)
            .group_by(s.provider)
            .order_by(span_cost.desc(), s.provider)
        )
        by_model = await session.execute(
            select(
                s.provider,
                s.model,
                span_cost,
                calls,
                func.count().filter(s.cost_usd.is_(None)).label("unknown_cost_calls"),
            )
            .select_from(_spans_with_executions())
            .where(*span_where)
            .group_by(s.provider, s.model)
            .order_by(span_cost.desc(), calls.desc(), s.provider, s.model)
            .limit(TOP_COST_MODELS)
        )
        sources = (
            await session.execute(
                select(
                    func.count().filter(s.cost_source == "unknown_model").label("unknown"),
                    func.count(s.cost_source).label("priced"),
                )
                .select_from(_spans_with_executions())
                .where(*span_where)
            )
        ).one()
    return {
        "cost_usd": totals.cost_usd,
        "unknown_cost_executions": totals.unknown,
        "by_agent": [dict(row._mapping) for row in by_agent],
        "by_provider": [dict(row._mapping) for row in by_provider],
        "by_model": [dict(row._mapping) for row in by_model],
        "unknown_price_share": _ratio(sources.unknown, sources.priced),
    }


def _histogram_counts(column: ColumnElement[Any]) -> list[ColumnElement[Any]]:
    counts: list[ColumnElement[Any]] = []
    lower = None
    for upper in HISTOGRAM_BOUNDS:
        band = [column > lower] if lower is not None else []
        band += [column <= upper] if upper is not None else []
        counts.append(func.count().filter(and_(*band)))
        lower = upper
    return counts


async def latency(ctx: RequestContext, principal: Principal, query: AnalyticsQuery) -> Any:
    query = query.resolved(ctx.now, SPAN_RANGE)
    c, s = executions.c, spans.c
    async with _guarded(ctx, principal) as session:
        scope = await _scope(session, principal, query)
        timed = [c.status.in_(("COMPLETED", "FAILED")), c.duration_ms.is_not(None)]
        overall = (
            await session.execute(
                select(
                    *_histogram_counts(c.duration_ms),
                    *[_percentile(f, c.duration_ms) for f in (0.5, 0.9, 0.95, 0.99)],
                ).where(*scope, *llm_filter(query), *timed)
            )
        ).one()
        by_kind = await session.execute(
            select(
                s.kind,
                func.count().label("count"),
                _percentile(0.5, s.duration_ms).label("p50"),
                _percentile(0.95, s.duration_ms).label("p95"),
                _percentile(0.99, s.duration_ms).label("p99"),
            )
            .select_from(_spans_with_executions())
            .where(*scope, *_span_filters(principal, query, llm_only=False))
            .where(s.duration_ms.is_not(None))
            .group_by(s.kind)
            .order_by(s.kind)
        )
    values = list(overall)
    bands = len(HISTOGRAM_BOUNDS)
    return {
        "executions": {
            "histogram": [
                {"le": upper, "count": count}
                for upper, count in zip(HISTOGRAM_BOUNDS, values[:bands], strict=True)
            ],
            **dict(zip(("p50", "p90", "p95", "p99"), values[bands:], strict=True)),
        },
        "by_span_kind": [dict(row._mapping) for row in by_kind],
    }


async def llm(ctx: RequestContext, principal: Principal, query: AnalyticsQuery) -> Any:
    query = query.resolved(ctx.now, SPAN_RANGE)
    s = spans.c
    calls = func.count().label("calls")
    async with _guarded(ctx, principal) as session:
        scope = await _scope(session, principal, query)
        rows = await session.execute(
            select(
                s.provider,
                s.model,
                calls,
                func.count().filter(s.status == "error").label("errors"),
                func.coalesce(func.sum(s.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(s.output_tokens), 0).label("output_tokens"),
                (
                    func.coalesce(func.sum(s.input_tokens), 0)
                    + func.coalesce(func.sum(s.output_tokens), 0)
                ).label("total_tokens"),
                sql_cast(func.avg(s.duration_ms), Float).label("avg_latency_ms"),
                _percentile(0.95, s.duration_ms).label("p95_latency_ms"),
                _money(func.sum(s.cost_usd)).label("cost_usd"),
                func.count().filter(s.cost_usd.is_(None)).label("unknown_cost_calls"),
            )
            .select_from(_spans_with_executions())
            .where(*scope, *_span_filters(principal, query, llm_only=True))
            .group_by(s.provider, s.model)
            .order_by(calls.desc(), s.provider, s.model)
            .limit(TOP_LLM_MODELS)
        )
    items = []
    for row in rows:
        item = dict(row._mapping)
        item["error_rate"] = item["errors"] / item["calls"]
        items.append(item)
    return items
