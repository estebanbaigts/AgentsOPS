"""Query parameters shared by every /analytics route, and the time window they resolve to."""

from datetime import UTC, datetime, timedelta
from typing import Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentops_server.core.errors import ValidationFailedError
from agentops_server.modules.agents.router import Model, Provider
from agentops_server.modules.executions.schemas import Timestamp

DEFAULT_RANGE: Final = timedelta(days=7)
EXECUTION_RANGE: Final = timedelta(days=366)
SPAN_RANGE: Final = timedelta(days=90)
# Far below any real data, and far enough above datetime.min that no bound underflows.
EARLIEST: Final = datetime(2000, 1, 1, tzinfo=UTC)


class AnalyticsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: Timestamp | None = Field(None, alias="from")
    to: Timestamp | None = None
    agent_id: UUID | None = None
    provider: Provider | None = None
    model: Model | None = None
    status: Literal["PENDING", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"] | None = None
    origin: Literal["sdk", "runtime", "demo"] | None = None

    @model_validator(mode="after")
    def _order(self) -> Self:
        if any(value is not None and value < EARLIEST for value in (self.from_, self.to)):
            raise ValueError("from and to must not be before 2000-01-01T00:00:00Z")
        if self.from_ and self.to and self.to <= self.from_:
            raise ValueError("to must be after from")
        return self

    def resolved(self, now: datetime, max_range: timedelta) -> Self:
        """A copy with both bounds set: to defaults to now, from to seven days before to."""
        to = self.to or now
        from_ = self.from_ or to - DEFAULT_RANGE
        if to <= from_:
            raise ValidationFailedError("to must be after from")
        if to - from_ > max_range:
            raise ValidationFailedError(f"from and to must be at most {max_range.days} days apart")
        return self.model_copy(update={"from_": from_, "to": to})


class TimeseriesQuery(AnalyticsQuery):
    bucket: Literal["hour", "day", "week"] | None = None
