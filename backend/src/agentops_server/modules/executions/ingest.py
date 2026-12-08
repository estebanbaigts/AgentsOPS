"""Batches of execution, span and completion items with per item results.

Items run in order, each in its own savepoint, so a bad item never fails the batch.
Totals of every touched execution are recomputed in the batch's transaction.
"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Text, case, func, literal, literal_column, select, update
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import (
    AppError,
    NotFoundError,
    ValidationFailedError,
    safe_loc,
)
from agentops_server.core.ids import uuid7
from agentops_server.core.text import PRINTABLE
from agentops_server.db.tables import agents, executions, spans
from agentops_server.modules.agents.service import lock_agent_creation, tenant_redaction
from agentops_server.modules.context import RequestContext
from agentops_server.modules.executions import service
from agentops_server.modules.executions.schemas import (
    CompletionItem,
    ExecutionItem,
    IngestItem,
    SpanEvent,
    SpanItem,
    Usage,
)
from agentops_server.modules.pricing import service as pricing
from agentops_server.security.data_keys import TenantCipher, load_cipher
from agentops_server.security.principal import Principal
from agentops_server.security.redaction import (
    MARKER,
    MAX_FIELD_BYTES,
    RedactionConfig,
    truncate_json,
)
from agentops_server.security.redaction.truncate import JSONB_SPACING

MAX_SPANS_PER_EXECUTION: Final = 10_000
START_MISSING: Final = "agentops.start_missing"
_PROVIDER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_PRINTABLE = re.compile(PRINTABLE)


class SpanLimitError(AppError):
    status, code, title = 422, "too_large", "The execution holds too many spans"


class KindError(ValidationFailedError):
    title = "A span cannot change its kind to or from llm_call"


@dataclass
class _Batch:
    ctx: RequestContext
    principal: Principal
    session: AsyncSession
    cipher: TenantCipher
    redaction: RedactionConfig
    span_counts: dict[UUID, int] = field(default_factory=dict)
    touched: set[UUID] = field(default_factory=set)
    prices: pricing.Prices | None = None

    async def execution(self, condition: Any) -> service.Locked:
        row = await service.lock_execution(self.session, self.principal.tenant_id, condition)
        if row is None:
            raise service.UnknownExecutionError()
        return row

    async def computed_cost(
        self,
        provider: str | None,
        model: str | None,
        at: datetime,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> tuple[Decimal, UUID] | None:
        """The cost from model_prices and the price's id, or None when no price applies."""
        if provider is None or model is None:
            return None
        if input_tokens is None and output_tokens is None:
            return None
        if self.prices is None:
            self.prices = await pricing.load(self.session)
        price = pricing.find(self.prices.get(provider, []), model, at.astimezone(UTC).date())
        if price is None:
            return None
        return pricing.cost(price, input_tokens, output_tokens), price.id


type Handler = Callable[[_Batch, Any], Awaitable[None]]


def _provider_and_model(attributes: dict[str, Any]) -> tuple[str | None, str | None]:
    provider = attributes.get("gen_ai.system")
    provider = provider.strip().lower() if isinstance(provider, str) else None
    model = attributes.get("gen_ai.response.model") or attributes.get("gen_ai.request.model")
    valid_model = isinstance(model, str) and 0 < len(model) <= 128 and _PRINTABLE.fullmatch(model)
    return (
        provider if provider and _PROVIDER.fullmatch(provider) else None,
        model if valid_model else None,
    )


async def _stored_cost(
    batch: _Batch,
    execution: service.Locked,
    event: SpanEvent,
    *,
    provider: str | None,
    model: str | None,
    usage: Usage | None,
) -> tuple[Decimal, UUID] | None:
    """The computed cost of the span as the upsert will merge it, so it prices the stored model."""
    c = spans.c
    stored = (
        await batch.session.execute(
            select(
                c.provider,
                c.model,
                c.input_tokens,
                c.output_tokens,
                c.cost_usd,
                c.started_at,
                c.ended_at,
            ).where(
                c.tenant_id == batch.principal.tenant_id,
                c.execution_id == execution.id,
                c.span_id == event.span_id,
            )
        )
    ).one_or_none()
    if stored is not None and stored.cost_usd is not None:
        return None
    input_tokens = None if usage is None else usage.input_tokens
    output_tokens = None if usage is None else usage.output_tokens
    ended, started = event.ended, event.started
    if stored is not None:
        provider, model = stored.provider or provider, stored.model or model
        input_tokens = stored.input_tokens if stored.input_tokens is not None else input_tokens
        output_tokens = stored.output_tokens if stored.output_tokens is not None else output_tokens
        ended = stored.ended_at or ended
        started = min(filter(None, (stored.started_at, started)), default=None)
    return await batch.computed_cost(
        provider, model, ended or started or batch.ctx.now, input_tokens, output_tokens
    )


