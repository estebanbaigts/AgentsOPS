"""Request bodies shared by /executions and /ingest: executions, span events and completions."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from agentops_server.core.text import PRINTABLE, Name

MAX_BATCH_ITEMS: Final = 500
MAX_TOKENS: Final = 100_000_000
COST_SCALE: Final = Decimal("0.000001")


def _utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ValueError("timestamp is out of range") from None


Timestamp = Annotated[AwareDatetime, AfterValidator(_utc)]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
SpanId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
ErrorType = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=PRINTABLE)
]
Tokens = Annotated[int, Field(strict=True, ge=0, le=MAX_TOKENS)]
Kind = Literal["llm_call", "tool_call", "agent_decision", "retry", "error", "custom"]
Phase = Literal["start", "end", "point", "complete"]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExecutionCreate(_Body):
    trace_id: TraceId | None = None
    agent_id: UUID | None = None
    agent_name: Name | None = None
    name: Name | None = None
    input: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    started_at: Timestamp | None = None

    @model_validator(mode="after")
    def _one_agent(self) -> Self:
        if (self.agent_id is None) == (self.agent_name is None):
            raise ValueError("exactly one of agent_id and agent_name is required")
        return self


class ExecutionError(_Body):
    type: ErrorType
    message: str | None = None


class Completion(_Body):
    status: Literal["COMPLETED", "FAILED"]
    output: Any = None
    error: ExecutionError | None = None
    ended_at: Timestamp | None = None


class Usage(_Body):
    input_tokens: Tokens | None = None
    output_tokens: Tokens | None = None
    # Quantized: a zero such as 0E-16384 passes the checks but cannot bind to numeric.
    cost_usd: (
        Annotated[
            Decimal,
            Field(ge=0, le=1_000_000, decimal_places=6),
            AfterValidator(lambda value: value.quantize(COST_SCALE)),
        ]
        | None
    ) = None


class SpanError(ExecutionError):
    stack: str | None = None


class SpanEvent(_Body):
    type: Literal["span"] = "span"
    trace_id: TraceId | None = None
    span_id: SpanId
    parent_span_id: SpanId | None = None
    kind: Kind
    name: Name
    phase: Phase
    start_time: Timestamp | None = None
    end_time: Timestamp | None = None
    status: Literal["ok", "error", "unset"] = "unset"
    attempt: Annotated[int, Field(strict=True, ge=1, le=32767)] | None = None
    input: Any = None
    output: Any = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    usage: Usage | None = None
    error: SpanError | None = None

    @model_validator(mode="after")
    def _times_for_phase(self) -> Self:
        needs_start = self.phase in {"start", "point", "complete"}
        needs_end = self.phase in {"end", "complete"}
        if (needs_start and self.start_time is None) or (needs_end and self.end_time is None):
            raise ValueError("the phase requires start_time and or end_time")
        start, end = self.start_time, self.end_time
        if self.phase == "complete" and start and end and end < start:
            raise ValueError("end_time must not precede start_time")
        return self

    @property
    def started(self) -> datetime | None:
        """Start time of the row; an end only event stands in with its end time."""
        return self.start_time or self.end_time

    @property
    def ended(self) -> datetime | None:
        return {"start": None, "point": self.start_time}.get(self.phase, self.end_time)


class ExecutionItem(ExecutionCreate):
    type: Literal["execution"]
    trace_id: TraceId


class SpanItem(SpanEvent):
    type: Literal["span"]
    trace_id: TraceId


class CompletionItem(Completion):
    type: Literal["completion"]
    trace_id: TraceId


IngestItem: TypeAdapter[ExecutionItem | SpanItem | CompletionItem] = TypeAdapter(
    Annotated[ExecutionItem | SpanItem | CompletionItem, Field(discriminator="type")]
)


class Batch(_Body):
    items: Annotated[list[Any], Field(max_length=MAX_BATCH_ITEMS)]
