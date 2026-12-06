"""Agents of the caller's tenant, through the RLS bound app role.

Computed statistics (executions, success rate, latency, cost) arrive with the executions table.
"""

import json
import re
from typing import Any, Final
from uuid import UUID

from sqlalchemy import cast, insert, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import ConflictError, NotFoundError, ValidationFailedError
from agentops_server.core.ids import uuid7
from agentops_server.core.pagination import decode_cursor, split_page
from agentops_server.core.text import PRINTABLE
from agentops_server.db.tables import agents, tenants
from agentops_server.modules.context import RequestContext
from agentops_server.security.audit import AuditAction
from agentops_server.security.principal import Principal
from agentops_server.security.redaction import RedactionConfig, redact

MAX_CONFIG_BYTES: Final = 16 * 1024
MAX_CONFIG_DEPTH: Final = 8
MAX_CONFIG_KEY_CHARS: Final = 64
_PRINTABLE = re.compile(PRINTABLE)

_COLUMNS = (
    agents.c.id,
    agents.c.name,
    agents.c.description,
    agents.c.source,
    agents.c.provider,
    agents.c.model,
    agents.c.status,
    agents.c.config,
    agents.c.created_at,
    agents.c.updated_at,
)
_STATUS_ACTIONS: Final = {
    "active": AuditAction.AGENT_ACTIVATED,
    "inactive": AuditAction.AGENT_DEACTIVATED,
}


class AgentNameTakenError(ConflictError):
    code, title = "agent_name_taken", "An agent with this name already exists"


class ConfigUrlError(ValidationFailedError):
    code, title = "config_url", "Agent config must not contain URLs"


class ConfigSecretError(ValidationFailedError):
    code, title = "config_secret", "Agent config must not contain secrets"


def _check_url(text: str) -> None:
    if "://" in text or text.strip().lower().startswith("www."):
        raise ConfigUrlError()


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        # json.loads keeps the last value, so an earlier one would escape the checks.
        raise ValidationFailedError("JSON in config strings must not repeat a key")
    return dict(pairs)


def _embedded_json(text: str) -> object:
    """The container or string a string holds as JSON, which consumers may decode, else None."""
    if not text.lstrip().startswith(("{", "[", '"')):
        return None
    try:
        parsed: object = json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict | list | str) else None


def _check_shape(value: object, depth: int, texts: list[str]) -> None:
    """Checks limits, URLs and NUL (jsonb refuses it) and collects texts the redactor skips.

    The redactor classifies keys by name only and never decodes JSON string literals.
    """
    if isinstance(value, str):
        if "\x00" in value:
            raise ValidationFailedError("config strings must not contain NUL")
        _check_url(value)
        embedded = _embedded_json(value)
        if isinstance(embedded, str):
            texts.append(embedded)
        if embedded is not None:
            # Escaped characters such as \/ hide a URL from the raw text check.
            _check_shape(embedded, depth, texts)
    if not isinstance(value, dict | list):
        return
    if depth > MAX_CONFIG_DEPTH:
        raise ValidationFailedError(f"config nesting depth must be at most {MAX_CONFIG_DEPTH}")
    for key in value if isinstance(value, dict) else ():
        # fullmatch: PRINTABLE's $ would otherwise accept a trailing newline.
        if not 1 <= len(key) <= MAX_CONFIG_KEY_CHARS or not _PRINTABLE.fullmatch(key):
            raise ValidationFailedError("config keys must be 1 to 64 printable characters")
        _check_url(key)
        texts.append(key)
    for child in value.values() if isinstance(value, dict) else value:
        _check_shape(child, depth + 1, texts)


