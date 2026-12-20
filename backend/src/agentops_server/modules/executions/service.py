"""Executions of the caller's tenant, through the RLS bound app role.

Every payload is validated, redacted, truncated, then encrypted before it is written.
"""

import base64
import binascii
import json
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Integer,
    Row,
    Uuid,
    and_,
    case,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from agentops_server.core.ids import uuid7
from agentops_server.core.pagination import decode_cursor, encode_cursor, split_page
from agentops_server.db.tables import agents, executions, spans
from agentops_server.modules.agents.service import (
    check_agent_limit,
    lock_agent_creation,
    tenant_redaction,
)
from agentops_server.modules.context import RequestContext
from agentops_server.modules.executions.schemas import COST_SCALE, Completion, ExecutionCreate
from agentops_server.security.audit import AuditAction
from agentops_server.security.data_keys import TenantCipher, load_cipher
from agentops_server.security.principal import Principal
from agentops_server.security.redaction import RedactionConfig, redact, truncate_json
from agentops_server.security.redaction.truncate import COMPACT, JSONB_SPACING

type Locked = Row[*tuple[Any, ...]]

OPEN: Final = ("PENDING", "RUNNING")
INT_MAX: Final = 2**31 - 1
MAX_COST: Final = Decimal("99999999.999999")
DEADLOCK_DETECTED: Final = "40P01"
DEADLOCK_ATTEMPTS: Final = 3
LOCK_NOT_AVAILABLE: Final = "55P03"
LOCK_TIMEOUT = "5s"
MAX_TREE_DEPTH: Final = 64

SUMMARY: Final = (
    executions.c.id,
    executions.c.agent_id,
    executions.c.workflow_id,
    executions.c.trace_id,
    executions.c.origin,
    executions.c.name,
    executions.c.status,
    executions.c.metadata,
    executions.c.started_at,
    executions.c.ended_at,
    executions.c.last_event_at,
    executions.c.duration_ms,
    executions.c.input_tokens,
    executions.c.output_tokens,
    executions.c.total_tokens,
    executions.c.cost_usd,
    executions.c.cost_complete,
    executions.c.span_count,
    executions.c.error_type,
    executions.c.created_at,
)
_TREE_COLUMNS: Final = (
    spans.c.id,
    spans.c.span_id,
    spans.c.parent_span_id,
    spans.c.kind,
    spans.c.name,
    spans.c.status,
    spans.c.started_at,
    spans.c.ended_at,
    spans.c.duration_ms,
    spans.c.attempt,
    spans.c.provider,
    spans.c.model,
    spans.c.input_tokens,
    spans.c.output_tokens,
    spans.c.cost_usd,
    spans.c.cost_source,
    spans.c.error_type,
)
_SPAN_COLUMNS: Final = (
    *_TREE_COLUMNS,
    spans.c.attributes,
    spans.c.input_enc,
    spans.c.output_enc,
    spans.c.error_message_enc,
    spans.c.stack_trace_enc,
)
_SPAN_PAYLOADS: Final = {
    "input_enc": "input",
    "output_enc": "output",
    "error_message_enc": "error_message",
    "stack_trace_enc": "stack_trace",
}


class AgentInactiveError(ConflictError):
    code, title = "agent_inactive", "The agent is inactive"


class AlreadyTerminalError(ConflictError):
    code, title = "already_terminal", "The execution already ended with another status"


class CountedInQuotaError(ConflictError):
    code, title = "counted_in_quota", "The run counts toward today's runtime quotas"


class UnknownExecutionError(NotFoundError):
    code, title = "unknown_execution", "No execution has this trace_id"


class OriginError(ValidationFailedError):
    title = "Only sdk executions accept events through the API"


def clean(
    value: object,
    redaction: RedactionConfig,
    counts: dict[str, int] | None = None,
    separators: tuple[str, str] = COMPACT,
) -> Any:
    """Redacts the full value first, so a secret cut in half by truncation cannot survive."""
    result = redact(value, redaction)
    try:
        json.dumps(result.value, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        raise ValidationFailedError("payloads must be JSON without NaN or surrogates") from None
    for name, count in result.counts.items():
        if counts is not None:
            counts[name] = counts.get(name, 0) + count
    return truncate_json(result.value, separators=separators)[0]


def object_keys(value: object) -> list[str]:
    """Every object key, those of JSON held in strings included: redaction never scans keys."""
    found: list[str] = []
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str) and current.lstrip().startswith(("{", "[")):
            try:
                current = json.loads(current)
            except (ValueError, RecursionError):
                continue
        if isinstance(current, dict):
            found.extend(str(key) for key in current)
            stack.extend([*map(str, current), *current.values()])
        elif isinstance(current, list):
            stack.extend(current)
    return found