async def _write_span(batch: _Batch, execution: service.Locked, event: SpanEvent) -> None:
    """Upserts one span event with the merge rules of database-schema.md."""
    service.require_sdk(execution)
    redaction, finished = batch.redaction, event.phase != "start"
    service.require_plain(redaction, event.name, event.error.type if event.error else None)
    counts: dict[str, int] = {}
    # agentops.* keys are server markers, so clients cannot forge them.
    attributes = service.clean_object(
        {k: v for k, v in event.attributes.items() if not k.startswith("agentops.")},
        redaction,
        counts,
    )
    payloads = {
        "input_enc": event.input,
        "output_enc": event.output if finished else None,
        "error_message_enc": event.error.message if finished and event.error else None,
        "stack_trace_enc": event.error.stack if finished and event.error else None,
    }
    cleaned = {
        column: service.clean(value, redaction, counts)
        for column, value in payloads.items()
        if value is not None
    }
    markers: dict[str, Any] = {"agentops.redactions": counts} if counts else {}
    if event.phase == "end" and event.start_time is None:
        markers[START_MISSING] = True
    # Capped in jsonb's own text, the unit the merge below measures, leaving room for the markers.
    room = MAX_FIELD_BYTES - len(json.dumps(markers, separators=JSONB_SPACING))
    kept = cast(dict[str, Any], truncate_json(attributes, room, JSONB_SPACING)[0])
    attributes = {**kept, **markers}
    llm = event.kind == "llm_call"
    provider, model = _provider_and_model(attributes) if llm else (None, None)
    usage = event.usage if finished else None
    cost = None if usage is None else usage.cost_usd
    cost_source, price_id = None, None
    ended = event.ended
    if llm and finished:
        computed = await _stored_cost(
            batch, execution, event, provider=provider, model=model, usage=usage
        )
        if computed is not None:
            (cost, price_id), cost_source = computed, "computed"
        else:
            cost_source = "unknown_model" if cost is None else "client_reported"

    statement = insert(spans).values(
        id=uuid7(),
        tenant_id=batch.principal.tenant_id,
        execution_id=execution.id,
        span_id=event.span_id,
        parent_span_id=event.parent_span_id,
        kind=event.kind,
        name=event.name,
        status=event.status if finished else "unset",
        started_at=event.started,
        ended_at=ended,
        duration_ms=None
        if ended is None
        else service.duration_ms(
            literal(event.started, spans.c.started_at.type), literal(ended, spans.c.ended_at.type)
        ),
        attempt=event.attempt or 1,
        attributes=attributes,
        provider=provider,
        model=model,
        input_tokens=None if usage is None else usage.input_tokens,
        output_tokens=None if usage is None else usage.output_tokens,
        cost_usd=cost,
        price_id=price_id,
        cost_source=cost_source,
        error_type=event.error.type if finished and event.error else None,
        created_at=batch.ctx.now,
    )
    new, old = statement.excluded, spans.c
    started = func.least(old.started_at, new.started_at)
    ended_at = func.coalesce(old.ended_at, new.ended_at)
    jsonb = old.attributes.type

    def settle(value: Any) -> Any:
        # The marker only comes from an insert; a known start removes the one an end only left.
        without = value.op("-", return_type=jsonb)(literal(START_MISSING, Text))
        return case((new.attributes.has_key(START_MISSING), value), else_=without)

    # Existing keys win.
    merged = settle(
        new.attributes.op("-", return_type=jsonb)(literal(START_MISSING, Text)).op(
            "||", return_type=jsonb
        )(old.attributes)
    )
    # Inserts fit in this unit too, so a merge that adds nothing always fits.
    fits = func.octet_length(sql_cast(merged, Text)) <= MAX_FIELD_BYTES
    capped = settle(old.attributes).op("||", return_type=jsonb)(literal({MARKER: True}, jsonb))
    keep = ("parent_span_id", "provider", "model", "input_tokens", "output_tokens", "error_type")
    statement = statement.on_conflict_do_update(
        index_elements=["tenant_id", "execution_id", "span_id"],
        set_={
            **{column: func.coalesce(old[column], new[column]) for column in keep},
            "started_at": started,
            "ended_at": ended_at,
            "duration_ms": service.duration_ms(started, ended_at),
            "status": case((old.status == "unset", new.status), else_=old.status),
            # The column defaults to 1, so a 1 stands for an attempt not yet known.
            "attempt": case((old.attempt == 1, new.attempt), else_=old.attempt),
            "cost_usd": func.coalesce(old.cost_usd, new.cost_usd),
            "cost_source": case(
                (old.cost_usd.is_(None) & new.cost_usd.is_not(None), new.cost_source),
                else_=func.coalesce(old.cost_source, new.cost_source),
            ),
            "price_id": case(
                (old.cost_usd.is_(None) & new.cost_usd.is_not(None), new.price_id),
                else_=old.price_id,
            ),
            "attributes": case((fits, merged), else_=capped),
        },
        # Provider, model and cost_source follow the kind, which the first event fixed.
        where=(old.kind == "llm_call") == (new.kind == "llm_call"),
    )
    row = (
        await batch.session.execute(
            statement.returning(spans.c.id, literal_column("xmax = 0").label("inserted"))
        )
    ).one_or_none()
    if row is None:
        raise KindError()
    if row.inserted:
        count = batch.span_counts.setdefault(execution.id, execution.span_count)
        if count >= MAX_SPANS_PER_EXECUTION:
            raise SpanLimitError()
        batch.span_counts[execution.id] = count + 1
    if cleaned:
        # Sealed after the upsert: blobs are bound to the id of the row that holds them.
        await batch.session.execute(
            update(spans)
            .where(spans.c.id == row.id)
            .values(
                {
                    column: func.coalesce(
                        spans.c[column],
                        batch.cipher.encrypt("spans", column, row.id, value),
                    )
                    for column, value in cleaned.items()
                }
            )
        )
    batch.touched.add(execution.id)