async def _check_config(session: AsyncSession, tenant_id: UUID, config: dict[str, Any]) -> None:
    """Rejects configs that are too large or deep, or that hold URLs or secrets."""
    texts: list[str] = []
    _check_shape(config, 1, texts)
    try:
        size = len(
            json.dumps(config, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        )
    except ValueError:
        raise ValidationFailedError("config must be valid JSON") from None
    if size > MAX_CONFIG_BYTES:
        raise ValidationFailedError(f"config must be at most {MAX_CONFIG_BYTES} bytes")
    settings: dict[str, Any] = (
        await session.scalar(select(tenants.c.redaction_config).where(tenants.c.id == tenant_id))
        or {}
    )
    redaction = RedactionConfig(
        extra_denied_keys=frozenset(settings.get("denied_keys", ())),
        allowed_keys=frozenset(settings.get("allowed_keys", ())),
        redact_emails=settings.get("redact_emails", False),
        redact_phones=settings.get("redact_phones", False),
    )
    if redact(config, redaction).counts or redact(texts, redaction).counts:
        raise ConfigSecretError()


async def create(
    ctx: RequestContext, principal: Principal, fields: dict[str, Any]
) -> dict[str, Any]:
    agent_id = uuid7()
    item = {
        "id": agent_id,
        **fields,
        "source": "ui",
        "status": "active",
        "created_at": ctx.now,
        "updated_at": ctx.now,
    }
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        await _check_config(session, principal.tenant_id, fields["config"])
        try:
            await session.execute(insert(agents).values(tenant_id=principal.tenant_id, **item))
        except IntegrityError:
            raise AgentNameTakenError() from None
        await ctx.audit(
            session,
            AuditAction.AGENT_CREATED,
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="agent",
            target_id=agent_id,
            details={"name": fields["name"]},
        )
        await session.commit()
    return item


async def list_agents(
    ctx: RequestContext,
    principal: Principal,
    *,
    limit: int,
    cursor: str | None,
    filters: dict[str, str | None],
    name_prefix: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    query = (
        select(*_COLUMNS)
        .where(agents.c.tenant_id == principal.tenant_id)
        .where(*(agents.c[column] == value for column, value in filters.items() if value))
        .order_by(agents.c.created_at.desc(), agents.c.id.desc())
        .limit(limit + 1)
    )
    if name_prefix is not None:
        # autoescape makes %, _ and the escape character literal.
        query = query.where(agents.c.name.startswith(name_prefix, autoescape=True))
    if cursor is not None:
        query = query.where(tuple_(agents.c.created_at, agents.c.id) < decode_cursor(cursor))
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(query)).all()
    return split_page(rows, limit)


async def _current(session: AsyncSession, principal: Principal, agent_id: UUID) -> dict[str, Any]:
    row = (
        await session.execute(
            select(*_COLUMNS).where(
                agents.c.id == agent_id, agents.c.tenant_id == principal.tenant_id
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError()
    return dict(row._mapping)


async def get(ctx: RequestContext, principal: Principal, agent_id: UUID) -> dict[str, Any]:
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        return await _current(session, principal, agent_id)


async def patch(
    ctx: RequestContext, principal: Principal, agent_id: UUID, changes: dict[str, Any]
) -> dict[str, Any]:
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        current = await _current(session, principal, agent_id)
        # JSON text keeps true, 1 and 1.0 apart where Python equality does not.
        changed = {
            field: value
            for field, value in changes.items()
            if json.dumps(current[field], sort_keys=True) != json.dumps(value, sort_keys=True)
        }
        if "config" in changed:
            await _check_config(session, principal.tenant_id, changed["config"])
            # jsonb rewrites numbers such as 1e20 and -0.0, so compare the form it stores.
            stored = await session.scalar(select(cast(changed["config"], JSONB)))
            if json.dumps(stored, sort_keys=True) == json.dumps(current["config"], sort_keys=True):
                del changed["config"]
        if not changed:
            return current
        try:
            row = (
                await session.execute(
                    update(agents)
                    .where(agents.c.id == agent_id, agents.c.tenant_id == principal.tenant_id)
                    .values(**changed, updated_at=ctx.now)
                    .returning(*_COLUMNS)
                )
            ).one()
        except IntegrityError:
            raise AgentNameTakenError() from None
        await ctx.audit(
            session,
            AuditAction.AGENT_UPDATED,
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="agent",
            target_id=agent_id,
            details={"fields": sorted(changed)},
        )
        await session.commit()
    return dict(row._mapping)


async def set_status(
    ctx: RequestContext, principal: Principal, agent_id: UUID, status: str
) -> dict[str, Any]:
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        row = (
            await session.execute(
                update(agents)
                .where(
                    agents.c.id == agent_id,
                    agents.c.tenant_id == principal.tenant_id,
                    agents.c.status != status,
                )
                .values(status=status, updated_at=ctx.now)
                .returning(*_COLUMNS)
            )
        ).one_or_none()
        if row is None:
            # Missing (404) or already in that status: idempotent, nothing to audit.
            return await _current(session, principal, agent_id)
        await ctx.audit(
            session,
            _STATUS_ACTIONS[status],
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="agent",
            target_id=agent_id,
        )
        await session.commit()
    return dict(row._mapping)