def require_plain(redaction: RedactionConfig, *texts: str | None) -> None:
    """Names, error types and keys are stored as plaintext, so a secret in one is refused."""
    plain = [text for text in texts if text is not None]
    if redact([*plain, *object_keys(plain)], redaction).counts:
        raise ValidationFailedError("names, error types and keys must not contain secrets")


def clean_object(
    value: dict[str, Any], redaction: RedactionConfig, counts: dict[str, int] | None = None
) -> dict[str, Any]:
    """metadata and attributes stay queryable plaintext jsonb, which refuses NUL."""
    require_plain(redaction, *object_keys(value))
    cleaned = cast(dict[str, Any], clean(value, redaction, counts, JSONB_SPACING))
    if _has_nul(cleaned):
        raise ValidationFailedError("metadata and attributes must not contain NUL")
    return cleaned


def _has_nul(value: Any) -> bool:
    """Escaped backslash pairs go first, so a literal backslash u0000 is not taken for NUL."""
    return "\\u0000" in json.dumps(value).replace("\\\\", "")


def seal(cipher: TenantCipher, table: str, column: str, row_id: UUID, value: Any) -> bytes | None:
    return None if value is None else cipher.encrypt(table, column, row_id, value)


def _open(cipher: TenantCipher, table: str, column: str, row_id: UUID, blob: bytes | None) -> Any:
    return None if blob is None else cipher.decrypt(table, column, row_id, blob)


def duration_ms(start: ColumnElement[Any], end: ColumnElement[Any]) -> ColumnElement[int]:
    ms = func.floor(func.extract("epoch", end - start) * 1000)
    return sql_cast(func.least(func.greatest(ms, 0), INT_MAX), Integer)


def require_sdk(execution: Locked) -> None:
    if execution.origin != "sdk":
        raise OriginError()


async def lock_execution(
    session: AsyncSession, tenant_id: UUID, condition: ColumnElement[bool]
) -> Locked | None:
    """The row lock serialises writers, so each recomputes totals over committed spans."""
    return (
        await session.execute(
            select(
                executions.c.id,
                executions.c.trace_id,
                executions.c.status,
                executions.c.origin,
                executions.c.span_count,
            )
            .where(executions.c.tenant_id == tenant_id, condition)
            .with_for_update(key_share=True)
        )
    ).one_or_none()


async def bound_lock_waits(session: AsyncSession) -> None:
    """Below the role's statement_timeout, so a writer queued on a busy row gets a 503."""
    await session.execute(select(func.set_config("lock_timeout", LOCK_TIMEOUT, True)))


async def retry_deadlocks[T](run: Callable[[], Awaitable[T]]) -> T:
    """Writers meet traces, agent names and rows in item order, so two can cross; Postgres
    aborts one of them, which then reruns from scratch. A lock wait past LOCK_TIMEOUT
    answers 503 with Retry-After, which the SDK retries with backoff."""
    for attempt in range(DEADLOCK_ATTEMPTS):
        try:
            return await run()
        except DBAPIError as exc:
            state = getattr(exc.orig, "sqlstate", None)
            if state == LOCK_NOT_AVAILABLE:
                raise ServiceUnavailableError(headers={"Retry-After": "1"}) from None
            if state != DEADLOCK_DETECTED or attempt == DEADLOCK_ATTEMPTS - 1:
                raise
    raise AssertionError("unreachable")


async def _summary(
    session: AsyncSession, tenant_id: UUID, condition: ColumnElement[bool]
) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(*SUMMARY).where(executions.c.tenant_id == tenant_id, condition)
        )
    ).one_or_none()
    return None if row is None else dict(row._mapping)


