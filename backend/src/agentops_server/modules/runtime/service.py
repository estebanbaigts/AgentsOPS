"""Workflow versions and runs of the caller's tenant, through the RLS bound app role."""

import os
from collections.abc import Iterator
from datetime import timedelta
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy import Text, cast, func, insert, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import (
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from agentops_server.core.ids import uuid7
from agentops_server.core.pagination import decode_cursor, split_page
from agentops_server.db.tables import agents, executions, tenants, workflows
from agentops_server.modules.agents.service import tenant_redaction
from agentops_server.modules.context import RequestContext
from agentops_server.modules.executions.service import SUMMARY, clean, object_keys, seal
from agentops_server.modules.llm.errors import ProviderNotAllowed
from agentops_server.modules.llm.registry import OPENAI_ALLOWLIST_NAME
from agentops_server.modules.runtime.definition import (
    MAX_DEFINITION_BYTES,
    LLMStep,
    WorkflowDefinition,
    check_input,
    stored,
)
from agentops_server.modules.runtime.queue import enqueue, get_producer
from agentops_server.modules.runtime.quotas import QuotaExceededError, Quotas, exhausted, usage
from agentops_server.security.audit import AuditAction
from agentops_server.security.data_keys import load_cipher
from agentops_server.security.principal import Principal
from agentops_server.security.redaction import MARKER, MAX_FIELD_BYTES, redact

MAX_WORKFLOWS_PER_TENANT: Final = 10000

logger = structlog.get_logger(__name__)

_SUMMARY = (
    workflows.c.id,
    workflows.c.agent_id,
    workflows.c.name,
    workflows.c.version,
    workflows.c.created_by,
    workflows.c.created_at,
)


class WorkflowLimitError(ConflictError):
    code, title = (
        "workflow_limit",
        f"A tenant may hold at most {MAX_WORKFLOWS_PER_TENANT} workflow versions",
    )


class DefinitionSecretError(ValidationFailedError):
    code, title = "definition_secret", "Workflow definition must not contain secrets"


class RuntimeUnavailableError(ServiceUnavailableError):
    code, title = "runtime_unavailable", "Workflow runs need a broker, which is not configured"


def _strings(value: object, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, child in value.items():
            # A key is client text too; report it by its parent so the error never echoes it.
            yield path or "definition", key
            yield from _strings(child, f"{path}.{key}" if path else key)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _strings(child, f"{path}[{index}]")


async def _require_agent(session: AsyncSession, principal: Principal, agent_id: UUID) -> None:
    found = await session.scalar(
        select(agents.c.id).where(
            agents.c.id == agent_id, agents.c.tenant_id == principal.tenant_id
        )
    )
    if found is None:
        raise NotFoundError()


async def _check_definition(
    ctx: RequestContext, session: AsyncSession, tenant_id: UUID, definition: WorkflowDefinition
) -> dict[str, Any]:
    """Providers the tenant allows, no secret anywhere, and a size the table accepts."""
    allowed = await session.scalar(
        select(tenants.c.allowed_providers).where(tenants.c.id == tenant_id)
    )
    for step in definition.steps:
        if not isinstance(step, LLMStep):
            continue
        # The allowlist names the OpenAI compatible provider openai, as registry.resolve does.
        compat = step.provider == ctx.settings.openai_compat_system
        if (OPENAI_ALLOWLIST_NAME if compat else step.provider) not in (allowed or ()):
            raise ProviderNotAllowed(f"step {step.id} uses a provider the tenant does not allow")
    value = stored(definition)
    redaction = await tenant_redaction(session, tenant_id)
    for path, text in _strings(value, ""):
        # Keys of JSON held in the text are scanned too, as ingestion does.
        if redact([text, *object_keys(text)], redaction).counts:
            raise DefinitionSecretError(f"{path} contains a secret")
    # jsonb rewrites numbers such as 1e-300 at length, so measure the text it stores.
    size = await session.scalar(select(func.octet_length(cast(cast(value, JSONB), Text))))
    if size is None or size > MAX_DEFINITION_BYTES:
        raise ValidationFailedError(f"definition must be at most {MAX_DEFINITION_BYTES} bytes")
    return value


async def lock_workflow_creation(session: AsyncSession, tenant_id: UUID) -> None:
    """Held until commit, so concurrent creates see each other's versions and count."""
    key = func.hashtextextended(f"workflows:{tenant_id}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def lock_run_creation(session: AsyncSession, tenant_id: UUID) -> None:
    """Held until commit, so concurrent runs see each other in the concurrency count."""
    key = func.hashtextextended(f"runs:{tenant_id}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def start_run(
    ctx: RequestContext,
    principal: Principal,
    workflow_id: UUID,
    run_input: dict[str, Any],
    state: Any,
) -> dict[str, Any]:
    """A PENDING runtime execution, committed, then enqueued; state is app.state."""
    if ctx.settings.celery_broker_url is None:
        raise RuntimeUnavailableError()
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        row = (
            await session.execute(
                select(
                    workflows.c.agent_id,
                    workflows.c.name,
                    workflows.c.version,
                    workflows.c.definition,
                ).where(workflows.c.id == workflow_id, workflows.c.tenant_id == tenant_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError()
        definition = WorkflowDefinition.model_validate(row.definition)
        check_input(definition.input_schema, run_input)
        cleaned = clean(run_input, await tenant_redaction(session, tenant_id))
        if MARKER in cleaned:
            # A cut input would reach the steps changed, so it is refused instead.
            raise ValidationFailedError(f"input must be at most {MAX_FIELD_BYTES} bytes as JSON")
        cipher = await load_cipher(session, ctx.settings, tenant_id, for_write=True)
        await lock_run_creation(session, tenant_id)
        quotas = Quotas.of(
            await session.scalar(select(tenants.c.quotas).where(tenants.c.id == tenant_id))
        )
        refused = exhausted(quotas, await usage(session, tenant_id, ctx.now), starting=True)
        if refused is not None:
            raise QuotaExceededError(refused)
        execution_id = uuid7()
        item = (
            await session.execute(
                insert(executions)
                .values(
                    id=execution_id,
                    tenant_id=tenant_id,
                    agent_id=row.agent_id,
                    workflow_id=workflow_id,
                    trace_id=os.urandom(16).hex(),
                    origin="runtime",
                    name=row.name,
                    status="PENDING",
                    input_enc=seal(cipher, "executions", "input_enc", execution_id, cleaned),
                    metadata={"workflow_version": row.version},
                    # Doubles as the last enqueue time, which the pending reaper reads.
                    last_event_at=ctx.now,
                    cost_usd=0,
                    created_at=ctx.now,
                )
                .returning(*SUMMARY)
            )
        ).one()
        await session.commit()
    try:
        producer = get_producer(state, ctx.settings)
        await enqueue(producer, tenant_id, execution_id, definition.deadline_s)
    except Exception as exc:
        # The row is committed: the pending reaper sends it again after 5 minutes.
        logger.warning(
            "runtime_enqueue_failed", execution_id=str(execution_id), error=type(exc).__name__
        )
    return dict(item._mapping)


async def create(
    ctx: RequestContext,
    principal: Principal,
    agent_id: UUID,
    name: str,
    definition: WorkflowDefinition,
) -> dict[str, Any]:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        await _require_agent(session, principal, agent_id)
        value = await _check_definition(ctx, session, tenant_id, definition)
        await lock_workflow_creation(session, tenant_id)
        count = await session.scalar(
            select(func.count()).select_from(workflows).where(workflows.c.tenant_id == tenant_id)
        )
        if count is not None and count >= MAX_WORKFLOWS_PER_TENANT:
            raise WorkflowLimitError()
        latest, newest = (
            await session.execute(
                select(
                    func.max(workflows.c.version).filter(workflows.c.name == name),
                    func.max(workflows.c.created_at),
                ).where(workflows.c.tenant_id == tenant_id, workflows.c.agent_id == agent_id)
            )
        ).one()
        # ctx.now predates the lock, so keep newest first in lock order, which is version order.
        created_at = ctx.now if newest is None else max(ctx.now, newest + timedelta(microseconds=1))
        workflow_id = uuid7()
        item = {
            "id": workflow_id,
            "agent_id": agent_id,
            "name": name,
            "version": (latest or 0) + 1,
            "definition": value,
            "created_by": principal.user_id,
            "created_at": created_at,
        }
        await session.execute(insert(workflows).values(tenant_id=tenant_id, **item))
        await ctx.audit(
            session,
            AuditAction.WORKFLOW_CREATED,
            tenant_id=tenant_id,
            actor_user_id=principal.user_id,
            target_type="workflow",
            target_id=workflow_id,
            details={"agent_id": str(agent_id), "name": name},
        )
        await session.commit()
    return item


async def list_versions(
    ctx: RequestContext,
    principal: Principal,
    agent_id: UUID,
    *,
    limit: int,
    cursor: str | None,
    name: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    query = (
        select(*_SUMMARY)
        .where(workflows.c.tenant_id == principal.tenant_id, workflows.c.agent_id == agent_id)
        .order_by(workflows.c.created_at.desc(), workflows.c.id.desc())
        .limit(limit + 1)
    )
    if name is not None:
        query = query.where(workflows.c.name == name)
    if cursor is not None:
        query = query.where(tuple_(workflows.c.created_at, workflows.c.id) < decode_cursor(cursor))
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        await _require_agent(session, principal, agent_id)
        rows = (await session.execute(query)).all()
    return split_page(rows, limit)


async def get(ctx: RequestContext, principal: Principal, workflow_id: UUID) -> dict[str, Any]:
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        row = (
            await session.execute(
                select(*_SUMMARY, workflows.c.definition).where(
                    workflows.c.id == workflow_id, workflows.c.tenant_id == principal.tenant_id
                )
            )
        ).one_or_none()
    if row is None:
        raise NotFoundError()
    return dict(row._mapping)
