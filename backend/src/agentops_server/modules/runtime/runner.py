"""Runs one runtime execution: steps in list order, retries, timeouts, quotas and cancellation.

Pure async with every dependency passed in, so tests drive it without Celery. No database
transaction stays open across a provider or tool call. Log lines carry the execution id and
error class names only, never an input, a prompt, an output or a provider body.
"""

import asyncio
import json
import os
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy import ColumnElement, DateTime, exists, literal, select, update
from sqlalchemy.dialects.postgresql import insert

from agentops_server.core.clock import Clock, utc_now
from agentops_server.core.config import Settings
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.db.tables import executions, spans, tenants, workflows
from agentops_server.modules.agents.service import tenant_redaction
from agentops_server.modules.executions.service import (
    INT_MAX,
    clean,
    duration_ms,
    recompute,
    seal,
)
from agentops_server.modules.llm.errors import LLMError, ProviderNotAllowed, ProviderNotConfigured
from agentops_server.modules.llm.registry import Registry, resolve
from agentops_server.modules.llm.types import LLMProvider, LLMRequest, Message
from agentops_server.modules.pricing import service as pricing
from agentops_server.modules.runtime.definition import (
    BranchStep,
    LLMStep,
    PathTemplate,
    ToolStep,
    WorkflowDefinition,
)
from agentops_server.modules.runtime.quotas import Quotas, exhausted, usage
from agentops_server.modules.runtime.tools import run_tool
from agentops_server.security.data_keys import TenantCipher, load_cipher
from agentops_server.security.redaction import RedactionConfig

type Sleep = Callable[[float], Awaitable[None]]

COMPACT: Final = (",", ":")
# Four inputs at their 16384 limit; a template repeating an earlier output grows exponentially.
MAX_RENDERED_CHARS: Final = 65536
logger = structlog.get_logger(__name__)


class _StoppedError(Exception):
    """The execution left RUNNING (cancelled or reaped): nothing more is written to it."""


class _RunFailedError(Exception):
    def __init__(self, error_type: str, message: str | None = None) -> None:
        super().__init__(error_type)
        self.error_type = error_type
        self.message = message


class _AttemptError(Exception):
    def __init__(self, kind: str, retry_after_s: float | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.retry_after_s = retry_after_s

    @classmethod
    def of(cls, exc: Exception) -> "_AttemptError":
        """A step timeout is the kind timeout; a provider error keeps its kind."""
        if isinstance(exc, LLMError):
            return cls(exc.kind, getattr(exc, "retry_after_s", None))
        return cls("timeout")


def _json_equal(value: object, expected: object) -> bool:
    """JSON equality: true is not 1, and 1 equals 1.0."""
    if isinstance(value, bool) or isinstance(expected, bool):
        return isinstance(value, bool) and isinstance(expected, bool) and value == expected
    numbers = (int, float)
    if isinstance(value, numbers) and isinstance(expected, numbers):
        return value == expected
    return type(value) is type(expected) and value == expected


def _as_text(value: object) -> str:
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, separators=COMPACT)
    )


def _live(tenant_id: UUID) -> ColumnElement[bool]:
    """A deleted tenant's queued or running work stops: no provider call on the server's keys."""
    return exists().where(tenants.c.id == tenant_id, tenants.c.deleted_at.is_(None))


async def _finish(
    db: Database, tenant_id: UUID, execution_id: UUID, now: datetime, **values: Any
) -> str | None:
    """Every terminal write is conditional on RUNNING, so a cancel or a reaper always wins."""
    async with db.tenant_session(tenant_id) as session:
        status: str | None = await session.scalar(
            update(executions)
            .where(
                executions.c.tenant_id == tenant_id,
                executions.c.id == execution_id,
                executions.c.status == "RUNNING",
            )
            .values(
                ended_at=now,
                duration_ms=duration_ms(executions.c.started_at, literal(now, DateTime(True))),
                **values,
            )
            .returning(executions.c.status)
        )
        await session.commit()
    return status