async def _agent(
    session: AsyncSession, ctx: RequestContext, principal: Principal, body: ExecutionCreate
) -> tuple[UUID, str]:
    tenant_id = principal.tenant_id
    if body.agent_id is not None:
        query = select(agents.c.id, agents.c.status).where(agents.c.id == body.agent_id)
    else:
        query = select(agents.c.id, agents.c.status).where(agents.c.name == body.agent_name)
    query = query.where(agents.c.tenant_id == tenant_id)
    row = (await session.execute(query)).one_or_none()
    if row is not None:
        return row.id, row.status
    if body.agent_id is not None:
        raise NotFoundError("unknown agent")
    await lock_agent_creation(session, tenant_id)
    agent_id = uuid7()
    created = await session.scalar(
        insert(agents)
        .values(
            id=agent_id,
            tenant_id=tenant_id,
            name=body.agent_name,
            source="sdk",
            status="active",
            config={},
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "name"])
        .returning(agents.c.id)
    )
    if created is None:
        # A concurrent request registered the same name first.
        row = (await session.execute(query)).one()
        return row.id, row.status
    await check_agent_limit(session, tenant_id)
    await ctx.audit(
        session,
        AuditAction.AGENT_CREATED,
        tenant_id=tenant_id,
        actor_user_id=principal.user_id if principal.kind == "user" else None,
        actor_api_key_id=principal.api_key_id,
        target_type="agent",
        target_id=agent_id,
        details={"name": body.agent_name, "source": "sdk"},
    )
    return agent_id, "active"


async def create_in(
    session: AsyncSession,
    ctx: RequestContext,
    principal: Principal,
    *,
    cipher: TenantCipher,
    redaction: RedactionConfig,
    body: ExecutionCreate,
) -> tuple[dict[str, Any], bool]:
    """The execution for body.trace_id and whether this call created it."""
    require_plain(redaction, body.name, body.agent_name)
    trace_id = body.trace_id or os.urandom(16).hex()
    by_trace = executions.c.trace_id == trace_id
    existing = await _summary(session, principal.tenant_id, by_trace)
    if existing is not None:
        return existing, False
    agent_id, status = await _agent(session, ctx, principal, body)
    if status != "active":
        raise AgentInactiveError()
    execution_id = uuid7()
    row = (
        await session.execute(
            insert(executions)
            .values(
                id=execution_id,
                tenant_id=principal.tenant_id,
                agent_id=agent_id,
                trace_id=trace_id,
                origin="sdk",
                name=body.name,
                status="RUNNING",
                input_enc=seal(
                    cipher,
                    "executions",
                    "input_enc",
                    execution_id,
                    None if body.input is None else clean(body.input, redaction),
                ),
                metadata=clean_object(body.metadata, redaction),
                started_at=body.started_at or ctx.now,
                last_event_at=ctx.now,
                cost_usd=0,
                created_at=ctx.now,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "trace_id"])
            .returning(*SUMMARY)
        )
    ).one_or_none()
    if row is None:
        # A concurrent request created the same trace first.
        return cast(dict[str, Any], await _summary(session, principal.tenant_id, by_trace)), False
    return dict(row._mapping), True


async def complete_in(
    session: AsyncSession,
    now: Any,
    *,
    cipher: TenantCipher,
    redaction: RedactionConfig,
    execution: Locked,
    body: Completion,
) -> None:
    """Ends an open execution; the same terminal status again is a no op."""
    require_sdk(execution)
    require_plain(redaction, None if body.error is None else body.error.type)
    if execution.status not in OPEN:
        if execution.status != body.status:
            raise AlreadyTerminalError()
        return
    error, ended = body.error, body.ended_at or now
    message = None if error is None or error.message is None else clean(error.message, redaction)
    output = None if body.output is None else clean(body.output, redaction)
    await session.execute(
        update(executions)
        .where(executions.c.id == execution.id, executions.c.status.in_(OPEN))
        .values(
            status=body.status,
            ended_at=ended,
            duration_ms=duration_ms(executions.c.started_at, literal(ended, DateTime(True))),
            output_enc=seal(cipher, "executions", "output_enc", execution.id, output),
            error_type=None if error is None else error.type,
            error_message_enc=seal(
                cipher, "executions", "error_message_enc", execution.id, message
            ),
        )
    )


async def recompute(session: AsyncSession, tenant_id: UUID, execution_id: UUID, now: Any) -> None:
    """Totals from the spans, never incremented: tokens and cost count llm_call spans only."""
    llm = spans.c.kind == "llm_call"
    agg = (
        select(
            func.coalesce(func.sum(spans.c.input_tokens).filter(llm), 0).label("input"),
            func.coalesce(func.sum(spans.c.output_tokens).filter(llm), 0).label("output"),
            func.sum(spans.c.cost_usd).filter(llm).label("known"),
            func.coalesce(func.bool_and(spans.c.cost_usd.is_not(None)).filter(llm), True).label(
                "complete"
            ),
            func.count().label("count"),
            literal(execution_id, Uuid).label("execution_id"),
        )
        .where(spans.c.tenant_id == tenant_id, spans.c.execution_id == execution_id)
        .subquery()
    )
    # LEAST would turn an unknown (NULL) cost into the cap.
    known = case((agg.c.known > MAX_COST, MAX_COST), else_=agg.c.known)
    await session.execute(
        update(executions)
        .where(executions.c.tenant_id == tenant_id, executions.c.id == agg.c.execution_id)
        .values(
            input_tokens=func.least(agg.c.input, INT_MAX),
            output_tokens=func.least(agg.c.output, INT_MAX),
            total_tokens=func.least(agg.c.input + agg.c.output, INT_MAX),
            cost_usd=case((agg.c.complete, func.coalesce(known, 0)), else_=known),
            cost_complete=agg.c.complete,
            span_count=agg.c.count,
            last_event_at=now,
        )
    )


