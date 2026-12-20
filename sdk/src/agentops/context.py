"""The current span, carried by contextvars across asyncio tasks and copied contexts."""

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentops.trace import Span

current_span: ContextVar["Span | None"] = ContextVar("agentops_current_span", default=None)