@dataclass
class _Run:
    db: Database
    registry: Registry
    tenant_id: UUID
    execution_id: UUID
    definition: WorkflowDefinition
    inputs: dict[str, Any]
    cipher: TenantCipher
    redaction: RedactionConfig
    sleep: Sleep
    clock: Clock
    outputs: dict[str, Any] = field(default_factory=dict)
    prices: pricing.Prices | None = None
    deadline_at: float = 0.0

    async def execute(self) -> str | None:
        deadline = asyncio.timeout(self.definition.deadline_s)
        self.deadline_at = asyncio.get_running_loop().time() + self.definition.deadline_s
        try:
            async with deadline:
                await self._guard(quota=True)
                last = await self._steps()
        except _StoppedError:
            return None
        except _RunFailedError as failed:
            return await self.fail(failed.error_type, failed.message)
        except TimeoutError:
            if not deadline.expired():
                raise
            return await self.fail("deadline_exceeded")
        output = seal(
            self.cipher, "executions", "output_enc", self.execution_id, clean(last, self.redaction)
        )
        return await _finish(
            self.db,
            self.tenant_id,
            self.execution_id,
            self.clock(),
            status="COMPLETED",
            output_enc=output,
        )

    async def fail(self, error_type: str, message: str | None = None) -> str | None:
        # A fixed message, or a reference path from the definition: never provider text.
        text = message or f"Workflow run failed: {error_type}"
        sealed = seal(self.cipher, "executions", "error_message_enc", self.execution_id, text)
        return await _finish(
            self.db,
            self.tenant_id,
            self.execution_id,
            self.clock(),
            status="FAILED",
            error_type=error_type,
            error_message_enc=sealed,
        )

    async def _guard(self, *, quota: bool) -> list[str]:
        """Status always; the daily quotas when asked, read fresh with the provider allowlist."""
        async with self.db.tenant_session(self.tenant_id) as session:
            status = await session.scalar(
                select(executions.c.status).where(
                    executions.c.tenant_id == self.tenant_id,
                    executions.c.id == self.execution_id,
                    _live(self.tenant_id),
                )
            )
            if status != "RUNNING":
                raise _StoppedError
            if not quota:
                return []
            tenant = (
                await session.execute(
                    select(tenants.c.allowed_providers, tenants.c.quotas).where(
                        tenants.c.id == self.tenant_id
                    )
                )
            ).one()
            used = await usage(session, self.tenant_id, self.clock())
        if exhausted(Quotas.of(tenant.quotas), used, starting=False):
            raise _RunFailedError("quota_exceeded")
        return list(tenant.allowed_providers)

    def _provider(self, step: LLMStep, allowed: list[str]) -> LLMProvider:
        try:
            return resolve(self.registry, allowed, step.provider)
        except ProviderNotAllowed:
            raise _RunFailedError("provider_not_allowed") from None
        except ProviderNotConfigured:
            raise _RunFailedError("provider_not_configured") from None

    async def _steps(self) -> Any:
        steps = self.definition.steps
        positions = {step.id: index for index, step in enumerate(steps)}
        index, last = 0, None
        while index < len(steps):
            step = steps[index]
            if isinstance(step, BranchStep):
                await self._guard(quota=False)
                index = positions[await self._branch(step)]
                continue
            last = self.outputs[step.id] = await self._attempts(step)
            index += 1
        return last

    def _resolve(self, path: str, *, missing_ok: bool) -> Any:
        """input.x or $x, or steps.<id>.output then keys and list indexes; never getattr."""
        invalid = _RunFailedError("invalid_reference", f"invalid reference: {path}")
        head, *rest = path.split(".")
        if head == "steps":
            # The definition only proves the step comes earlier; a branch may have skipped it.
            if len(rest) < 2 or rest[0] not in self.outputs or rest[1] != "output":
                raise invalid
            value, segments = self.outputs[rest[0]], rest[2:]
        else:
            value, segments = self.inputs, rest if head == "input" else [head, *rest]
        for segment in segments:
            if isinstance(value, dict) and segment in value:
                value = value[segment]
            elif isinstance(value, list) and segment.isdigit() and int(segment) < len(value):
                value = value[int(segment)]
            elif missing_ok:
                return None
            else:
                raise invalid
        return value

    def _render(self, text: str) -> str:
        template = PathTemplate(text)
        values = {
            name: _as_text(self._resolve(name, missing_ok=False))
            for name in template.get_identifiers()
        }
        # Sized before substitute, so an oversized text is never built on the event loop.
        size = len(text) + sum(
            len(values[name]) - len(match[0])
            for match in template.pattern.finditer(text)
            if (name := match["named"] or match["braced"])
        )
        if size > MAX_RENDERED_CHARS:
            raise _RunFailedError("template_too_large")
        return template.substitute(values)

    async def _branch(self, step: BranchStep) -> str:
        now = self.clock()
        matched = _json_equal(self._resolve(step.if_.path, missing_ok=True), step.if_.equals)
        target = step.then if matched else step.else_
        self.outputs[step.id] = target
        await self._span(
            kind="agent_decision",
            name=step.id,
            attempt=1,
            started=now,
            attributes={"agentops.branch_target": target, "agentops.branch_matched": matched},
        )
        return target

    async def _attempts(self, step: LLMStep | ToolStep) -> Any:
        retry, rendered = step.retry, None
        for attempt in range(1, retry.max_attempts + 1):
            llm = isinstance(step, LLMStep)
            allowed = await self._guard(quota=llm)
            if rendered is None:
                rendered = self._inputs_of(step)
            try:
                if isinstance(step, LLMStep):
                    provider = self._provider(step, allowed)
                    return await self._llm_attempt(step, attempt, provider, rendered)
                return await self._tool_attempt(step, attempt, rendered)
            except _AttemptError as error:
                # invalid_request is never in retry.on, so it always ends the run here.
                if error.kind not in retry.on or attempt == retry.max_attempts:
                    raise _RunFailedError(error.kind) from None
                jitter = random.uniform(0.5, 1.0)  # noqa: S311  spreads retries, not a secret
                delay = retry.backoff_s * 2 ** (attempt - 1) * jitter
                if error.retry_after_s is not None:
                    delay = max(delay, error.retry_after_s)
                if asyncio.get_running_loop().time() + delay >= self.deadline_at:
                    raise _RunFailedError("deadline_exceeded") from None
                # A cancel that landed during the attempt gets no retry span and no backoff.
                await self._guard(quota=False)
                await self._span(
                    kind="retry",
                    name=step.id,
                    attempt=attempt + 1,
                    started=self.clock(),
                    attributes={
                        "agentops.error_type": error.kind,
                        "agentops.delay_s": round(delay, 3),
                    },
                )
                await self.sleep(delay)
        raise AssertionError("unreachable")

    def _inputs_of(self, step: LLMStep | ToolStep) -> dict[str, Any]:
        if isinstance(step, LLMStep):
            system = None if step.system_template is None else self._render(step.system_template)
            return {"system": system, "prompt": self._render(step.prompt_template)}
        return {name: self._render(text) for name, text in sorted(step.args.items())}

    async def _llm_attempt(
        self, step: LLMStep, attempt: int, provider: LLMProvider, rendered: dict[str, Any]
    ) -> str:
        started = self.clock()
        request = LLMRequest(
            model=step.model,
            system=rendered["system"],
            messages=(Message(role="user", content=rendered["prompt"]),),
            max_tokens=step.max_tokens,
            temperature=step.temperature,
            timeout_s=step.timeout_s,
        )
        try:
            async with asyncio.timeout(step.timeout_s):
                response = await provider.complete(request)
        except (TimeoutError, LLMError) as exc:
            error = _AttemptError.of(exc)
            # A failed attempt reports no usage, priced as zero tokens.
            await self._span(
                kind="llm_call",
                name=step.id,
                attempt=attempt,
                started=started,
                status="error",
                error_type=error.kind,
                provider=provider.name,
                model=step.model,
                tokens=(0, 0),
                input_value=rendered,
            )
            raise error from None
        await self._span(
            kind="llm_call",
            name=step.id,
            attempt=attempt,
            started=started,
            provider=provider.name,
            model=response.model,
            tokens=(response.input_tokens, response.output_tokens),
            input_value=rendered,
            output_value=response.text,
        )
        return response.text

    async def _tool_attempt(self, step: ToolStep, attempt: int, rendered: dict[str, Any]) -> Any:
        started = self.clock()
        try:
            async with asyncio.timeout(step.timeout_s):
                output = await run_tool(step.tool, rendered)
        except TimeoutError as exc:
            error = _AttemptError.of(exc)
            await self._span(
                kind="tool_call",
                name=step.id,
                attempt=attempt,
                started=started,
                status="error",
                error_type=error.kind,
                input_value=rendered,
            )
            raise error from None
        await self._span(
            kind="tool_call",
            name=step.id,
            attempt=attempt,
            started=started,
            input_value=rendered,
            output_value=output,
        )
        return output

    async def _span(
        self,
        *,
        kind: str,
        name: str,
        attempt: int,
        started: datetime,
        status: str = "ok",
        error_type: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        tokens: tuple[int, int] | None = None,
        input_value: Any = None,
        output_value: Any = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """One span and the execution totals, recomputed from the spans as ingestion does."""
        ended, row_id = self.clock(), uuid7()
        cost = price_id = cost_source = None
        async with self.db.tenant_session(self.tenant_id) as session:
            if kind == "llm_call" and provider is not None and model is not None:
                if self.prices is None:
                    self.prices = await pricing.load(session)
                day = ended.astimezone(UTC).date()
                price = pricing.find(self.prices.get(provider, []), model, day)
                if price is None:
                    cost_source = "unknown_model"
                else:
                    cost = pricing.cost(price, *(tokens or (0, 0)))
                    price_id, cost_source = price.id, "computed"

            def sealed(column: str, value: Any) -> bytes | None:
                cleaned = None if value is None else clean(value, self.redaction)
                return seal(self.cipher, "spans", column, row_id, cleaned)

            elapsed = int((ended - started).total_seconds() * 1000)
            await session.execute(
                insert(spans).values(
                    id=row_id,
                    tenant_id=self.tenant_id,
                    execution_id=self.execution_id,
                    span_id=os.urandom(8).hex(),
                    kind=kind,
                    name=name,
                    status=status,
                    started_at=started,
                    ended_at=ended,
                    duration_ms=max(0, min(elapsed, INT_MAX)),
                    attempt=attempt,
                    input_enc=sealed("input_enc", input_value),
                    output_enc=sealed("output_enc", output_value),
                    attributes=attributes or {},
                    provider=provider,
                    model=model,
                    input_tokens=None if tokens is None else tokens[0],
                    output_tokens=None if tokens is None else tokens[1],
                    cost_usd=cost,
                    price_id=price_id,
                    cost_source=cost_source,
                    error_type=error_type,
                    created_at=ended,
                )
            )
            await recompute(session, self.tenant_id, self.execution_id, ended)
            await session.commit()


async def _claim(db: Database, tenant_id: UUID, execution_id: UUID, now: datetime) -> bool:
    """PENDING to RUNNING; 0 rows means started, cancelled or reaped, so a redelivery is a no op."""
    async with db.tenant_session(tenant_id) as session:
        claimed = await session.scalar(
            update(executions)
            .where(
                executions.c.tenant_id == tenant_id,
                executions.c.id == execution_id,
                executions.c.status == "PENDING",
                _live(tenant_id),
            )
            .values(status="RUNNING", started_at=now, last_event_at=now)
            .returning(executions.c.id)
        )
        await session.commit()
    return claimed is not None


async def _load(
    db: Database,
    *,
    settings: Settings,
    registry: Registry,
    tenant_id: UUID,
    execution_id: UUID,
    sleep: Sleep,
    clock: Clock,
) -> _Run:
    async with db.tenant_session(tenant_id) as session:
        row = (
            await session.execute(
                select(executions.c.input_enc, workflows.c.definition)
                .join(
                    workflows,
                    (workflows.c.tenant_id == executions.c.tenant_id)
                    & (workflows.c.id == executions.c.workflow_id),
                )
                .where(executions.c.tenant_id == tenant_id, executions.c.id == execution_id)
            )
        ).one()
        cipher = await load_cipher(session, settings, tenant_id, for_write=True)
        redaction = await tenant_redaction(session, tenant_id)
    inputs = (
        {}
        if row.input_enc is None
        else cipher.decrypt("executions", "input_enc", execution_id, row.input_enc)
    )
    return _Run(
        db,
        registry,
        tenant_id,
        execution_id,
        WorkflowDefinition.model_validate(row.definition),
        inputs,
        cipher,
        redaction,
        sleep,
        clock,
    )


async def run_execution(
    db: Database,
    settings: Settings,
    registry: Registry,
    tenant_id: UUID,
    execution_id: UUID,
    *,
    sleep: Sleep = asyncio.sleep,
    clock: Clock = utc_now,
) -> str | None:
    """The terminal status this call wrote, or None when it wrote none (not PENDING, cancelled)."""
    if not await _claim(db, tenant_id, execution_id, clock()):
        return None
    run: _Run | None = None
    try:
        run = await _load(
            db,
            settings=settings,
            registry=registry,
            tenant_id=tenant_id,
            execution_id=execution_id,
            sleep=sleep,
            clock=clock,
        )
        return await run.execute()
    except Exception as exc:
        logger.error("runtime_run_failed", execution_id=str(execution_id), error=type(exc).__name__)
    try:
        if run is not None:
            return await run.fail("internal_error")
        return await _finish(
            db, tenant_id, execution_id, clock(), status="FAILED", error_type="internal_error"
        )
    except Exception as exc:
        # The deadline reaper fails the row later if even this write is impossible.
        logger.error(
            "runtime_finish_failed", execution_id=str(execution_id), error=type(exc).__name__
        )
        return None