async def create(
    ctx: RequestContext, principal: Principal, body: ExecutionCreate
) -> tuple[dict[str, Any], bool]:
    async def run() -> tuple[dict[str, Any], bool]:
        async with ctx.db.tenant_session(principal.tenant_id) as session:
            await bound_lock_waits(session)
            cipher = await load_cipher(session, ctx.settings, principal.tenant_id, for_write=True)
            redaction = await tenant_redaction(session, principal.tenant_id)
            result = await create_in(
                session, ctx, principal, cipher=cipher, redaction=redaction, body=body
            )
            await session.commit()
        return result

    return await retry_deadlocks(run)


async def complete(
    ctx: RequestContext, principal: Principal, execution_id: UUID, body: Completion
) -> dict[str, Any]:
    tenant_id = principal.tenant_id

    async def run() -> dict[str, Any]:
        async with ctx.db.tenant_session(tenant_id) as session:
            await bound_lock_waits(session)
            by_id = executions.c.id == execution_id
            execution = await lock_execution(session, tenant_id, by_id)
            if execution is None:
                raise NotFoundError()
            cipher = await load_cipher(session, ctx.settings, tenant_id, for_write=True)
            redaction = await tenant_redaction(session, tenant_id)
            await complete_in(
                session, ctx.now, cipher=cipher, redaction=redaction, execution=execution, body=body
            )
            await recompute(session, tenant_id, execution_id, ctx.now)
            item = await _summary(session, tenant_id, by_id)
            await session.commit()
        return cast(dict[str, Any], item)

    return await retry_deadlocks(run)


async def cancel(ctx: RequestContext, principal: Principal, execution_id: UUID) -> dict[str, Any]:
    by_id = executions.c.id == execution_id
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        row = (
            await session.execute(
                update(executions)
                .where(executions.c.tenant_id == principal.tenant_id, by_id)
                .where(executions.c.status.in_(OPEN))
                .values(
                    status="CANCELLED",
                    ended_at=ctx.now,
                    duration_ms=duration_ms(
                        executions.c.started_at, literal(ctx.now, DateTime(True))
                    ),
                )
                .returning(*SUMMARY)
            )
        ).one_or_none()
        if row is None:
            current = await _summary(session, principal.tenant_id, by_id)
            if current is None:
                raise NotFoundError()
            if current["status"] != "CANCELLED":
                raise AlreadyTerminalError()
            return current
        await session.commit()
    return dict(row._mapping)


async def delete_execution(ctx: RequestContext, principal: Principal, execution_id: UUID) -> None:
    c = executions.c
    by_id = and_(c.tenant_id == principal.tenant_id, c.id == execution_id)
    # Same window as runtime quotas.usage: admins cannot lower the spend an owner capped.
    today = datetime.combine(ctx.now.astimezone(UTC).date(), time(), UTC)
    counted = and_(c.origin == "runtime", or_(c.status.in_(OPEN), c.ended_at >= today))
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        trace_id = await session.scalar(
            delete(executions).where(by_id, ~counted).returning(c.trace_id)
        )
        if trace_id is None:
            if await session.scalar(select(c.id).where(by_id)) is not None:
                raise CountedInQuotaError()
            raise NotFoundError()
        await ctx.audit(
            session,
            AuditAction.EXECUTION_DELETED,
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="execution",
            target_id=execution_id,
            details={"trace_id": trace_id},
        )
        await session.commit()