type Parsed = ExecutionItem | SpanItem | CompletionItem | ValidationError


def _parse(raw: Any) -> Parsed:
    try:
        return IngestItem.validate_python(raw)
    except ValidationError as exc:
        return exc


async def _ingest_item(batch: _Batch, item: Parsed) -> None:
    if isinstance(item, ValidationError):
        raise item
    if isinstance(item, ExecutionItem):
        await service.create_in(
            batch.session,
            batch.ctx,
            batch.principal,
            cipher=batch.cipher,
            redaction=batch.redaction,
            body=item,
        )
        return
    execution = await batch.execution(executions.c.trace_id == item.trace_id)
    if isinstance(item, CompletionItem):
        await service.complete_in(
            batch.session,
            batch.ctx.now,
            cipher=batch.cipher,
            redaction=batch.redaction,
            execution=execution,
            body=item,
        )
        batch.touched.add(execution.id)
        return
    await _write_span(batch, execution, item)


def _detail(exc: ValidationError) -> str:
    # The error type, never pydantic's message: some messages quote the input.
    error = exc.errors()[0]
    return f"{'.'.join(str(part) for part in safe_loc(error))}: {error['type']}"


async def _run(
    ctx: RequestContext,
    principal: Principal,
    items: list[Any],
    handle: Handler,
    scope: Any,
    *,
    agent_names: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    tenant_id = principal.tenant_id

    async def run() -> dict[str, Any]:
        rejected = []
        async with ctx.db.tenant_session(tenant_id) as session:
            await service.bound_lock_waits(session)
            if (
                scope is not None
                and await service.lock_execution(session, tenant_id, scope) is None
            ):
                raise NotFoundError()
            batch = _Batch(
                ctx,
                principal,
                session,
                await load_cipher(session, ctx.settings, tenant_id, for_write=True),
                await tenant_redaction(session, tenant_id),
            )
            if agent_names and await session.scalar(
                select(func.count())
                .select_from(agents)
                .where(agents.c.tenant_id == tenant_id, agents.c.name.in_(agent_names))
            ) != len(agent_names):
                # Taken before any execution row lock, so batches never cross on it.
                await lock_agent_creation(session, tenant_id)
            for index, raw in enumerate(items):
                try:
                    async with session.begin_nested():
                        await handle(batch, raw)
                except ValidationError as exc:
                    rejected.append({"index": index, "code": "validation", "detail": _detail(exc)})
                except AppError as exc:
                    code = service.reject_code(exc)
                    rejected.append(
                        {"index": index, "code": code, "detail": exc.detail or exc.title}
                    )
            for execution_id in sorted(batch.touched):
                await service.recompute(session, tenant_id, execution_id, ctx.now)
            await session.commit()
        return {"accepted": len(items) - len(rejected), "rejected": rejected}

    return await service.retry_deadlocks(run)


async def ingest(ctx: RequestContext, principal: Principal, items: list[Any]) -> dict[str, Any]:
    parsed = [_parse(raw) for raw in items]
    names = frozenset(
        item.agent_name
        for item in parsed
        if isinstance(item, ExecutionItem) and item.agent_name is not None
    )
    return await _run(ctx, principal, parsed, _ingest_item, None, agent_names=names)


async def add_events(
    ctx: RequestContext, principal: Principal, execution_id: UUID, items: list[Any]
) -> dict[str, Any]:
    by_id = executions.c.id == execution_id

    async def handle(batch: _Batch, raw: Any) -> None:
        event = SpanEvent.model_validate(raw)
        execution = await batch.execution(by_id)
        if event.trace_id not in {None, execution.trace_id}:
            raise ValidationFailedError("trace_id does not match the execution")
        await _write_span(batch, execution, event)

    return await _run(ctx, principal, items, handle, by_id)