def _encode_sort_cursor(value: object, row_id: UUID) -> str:
    raw = json.dumps([None if value is None else str(value), str(row_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_sort_cursor(cursor: str, sort: str) -> tuple[int | Decimal | None, UUID]:
    invalid = ValidationFailedError("invalid cursor")
    try:
        values: Any = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if not isinstance(values, list) or len(values) != 2 or not isinstance(values[1], str):
            raise invalid
        raw, row_id = values[0], UUID(values[1])
        if raw is None:
            return None, row_id
        if not isinstance(raw, str):
            raise invalid
        # Outside the column's range or scale the value cannot bind to the query.
        if sort == "duration_ms":
            value: int | Decimal = int(raw)
            bound = 0 <= value <= INT_MAX
        else:
            exact = Decimal(raw)
            # Quantized, so a zero with a huge exponent binds as 0.
            value = exact.quantize(COST_SCALE) if 0 <= exact <= MAX_COST else exact
            bound = 0 <= exact <= MAX_COST and value == exact
        if not bound:
            raise invalid
    except (binascii.Error, ValueError, TypeError, UnicodeError, InvalidOperation):
        raise invalid from None
    return value, row_id


def _json_object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ValidationFailedError("metadata must be a JSON object")
    try:
        storable = not _has_nul(value)
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    except ValueError:
        storable = False
    if not storable:
        raise ValidationFailedError("metadata must be JSON without NUL, NaN or surrogates")
    return value


def scope_filters(principal: Principal, query: Any) -> list[ColumnElement[bool]]:
    """Tenant, agent_id, status, origin and the created_at window, shared with analytics."""
    c = executions.c
    conditions: list[ColumnElement[bool]] = [c.tenant_id == principal.tenant_id]
    for column in ("agent_id", "status", "origin"):
        if (value := getattr(query, column)) is not None:
            conditions.append(c[column] == value)
    if query.from_ is not None:
        conditions.append(c.created_at >= query.from_)
    if query.to is not None:
        conditions.append(c.created_at < query.to)
    return conditions


def llm_filter(query: Any) -> list[ColumnElement[bool]]:
    """At the execution level, provider and model mean a matching llm_call span exists."""
    if query.provider is None and query.model is None:
        return []
    c = executions.c
    llm = [spans.c.tenant_id == c.tenant_id, spans.c.execution_id == c.id]
    llm.append(spans.c.kind == "llm_call")
    for column in ("provider", "model"):
        if (value := getattr(query, column)) is not None:
            llm.append(spans.c[column] == value)
    return [exists().where(*llm)]


def _filters(principal: Principal, query: Any) -> list[ColumnElement[bool]]:
    c = executions.c
    conditions = scope_filters(principal, query) + llm_filter(query)
    if query.has_error is not None:
        conditions.append((c.status == "FAILED") if query.has_error else (c.status != "FAILED"))
    if query.min_duration_ms is not None:
        conditions.append(c.duration_ms >= query.min_duration_ms)
    if query.metadata is not None:
        conditions.append(c.metadata.contains(_json_object(query.metadata)))
    if query.q is not None:
        # autoescape makes %, _ and the escape character literal.
        conditions.append(c.name.startswith(query.q, autoescape=True))
    return conditions


async def list_executions(
    ctx: RequestContext, principal: Principal, query: Any
) -> tuple[list[dict[str, Any]], str | None]:
    """query is the router's ExecutionQuery; items never carry payloads."""
    statement = select(*SUMMARY).where(*_filters(principal, query)).limit(query.limit + 1)
    c = executions.c
    if query.sort == "created_at":
        statement = statement.order_by(c.created_at.desc(), c.id.desc())
        if query.cursor is not None:
            statement = statement.where(tuple_(c.created_at, c.id) < decode_cursor(query.cursor))
    else:
        column = c[query.sort]
        statement = statement.order_by(column.desc().nulls_last(), c.id.desc())
        if query.cursor is not None:
            value, row_id = _decode_sort_cursor(query.cursor, query.sort)
            if value is None:
                statement = statement.where(column.is_(None), c.id < row_id)
            else:
                statement = statement.where(
                    or_(column < value, and_(column == value, c.id < row_id), column.is_(None))
                )
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(statement)).all()
    if query.sort == "created_at":
        return split_page(rows, query.limit)
    items = [dict(row._mapping) for row in rows[: query.limit]]
    if len(rows) <= query.limit:
        return items, None
    return items, _encode_sort_cursor(items[-1][query.sort], items[-1]["id"])


async def get(ctx: RequestContext, principal: Principal, execution_id: UUID) -> dict[str, Any]:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        row = (
            await session.execute(
                select(
                    *SUMMARY,
                    executions.c.input_enc,
                    executions.c.output_enc,
                    executions.c.error_message_enc,
                ).where(executions.c.tenant_id == tenant_id, executions.c.id == execution_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError()
        cipher = await load_cipher(session, ctx.settings, tenant_id, for_write=False)
    item = dict(row._mapping)
    for column in ("input_enc", "output_enc", "error_message_enc"):
        item[column.removesuffix("_enc")] = _open(
            cipher, "executions", column, execution_id, item.pop(column)
        )
    return item


async def _require_execution(
    session: AsyncSession, tenant_id: UUID, execution_id: UUID
) -> Row[*tuple[Any, ...]]:
    execution = (
        await session.execute(
            select(executions.c.id, executions.c.trace_id, executions.c.status).where(
                executions.c.tenant_id == tenant_id, executions.c.id == execution_id
            )
        )
    ).one_or_none()
    if execution is None:
        raise NotFoundError()
    return execution


async def events(
    ctx: RequestContext, principal: Principal, execution_id: UUID, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """One page of decrypted spans by start time: a page bounds the payloads held in memory."""
    tenant_id = principal.tenant_id
    statement = (
        select(*_SPAN_COLUMNS)
        .where(spans.c.tenant_id == tenant_id, spans.c.execution_id == execution_id)
        .order_by(spans.c.started_at, spans.c.id)
        .limit(limit + 1)
    )
    if cursor is not None:
        statement = statement.where(tuple_(spans.c.started_at, spans.c.id) > decode_cursor(cursor))
    async with ctx.db.tenant_session(tenant_id) as session:
        await _require_execution(session, tenant_id, execution_id)
        rows = (await session.execute(statement)).all()
        cipher = await load_cipher(session, ctx.settings, tenant_id, for_write=False)
    items = []
    for row in rows[:limit]:
        item = dict(row._mapping)
        row_id = item.pop("id")
        for column, key in _SPAN_PAYLOADS.items():
            item[key] = _open(cipher, "spans", column, row_id, item.pop(column))
        items.append(item)
    if len(rows) <= limit:
        return items, None
    last: datetime = rows[limit - 1].started_at
    return items, encode_cursor(last, rows[limit - 1].id)


async def tree_spans(
    ctx: RequestContext, principal: Principal, execution_id: UUID
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The execution's id, trace_id and status, and its spans by start time without payloads
    or attributes, so the whole tree stays small; /events serves those."""
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        execution = await _require_execution(session, tenant_id, execution_id)
        rows = (
            await session.execute(
                select(*_TREE_COLUMNS)
                .where(spans.c.tenant_id == tenant_id, spans.c.execution_id == execution_id)
                .order_by(spans.c.started_at, spans.c.id)
            )
        ).all()
    items = [dict(row._mapping) for row in rows]
    for item in items:
        del item["id"]
    return dict(execution._mapping), items


def span_tree(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Spans without a known parent attach to the execution, a parent cycle is cut at its
    earliest span, and spans below MAX_TREE_DEPTH become siblings of their parent."""
    by_id = {item["span_id"]: item for item in items}
    children: dict[str, list[dict[str, Any]]] = {}
    roots = []
    for item in items:
        item["children"] = []
        parent = item["parent_span_id"]
        if parent in by_id and parent != item["span_id"]:
            children.setdefault(parent, []).append(item)
        else:
            roots.append(item)
    placed: set[str] = set()
    tree: list[dict[str, Any]] = []
    for node in roots + items:
        if node["span_id"] in placed:
            continue
        placed.add(node["span_id"])
        tree.append(node)
        # Iterative with a depth cap: response encoding recurses once per level.
        stack = [(node, 0, tree)]
        while stack:
            current, depth, siblings = stack.pop()
            nested = depth < MAX_TREE_DEPTH
            target = current["children"] if nested else siblings
            for child in children.get(current["span_id"], []):
                if child["span_id"] not in placed:
                    placed.add(child["span_id"])
                    target.append(child)
                    stack.append((child, depth + 1 if nested else depth, target))
    return tree


def kind_totals(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    totals: dict[str, dict[str, Any]] = {}
    for item in items:
        total = totals.setdefault(
            item["kind"],
            {"count": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": Decimal(0)},
        )
        total["count"] += 1
        for key in ("input_tokens", "output_tokens", "cost_usd"):
            total[key] += item[key] or 0
    return totals


def reject_code(exc: AppError) -> str:
    codes = {"unknown_execution", "agent_inactive", "already_terminal", "too_large", "agent_limit"}
    return exc.code if exc.code in codes else "validation"
